import logging
import asyncio
import json
import os
import re
import threading
from time import monotonic
from typing import Any, Literal
from uuid import uuid4
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from backend.session_evidence import (
    matching_records,
    require_signing_key,
    resolve_scope,
    validate_session_records,
)
from backend.app.conversational.entity_extractor import extract_course_codes
from backend.rag.grade_relationships import asks_about_letter_grade_threshold, requested_letter_grade
from backend.rag.service import answer_information_records, compare_syllabus_topics
from backend.course_descriptions.runtime import acquire_exact_course_description, _mapping as catalog_mapping
from backend.syllabi.playwright_driver import acquisition_browser_mode
from backend.syllabi.runtime import acquire_exact_syllabus, _mapping as syllabus_mapping
from backend.course_data.scheduling_adapter import get_live_scheduling_catalog
from backend.logging_config import get_api_logger
from backend.conversation_progress import progress, progress_sink
from backend.source_cache import (
    background_prefetch_scope,
    cached_source,
    foreground_active,
    foreground_syllabus_slot,
    foreground_source_priority,
    has_cached_source,
    pop_preempted_prefetch,
    parallel_syllabus_fetch_enabled,
    prefetch_enabled,
    prefetch_slot,
    preempt_unrelated_prefetch,
)

logger = logging.getLogger(__name__)

try:
    from backend.app.conversational.response_policy import (
        build_conversation_response,
        DISPOSITION_ROUTE_CORE,
        DISPOSITION_CLARIFY,
        DISPOSITION_ESCALATION,
        DISPOSITION_RAG,
        DISPOSITION_UNSUPPORTED,
        DISPOSITION_GENERAL_CHAT,
        HANDLER_COMPATIBILITY,
        HANDLER_SCHEDULING,
        HANDLER_OVERRIDE,
    )
    from backend.app.conversational.general_chat import generate_general_chat_reply
    from backend.app.conversational.intent_classifier import (
        COURSE_COMPATIBILITY,
        SCHEDULE_CONFLICT,
        ALTERNATIVE_SECTION,
        asks_about_meeting_conflict,
        asks_to_compare_course_topics,
    )
    from backend.app.conversational.hybrid_parser import parse_query
    from backend.app.conversational.explanation_contract import (
        BaseExplanationProvider,
        DEFAULT_EXPLANATION_DISCLAIMER,
        EXPLANATION_CONTRACT_VERSION,
        render_explanation,
    )
except ImportError:
    from app.conversational.response_policy import (
        build_conversation_response,
        DISPOSITION_ROUTE_CORE,
        DISPOSITION_CLARIFY,
        DISPOSITION_ESCALATION,
        DISPOSITION_RAG,
        DISPOSITION_UNSUPPORTED,
        DISPOSITION_GENERAL_CHAT,
        HANDLER_COMPATIBILITY,
        HANDLER_SCHEDULING,
        HANDLER_OVERRIDE,
    )
    from app.conversational.general_chat import generate_general_chat_reply
    from app.conversational.intent_classifier import (
        COURSE_COMPATIBILITY,
        SCHEDULE_CONFLICT,
        ALTERNATIVE_SECTION,
        asks_about_meeting_conflict,
        asks_to_compare_course_topics,
    )
    from app.conversational.hybrid_parser import parse_query
    from app.conversational.explanation_contract import (
        BaseExplanationProvider,
        DEFAULT_EXPLANATION_DISCLAIMER,
        EXPLANATION_CONTRACT_VERSION,
        render_explanation,
    )

from .compatibility_engine import evaluate_compatibility
from .scheduling_service import (
    get_course_catalog,
    resolve_section,
    normalize_course_code,
    evaluate_schedule_conflict,
    evaluate_alternative_sections,
)

router = APIRouter(tags=["Conversational Assistant"])

# Deterministic rendering is the production default. Tests may replace this
# seam with fake providers; no live explanation provider is enabled.
_explanation_provider: BaseExplanationProvider | None = None


class ConversationRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=500, description="Student user query message")
    student_id: str | None = Field(default=None, description="Synthetic student identifier (e.g., Z24567901)")
    recent_difficulty: int | None = Field(default=None, ge=1, le=5, description="Difficulty rating 1 to 5")
    satisfied_with_performance: Literal["yes", "mostly", "no"] | None = Field(
        default=None, description="Satisfaction with past semester performance"
    )
    work_hours: float | None = Field(default=None, ge=0, le=80, description="Hours worked per week")
    preferred_max_credits: float | None = Field(default=None, ge=1, le=30, description="Max target credits")
    recent_courses: list[str] | None = Field(default=None, description="Previously completed recent course codes")
    term: int | str | None = Field(default=None, description="Term code for section lookups, e.g. 202608")
    use_live_schedule: bool = False
    sections: list[Any] | None = Field(
        default=None, description="Explicit list of sections to compare (CRNs or course+section dicts)"
    )
    target_section: Any | None = Field(
        default=None, description="Target section to replace in alternative section search"
    )
    selected_sections: list[Any] | None = Field(
        default=None, description="Enrolled/selected schedule sections to avoid conflicts with"
    )
    session_evidence: list[dict[str, Any]] = Field(default_factory=list, description="Bounded browser-retained source records")
    session_context: dict[str, Any] | None = Field(default=None, description="Last unambiguous source scope retained by the browser")
    conversation_history: list[dict[str, Any]] = Field(default_factory=list, description="Bounded recent conversation turns for follow-up resolution")


class ConversationResponse(BaseModel):
    status: Literal[
        "engine_executed",
        "clarification",
        "escalation",
        "rag_inactive",
        "unsupported",
        "engine_unavailable",
        "engine_error",
        "grounded_answer",
        "general_chat",
        "acquisition_failed",
        "no_relevant_evidence",
    ]
    raw_message: str
    disposition: str
    target_handler: str
    response_code: str
    response_text: str
    actionable_guidance: str | None = None
    safe_to_route: bool
    missing_context: list[str] = Field(default_factory=list)
    extracted_courses: list[str] = Field(default_factory=list)
    engine_executed: bool = False
    engine_result: dict | None = None
    disclaimer: str = DEFAULT_EXPLANATION_DISCLAIMER
    # Observability metadata
    parser_source: Literal["deterministic", "llm", "fallback"] = "deterministic"
    fallback_used: bool = False
    fallback_reason: str | None = None
    model_id: str | None = None
    explanation_source: Literal["deterministic", "provider_structured", "fallback"] = "deterministic"
    explanation_fallback_used: bool = False
    explanation_fallback_reason: str | None = None
    explanation_contract_version: str = EXPLANATION_CONTRACT_VERSION
    evidence_references: list[str] = Field(default_factory=list)
    explanation_limitations: list[str] = Field(default_factory=list)
    acquired_evidence: list[dict[str, Any]] = Field(default_factory=list)
    citations: list[dict[str, Any]] = Field(default_factory=list)
    source_scope: dict[str, Any] | None = None
    acquisition: dict[str, Any] | None = None
    rag_executed: bool = False
    generation_source: Literal["provider", "source_excerpt_fallback", "none"] | None = None
    generation_fallback_used: bool = False
    generation_fallback_reason: str | None = None
    rag_sources: list[dict[str, Any]] = Field(default_factory=list)
    retrieved_evidence_count: int = 0


def _selected_source_context(
    selected_sections: list[Any] | None,
    explicit_courses: list[str],
    request_term: int | str | None,
) -> dict[str, str | None] | None:
    """Return one unambiguous selected section as informational source scope."""
    candidates: dict[tuple[str, str | None, str | None], dict[str, str | None]] = {}
    for item in selected_sections or []:
        if not isinstance(item, dict):
            continue
        raw_course = item.get("course") or item.get("COURSE") or item.get("course_code")
        if not raw_course:
            continue
        course = normalize_course_code(str(raw_course))
        raw_term = item.get("term") or item.get("TERM") or request_term
        raw_section = item.get("section") or item.get("SECT")
        context = {
            "course_code": course,
            "term_id": str(raw_term).strip() if raw_term is not None and str(raw_term).strip() else None,
            "section": str(raw_section).strip() if raw_section is not None and str(raw_section).strip() else None,
        }
        candidates[(course, context["term_id"], context["section"])] = context

    requested = list(dict.fromkeys(normalize_course_code(course) for course in explicit_courses if course))
    if len(requested) == 1:
        matches = [context for context in candidates.values() if context["course_code"] == requested[0]]
    elif not requested and len({context["course_code"] for context in candidates.values()}) == 1:
        matches = list(candidates.values())
    else:
        return None
    if len(matches) <= 1:
        return matches[0] if matches else None
    terms = {match["term_id"] for match in matches}
    return {
        "course_code": matches[0]["course_code"],
        "term_id": next(iter(terms)) if len(terms) == 1 else None,
        "section": None,
    }


def _source_context_for_request(
    session_context: dict[str, Any] | None,
    selected_context: dict[str, str | None] | None,
) -> dict[str, Any] | None:
    """Combine retained context with the current unambiguous planner selection."""
    if not selected_context:
        return session_context
    if not session_context:
        return selected_context
    retained_course = normalize_course_code(str(session_context.get("course_code") or ""))
    selected_course = normalize_course_code(str(selected_context.get("course_code") or ""))
    if retained_course and (retained_course != selected_course or not selected_context.get("section")):
        return selected_context
    return {
        key: (session_context.get(key) or selected_context.get(key)) if not retained_course
        else (selected_context.get(key) or session_context.get(key))
        for key in ("course_code", "term_id", "section")
    }


class PrefetchSection(BaseModel):
    course: str = Field(min_length=1, max_length=16)
    term: str = Field(pattern=r"^\d{6}$")
    section: str = Field(pattern=r"^[A-Za-z0-9]{1,4}$")
    crn: str | None = Field(default=None, pattern=r"^[0-9]{5}$")


def _banner_lookup_enabled() -> bool:
    return os.getenv("SYLLABUS_BANNER_LOOKUP_ENABLED", "false").casefold() == "true"


def _source_enabled(category: str) -> bool:
    if category == "course_description":
        return os.getenv("CATALOG_ACQUISITION_ENABLED", "").lower() == "true"
    return (
        os.getenv("SYLLABUS_ACQUISITION_ENABLED", "").lower() == "true"
        and acquisition_browser_mode() in {"headed", "headless"}
    )


def banner_syllabus_available() -> bool:
    return _banner_lookup_enabled() and _source_enabled("syllabus")


def _acquire_source(category, course, term=None, section=None, *, crn=None, background=False):
    if category == "course_description":
        acquire = lambda: acquire_exact_course_description(course)
        key = (category, course)
    else:
        key = (category, course, term, section) if not crn else (category, course, term, section, crn)
        parallel = parallel_syllabus_fetch_enabled()
        if not parallel and not background and not has_cached_source(key):
            preempt_unrelated_prefetch({course})

        def acquire():
            kwargs = {"crn": crn} if crn else {}
            if (not prefetch_enabled() and not parallel) or not _source_enabled(category):
                return acquire_exact_syllabus(course, term, section, **kwargs)
            slot = foreground_syllabus_slot if parallel and not background else prefetch_slot
            if not slot.acquire(blocking=False):
                if background:
                    return {"status": "busy", "request_count": 0}
                progress("source_queue", "waiting_for_other_syllabus")
                if not slot.acquire(timeout=65):
                    return {"status": "source_queue_timeout", "request_count": 0}
            try:
                if background:
                    with background_prefetch_scope(course, term=term, section=section, crn=crn):
                        return acquire_exact_syllabus(course, term, section, **kwargs)
                return acquire_exact_syllabus(course, term, section, **kwargs)
            finally:
                slot.release()
    return cached_source(key, acquire, wait_seconds=70 if crn else 50) if _source_enabled(category) else acquire()


def _log_source_progress(endpoint, request_id, stage, outcome, elapsed_ms):
    get_api_logger().info("Conversation progress", extra={
        "event": "conversation_progress", "method": "POST", "endpoint": endpoint,
        "request_id": request_id, "stage": stage, "outcome": outcome, "elapsed_ms": elapsed_ms,
    })


@router.post("/conversation/prefetch")
def prefetch_section(req: PrefetchSection):
    if not prefetch_enabled():
        return {"status": "disabled"}
    course = normalize_course_code(req.course)
    if foreground_active() or prefetch_slot.locked():
        return {"status": "busy"}
    try:
        require_signing_key()
        outcomes = {}
        if _source_enabled("course_description") and catalog_mapping(course):
            outcomes["course_description"] = _acquire_source("course_description", course)["status"]
        if foreground_active() or not _source_enabled("syllabus"):
            return {"status": "complete", "sources": outcomes}
        tracked = syllabus_mapping(course, req.term, req.section)
        crn = req.crn if not tracked and _banner_lookup_enabled() else None
        if tracked or crn:
            request_id = uuid4().hex
            started = monotonic()
            endpoint = "/conversation/prefetch"
            _log_source_progress(endpoint, request_id, "syllabus_prefetch", "started", 0)
            token = progress_sink.set(lambda stage, outcome, now: _log_source_progress(
                endpoint, request_id, stage, outcome, round((now - started) * 1000),
            ))
            try:
                outcome = _acquire_source("syllabus", course, req.term, req.section, crn=crn, background=True)
            except Exception:
                _log_source_progress(endpoint, request_id, "syllabus_prefetch", "error",
                                     round((monotonic() - started) * 1000))
                raise
            finally:
                progress_sink.reset(token)
            outcomes["syllabus"] = outcome["status"]
            _log_source_progress(
                endpoint, request_id, "syllabus_prefetch",
                "cache_hit" if outcome.get("cache_hit") else outcome["status"],
                round((monotonic() - started) * 1000),
            )
        return {"status": "complete", "sources": outcomes}
    except RuntimeError:
        return {"status": "unavailable"}


@router.post("/conversation/stream")
async def stream_conversation(req: ConversationRequest):
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty.")
    request_id = uuid4().hex
    started = monotonic()
    loop = asyncio.get_running_loop()
    events = asyncio.Queue()

    def work():
        def emit(stage, outcome, now):
            event = {"type": "progress", "request_id": request_id, "stage": stage,
                     "outcome": outcome, "elapsed_ms": round((now - started) * 1000)}
            _log_source_progress("/conversation/stream", request_id, stage, outcome, event["elapsed_ms"])
            loop.call_soon_threadsafe(events.put_nowait, event)

        token = progress_sink.set(emit)
        try:
            response = handle_conversation(req)
            progress("complete", response.status)
            return {"type": "result", "response": response.model_dump(mode="json")}
        except Exception:
            progress("complete", "error")
            return {"type": "error"}
        finally:
            progress_sink.reset(token)

    async def run():
        result = await run_in_threadpool(work)
        await events.put(result)

    async def body():
        worker = asyncio.create_task(run())
        try:
            while True:
                event = await events.get()
                yield json.dumps(event) + "\n"
                if event["type"] != "progress":
                    return
        finally:
            # The bounded synchronous worker still owns source/browser cleanup.
            if worker.done():
                worker.result()

    return StreamingResponse(body(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def _resume_preempted_prefetch() -> None:
    if not prefetch_enabled() or foreground_active() or prefetch_slot.locked():
        return
    pending = pop_preempted_prefetch()
    if pending is None:
        return
    course, term, section, crn = pending
    if not term or not section:
        return
    threading.Thread(
        target=prefetch_section,
        args=(PrefetchSection(course=course, term=term, section=section, crn=crn),),
        daemon=True,
    ).start()


@router.post("/conversation", response_model=ConversationResponse)
def handle_conversation(req: ConversationRequest):
    try:
        with foreground_source_priority():
            return _handle_conversation(req)
    finally:
        _resume_preempted_prefetch()


_SYLLABUS_QUERY_TYPOS = {
    "syllbus": "syllabus", "sylabus": "syllabus", "syllabuss": "syllabus",
    "garding": "grading", "graidng": "grading", "greades": "grades",
    "topcis": "topics", "topcs": "topics", "covred": "covered",
    "assigments": "assignments", "secton": "section",
}
_SYLLABUS_TYPO_PATTERN = re.compile(
    r"\b(?:" + "|".join(_SYLLABUS_QUERY_TYPOS) + r")\b", re.IGNORECASE,
)


_COMMON_THREE_LETTER_WORDS = frozenset({
    "add", "all", "and", "any", "are", "ask", "but", "can", "day", "did", "end",
    "for", "get", "got", "had", "has", "her", "him", "his", "how", "its", "let",
    "may", "new", "not", "off", "old", "one", "our", "out", "own", "per", "put",
    "run", "say", "see", "set", "she", "the", "too", "try", "two", "use", "via",
    "was", "way", "who", "why", "you",
})
_TITLE_STOPWORDS = frozenset({
    "and", "class", "course", "for", "from", "intro", "introduction", "that",
    "the", "this", "with",
})


def _match_selected_courses_in_message(message: str, attached: list[Any] | None) -> list[str]:
    """Match partial course references (subject prefix, number, or title) to selected courses."""
    if not attached:
        return []
    msg_tokens = re.findall(r"[a-z0-9]+", (message or "").casefold())
    if not msg_tokens:
        return []
    token_set = set(msg_tokens)
    selected: dict[str, set[str]] = {}
    for item in attached:
        if not isinstance(item, dict):
            continue
        raw_course = item.get("course") or item.get("COURSE") or item.get("course_code")
        if not raw_course:
            continue
        code = normalize_course_code(str(raw_course))
        if not re.fullmatch(r"[A-Z]{3}[0-9]{4}[A-Z]?", code):
            continue
        title = str(item.get("title") or item.get("TITLE") or "")
        title_words = {
            word for word in re.findall(r"[a-z0-9]+", title.casefold())
            if len(word) >= 3 and word not in _TITLE_STOPWORDS
        }
        selected.setdefault(code, set()).update(title_words)

    matched: list[str] = []
    for code, title_words in selected.items():
        m = re.fullmatch(r"([A-Z]{3})(\d{4})([A-Z]?)", code)
        if not m:
            continue
        dept = m.group(1).casefold()
        num = m.group(2)
        num_suffix = (m.group(2) + m.group(3)).casefold()
        if dept in token_set and dept not in _COMMON_THREE_LETTER_WORDS:
            matched.append(code)
            continue
        if num in token_set or num_suffix in token_set:
            matched.append(code)
            continue
        if any(
            (len(tok) >= 4 and tok not in _TITLE_STOPWORDS and any(tw.startswith(tok) for tw in title_words))
            or (len(tok) >= 3 and tok in title_words)
            for tok in msg_tokens
        ):
            matched.append(code)
    return matched


_FOLLOWUP_PHRASE = re.compile(
    r"^\s*(?:(?:and|now)\s+)?(?:(?:what|how)\s+about|same\s+(?:for|with|as)|also\s+(?:for|about|check)|for)\b"
    r"|^\s*(?:and|now)\s+[a-z0-9]{2,10}[?!.]?\s*$",
    re.I,
)
_COURSE_SWITCH_FOLLOWUP = re.compile(
    r"\s*(?:(?:(?:and|now)\s+)?(?:what\s+about|how\s+about|same\s+(?:for|with|as)|also\s+for)"
    r"|and|now)\s+(?P<course>[a-z]{3}(?:[\s-]*\d{4}[a-z]?)?|\d{4}[a-z]?)[?!.]*\s*",
    re.I,
)

_DIRECT_PLANNER_QUESTION = re.compile(
    r"(?:what topics are covered in|what (?:grading information is|is the grading) in the syllabus for)"
    r"\s+(?P<course>[a-z]{3}(?:[\s-]*\d{4}[a-z]?)?)[?!.]*",
    re.I,
)


def _history_courses(req: ConversationRequest) -> set[str]:
    courses: set[str] = set()
    if req.session_context and req.session_context.get("course_code"):
        courses.add(normalize_course_code(str(req.session_context["course_code"])))
    for turn in req.conversation_history or []:
        if not isinstance(turn, dict):
            continue
        for course in turn.get("courses") or []:
            if course:
                courses.add(normalize_course_code(str(course)))
        for course in extract_course_codes(str(turn.get("text") or "")):
            courses.add(normalize_course_code(course))
    return courses


def _rewrite_followup_from_prior(prior_question: str, target_courses: list[str], attached: list[Any]) -> str:
    replacement = target_courses[0]
    rewritten = re.sub(r"\b[A-Za-z]{3}[\s\-_]*\d{4}[A-Za-z]?\b", replacement, prior_question, count=1)
    if rewritten != prior_question:
        return rewritten
    prior_matches = _match_selected_courses_in_message(prior_question, attached)
    if prior_matches:
        m = re.fullmatch(r"([A-Z]{3})(\d{4})([A-Z]?)", prior_matches[0])
        if m:
            dept = re.escape(m.group(1))
            num = re.escape(m.group(2) + m.group(3))
            pattern = re.compile(rf"\b(?:{dept}|{num}|{re.escape(m.group(2))})\b", re.I)
            updated = pattern.sub(replacement, prior_question, count=1)
            if updated != prior_question:
                return updated
    return f"{prior_question.rstrip(' ?.!')} for {' and '.join(target_courses)}?"


def _resolved_message_courses(
    message: str,
    extracted_courses: list[str],
    parser_source: str,
    attached: list[Any] | None = None,
    history_courses: set[str] | None = None,
) -> list[str]:
    explicit = extract_course_codes(message)
    selected_matches = _match_selected_courses_in_message(message, attached)
    grounded = list(dict.fromkeys([*explicit, *selected_matches]))
    if parser_source == "llm" and extracted_courses:
        allowed = set(grounded) | (history_courses or set())
        for course in extracted_courses:
            norm = normalize_course_code(str(course))
            if norm and norm in allowed and norm not in grounded:
                grounded.append(norm)
    return grounded


def _planner_course_comparison(req, courses, entities, *, include_timing):
    attached = req.selected_sections or req.sections or []
    by_course = {}
    for item in attached:
        if not isinstance(item, dict):
            continue
        course = normalize_course_code(str(item.get("course") or ""))
        term = str(item.get("term") or req.term or "")
        section = str(item.get("section") or "").strip().upper()
        crn = str(item.get("crn") or "")
        if course in courses and re.fullmatch(r"\d{6}", term) and section and re.fullmatch(r"\d{5}", crn):
            by_course.setdefault(course, set()).add((term, section, crn))
    for pair in entities.get("course_section_pairs") or []:
        course = normalize_course_code(pair["course"])
        wanted = str(pair["section"]).upper().lstrip("0")
        if course in by_course:
            by_course[course] = {item for item in by_course[course] if item[1].lstrip("0") == wanted}
    base = {"target_handler": HANDLER_COMPATIBILITY, "extracted_courses": courses}
    if len(courses) != 2 or any(len(by_course.get(course, ())) != 1 for course in courses):
        return {**base, "status": "clarification", "disposition": DISPOSITION_CLARIFY, "safe_to_route": False,
                "response_code": "PLANNER_COMPARISON_NEEDS_SECTIONS",
                "response_text": "Select one section for each of the two courses in the planner, then ask again."}
    scopes = {course: next(iter(by_course[course])) for course in courses}
    terms = {scope[0] for scope in scopes.values()}
    if len(terms) != 1:
        return {**base, "status": "clarification", "disposition": DISPOSITION_CLARIFY, "safe_to_route": False,
                "response_code": "PLANNER_COMPARISON_NEEDS_SECTIONS",
                "response_text": "Select sections from the same semester to compare their meeting times and syllabus topics."}
    term = next(iter(terms))
    schedule = {}
    if include_timing:
        try:
            catalog = get_live_scheduling_catalog(term, courses)
            identifiers = [{"course": course, "section": section, "crn": crn}
                           for course, (_, section, crn) in scopes.items()]
            checked = evaluate_schedule_conflict(catalog, *identifiers, term=term)
            if checked.get("success"):
                schedule = checked
        except (ValueError, RuntimeError):
            pass

    valid, evidence_errors = validate_session_records(req.session_evidence)
    records, acquired = [], []
    for course, (_, section, crn) in scopes.items():
        matching = [
            record for record in matching_records(valid, course_code=course, term_id=term, section=section)
            if record["record_category"] == "syllabus"
        ]
        if matching:
            records.append(matching[0])
        elif _source_enabled("syllabus"):
            tracked = syllabus_mapping(course, term, section)
            if tracked or _banner_lookup_enabled() or os.getenv("SYLLABUS_AUTO_DISCOVERY_ENABLED", "").casefold() == "true":
                result = _acquire_source("syllabus", course, term, section,
                                         crn=crn if not tracked and _banner_lookup_enabled() else None)
                record = result.get("record")
                if (
                    result.get("status") == "acquired" and record and record["record_category"] == "syllabus"
                    and result.get("source_discovery", {}).get("status") != "reference_source_selected"
                    and matching_records([record], course_code=course, term_id=term, section=section)
                ):
                    records.append(record)
                    acquired.append(record)
    comparison = compare_syllabus_topics(records)
    if schedule.get("has_conflict") is True:
        timing = f"The selected sections have a meeting-time conflict on {schedule.get('shared_days') or 'a shared meeting day'}."
    elif schedule.get("has_conflict") is False:
        timing = "The verified meeting times do not conflict."
    else:
        timing = "I could not verify whether the selected sections’ meeting times conflict."
    if schedule and not schedule.get("is_uncertain"):
        for row in (schedule["section_1"], schedule["section_2"]):
            timing += f" {row['course']} section {row['section']} meets {row['days']} {row['time']}." if row.get("days", "").strip() else ""
    topics = f"Topics and topic timing\n{comparison.answer}"
    return {**base, "status": "grounded_answer" if comparison.sources else "engine_executed" if schedule else "engine_unavailable",
            "disposition": DISPOSITION_ROUTE_CORE, "response_code": "PLANNER_COURSE_COMPARISON",
            "response_text": f"Meeting times\n{timing}\n\n{topics}" if include_timing else topics,
            "safe_to_route": True, "engine_executed": bool(schedule), "engine_result": schedule or None,
            "citations": comparison.sources, "acquired_evidence": acquired,
            "rag_executed": bool(comparison.sources), "generation_source": comparison.generation_source,
            "explanation_limitations": evidence_errors}


def _handle_conversation(req: ConversationRequest):
    """
    Evaluates student prompt using conversational parser (deterministic or hybrid Gemini)
    and deterministic response policy.
    When intent is course compatibility or scheduling and full context is supplied,
    executes the authoritative core engines directly.
    """
    raw_message = req.message.strip()
    message = _SYLLABUS_TYPO_PATTERN.sub(lambda match: _SYLLABUS_QUERY_TYPOS[match[0].lower()], raw_message)
    if not message:
        raise HTTPException(status_code=400, detail="Message cannot be empty.")

    attached_for_followup = req.selected_sections or req.sections or []
    prior_question = None
    if _FOLLOWUP_PHRASE.match(message):
        prior_question = next(
            (
                str(turn.get("text") or "").strip()
                for turn in reversed(req.conversation_history)
                if isinstance(turn, dict)
                and turn.get("role") == "user"
                and str(turn.get("text") or "").strip()
                and not _FOLLOWUP_PHRASE.match(str(turn.get("text") or ""))
            ),
            None,
        )

    progress("routing")
    candidate = message
    targets = []
    switch = _COURSE_SWITCH_FOLLOWUP.fullmatch(message)
    if switch and prior_question:
        targets = _resolved_message_courses(switch["course"], [], "deterministic", attached_for_followup)
        if len(targets) == 1:
            candidate = _rewrite_followup_from_prior(prior_question, targets, attached_for_followup)
    elif direct := _DIRECT_PLANNER_QUESTION.fullmatch(message):
        targets = _resolved_message_courses(direct["course"], [], "deterministic", attached_for_followup)

    grade_threshold = asks_about_letter_grade_threshold(candidate)
    planner_request = req.use_live_schedule or req.selected_sections is not None
    schedule_only = candidate == message and planner_request and asks_about_meeting_conflict(message)
    topic_comparison = candidate == message and planner_request and asks_to_compare_course_topics(message)
    policy_resp = build_conversation_response(candidate) if len(targets) == 1 or grade_threshold or schedule_only or topic_comparison else {}
    deterministic_rag = policy_resp.get("disposition") == DISPOSITION_RAG
    direct_comparison = (
        (schedule_only and policy_resp.get("intent") == SCHEDULE_CONFLICT)
        or (topic_comparison and policy_resp.get("intent") == COURSE_COMPATIBILITY)
    )
    selected_scope = _selected_source_context(attached_for_followup, targets, req.term) if deterministic_rag else None
    if direct_comparison or (grade_threshold and deterministic_rag) or (selected_scope and selected_scope["term_id"] and selected_scope["section"]):
        effective_query = candidate
        llm_resolved = None
        progress("intent_parser", "deterministic")
    else:
        parsed_result = parse_query(message, context=req.model_dump())
        progress("intent_parser", parsed_result.parser_source)
        effective_query = message
        llm_resolved = getattr(parsed_result, "resolved_query", None)
        if candidate != message and deterministic_rag:
            effective_query = candidate
            llm_resolved = None
            parsed_policy = build_conversation_response(message, parsed_result=parsed_result)
            policy_resp["entities"] = {**parsed_policy["entities"], "course_codes": targets}
        else:
            policy_resp = build_conversation_response(message, parsed_result=parsed_result)

    disposition = policy_resp.get("disposition")
    target_handler = policy_resp.get("target_handler")
    response_code = policy_resp.get("response_code", "UNKNOWN")
    response_text = policy_resp.get("response_text", "")
    entities = policy_resp.get("entities", {})
    extracted_courses = entities.get("course_codes", [])

    parser_source = entities.get("parser_source", "deterministic")
    fallback_used = entities.get("fallback_used", False)
    fallback_reason = entities.get("fallback_reason")
    model_id = entities.get("model_id")

    if effective_query == message and parser_source == "llm" and llm_resolved:
        effective_query = llm_resolved
        if disposition == DISPOSITION_CLARIFY:
            rewritten_policy = build_conversation_response(effective_query)
            if rewritten_policy.get("disposition") != DISPOSITION_CLARIFY:
                disposition = rewritten_policy.get("disposition")
                target_handler = rewritten_policy.get("target_handler")
                response_code = rewritten_policy.get("response_code", response_code)
                response_text = rewritten_policy.get("response_text", response_text)
                if rewritten_policy.get("entities", {}).get("course_codes"):
                    extracted_courses = rewritten_policy["entities"]["course_codes"]
    if prior_question and disposition != DISPOSITION_GENERAL_CHAT and (disposition == DISPOSITION_CLARIFY or effective_query == message):
        followup_courses = _resolved_message_courses(
            message, extracted_courses, parser_source, attached_for_followup,
        )
        if len(followup_courses) == 1:
            rewritten = _rewrite_followup_from_prior(prior_question, followup_courses, attached_for_followup)
            rewritten_policy = build_conversation_response(rewritten)
            if rewritten_policy.get("disposition") != DISPOSITION_CLARIFY:
                effective_query = rewritten
                if disposition == DISPOSITION_CLARIFY:
                    disposition = rewritten_policy.get("disposition")
                    target_handler = rewritten_policy.get("target_handler")
                    response_code = rewritten_policy.get("response_code", response_code)
                    response_text = rewritten_policy.get("response_text", response_text)
                extracted_courses = followup_courses

    def _build_response(**kwargs) -> ConversationResponse:
        kwargs["raw_message"] = raw_message
        kwargs.setdefault("parser_source", parser_source)
        kwargs.setdefault("fallback_used", fallback_used)
        kwargs.setdefault("fallback_reason", fallback_reason)
        kwargs.setdefault("model_id", model_id)
        if kwargs.get("response_code") == "PLANNER_COURSE_COMPARISON":
            return ConversationResponse(**kwargs)
        if kwargs.get("status") == "general_chat":
            kwargs.setdefault(
                "disclaimer",
                "General conversation response. Official FAU schedules, course requirements, and advising decisions require SmartAdvisor planning tools or an authorized advisor.",
            )
            return ConversationResponse(**kwargs)
        if kwargs.get("status") in {"grounded_answer", "acquisition_failed"} or kwargs.get("response_code", "").startswith("SOURCE_SCOPE"):
            kwargs.setdefault("disclaimer", "SmartAdvisor answers from the cited source evidence processed for this browser session. Verify important academic decisions with the official source or an advisor.")
            return ConversationResponse(**kwargs)
        supplied_limitations = list(kwargs.get("explanation_limitations", []))
        explanation = render_explanation(
            response_code=kwargs.get("response_code", "UNKNOWN"),
            target_handler=kwargs.get("target_handler", "none"),
            current_text=kwargs.get("response_text", ""),
            engine_result=kwargs.get("engine_result"),
            extracted_courses=kwargs.get("extracted_courses", []),
            missing_context=kwargs.get("missing_context", []),
            provider=_explanation_provider,
        )
        kwargs["response_text"] = explanation.response_text
        kwargs["disclaimer"] = explanation.disclaimer
        kwargs["explanation_source"] = explanation.explanation_source
        kwargs["explanation_fallback_used"] = explanation.explanation_fallback_used
        kwargs["explanation_fallback_reason"] = explanation.explanation_fallback_reason
        kwargs["explanation_contract_version"] = explanation.contract_version
        kwargs["evidence_references"] = explanation.evidence_references
        kwargs["explanation_limitations"] = list(dict.fromkeys(supplied_limitations + explanation.limitations))
        return ConversationResponse(**kwargs)

    # 1. Escalation to advisor
    if disposition == DISPOSITION_ESCALATION:
        return _build_response(
            status="escalation",
            raw_message=message,
            disposition=disposition,
            target_handler=target_handler,
            response_code=response_code,
            response_text=response_text,
            actionable_guidance="Official advising actions (overrides, registration, graduation) require consulting with an authorized academic advisor.",
            safe_to_route=False,
            engine_executed=False,
            extracted_courses=extracted_courses,
        )

    # 1.5. Casual / off-topic general conversation via LLM (with warm fallback)
    if disposition == DISPOSITION_GENERAL_CHAT:
        progress("generation", "general_chat")
        chat_reply = generate_general_chat_reply(message, history=req.conversation_history)
        return _build_response(
            status="general_chat",
            raw_message=message,
            disposition=disposition,
            target_handler=target_handler,
            response_code=response_code,
            response_text=chat_reply.answer,
            actionable_guidance=None,
            safe_to_route=False,
            engine_executed=False,
            extracted_courses=[],
            generation_source=chat_reply.generation_source,
            model_id=chat_reply.model_id or model_id,
            generation_fallback_used=chat_reply.fallback_used,
            generation_fallback_reason=chat_reply.fallback_reason,
        )

    # 2. Source-grounded informational queries. Evidence remains browser-owned;
    # the backend validates provenance on every reuse and only acquires an exact
    # approved course/term/section mapping.
    if disposition == DISPOSITION_RAG:
        if req.session_evidence:
            try:
                require_signing_key()
            except RuntimeError as exc:
                return _build_response(
                    status="acquisition_failed", raw_message=message, disposition=disposition,
                    target_handler=target_handler, response_code="SESSION_EVIDENCE_CONFIGURATION_ERROR",
                    response_text=str(exc), safe_to_route=False, engine_executed=False,
                    extracted_courses=extracted_courses,
                    explanation_limitations=["Session evidence was not accepted."],
                )
        progress("source_cache")
        valid_records, evidence_errors = validate_session_records(req.session_evidence)
        attached = req.selected_sections or req.sections or []
        history_courses = _history_courses(req) if (req.conversation_history or req.session_context) else set()
        named_courses = _resolved_message_courses(
            effective_query,
            extracted_courses,
            parser_source,
            attached,
            history_courses=history_courses if (llm_resolved or _FOLLOWUP_PHRASE.match(message)) else None,
        )
        selected_context = _selected_source_context(attached, named_courses, req.term)
        refers_to_prior = bool(
            re.search(r"\b(?:same|that)\s+(?:class|course|section|syllabus|grading scale)\b", message, re.I)
            or (req.session_context and _FOLLOWUP_PHRASE.match(message))
        )
        ambiguous_selection = not named_courses and bool(attached) and not selected_context
        if ambiguous_selection and not refers_to_prior:
            scope, clarification = None, "Which selected course are you asking about?"
        else:
            scope, clarification = resolve_scope(
                effective_query,
                named_courses,
                valid_records,
                _source_context_for_request(req.session_context, selected_context),
            )
        if clarification or scope is None:
            return _build_response(
                status="clarification", raw_message=message, disposition="clarify",
                target_handler=target_handler, response_code="SOURCE_SCOPE_AMBIGUOUS",
                response_text=(
                    "Which selected course are you asking about? Choose one below or type its course code."
                    if ambiguous_selection else
                    "Select a course and add its section in the planner above, then ask again. "
                    "You can also specify the course code in your question."
                    if not named_courses and not selected_context and not refers_to_prior else
                    clarification or "Which course are you asking about?"
                ),
                safe_to_route=False, engine_executed=False, extracted_courses=named_courses,
                missing_context=["course_code"] if not named_courses or len(named_courses) > 1 else ["term_id", "section"],
                explanation_limitations=evidence_errors,
            )
        scoped_records = matching_records(
            valid_records,
            course_code=scope["course_code"],
            term_id=scope.get("term_id"),
            section=scope.get("section"),
        )
        # An explicitly selected section supplies the identity needed for the
        # opt-in automatic syllabus resolver. Without that resolver, preserve
        # the narrower legacy behavior and use course descriptions for ordinary
        # content questions.
        automatic_syllabus = (
            os.getenv("SYLLABUS_ACQUISITION_ENABLED", "false").casefold() == "true"
            and os.getenv("SYLLABUS_AUTO_DISCOVERY_ENABLED", "false").casefold() == "true"
            and bool(scope.get("term_id"))
            and bool(scope.get("section"))
        )
        syllabus_specific = requested_letter_grade(effective_query) is not None or bool(re.search(
            r"\b(syllabus|grading|grades?|assignments?|exams?|attendance|instructor|textbooks?|due dates?|office hours)\b",
            effective_query, re.I,
        ))
        retained_syllabus = any(record.get("record_category") == "syllabus" for record in scoped_records)
        retained_description = any(record.get("record_category") == "course_description" for record in scoped_records)
        catalog_available = _source_enabled("course_description") and catalog_mapping(scope["course_code"])
        exact_scope = scope.get("term_id") and scope.get("section")
        mapped_syllabus = exact_scope and _source_enabled("syllabus") and syllabus_mapping(
            scope["course_code"], scope["term_id"], scope["section"],
        )
        banner_enabled = _banner_lookup_enabled()
        syllabus_question = syllabus_specific or (
            not retained_description and (retained_syllabus or (
                not catalog_available and (automatic_syllabus or mapped_syllabus or (banner_enabled and selected_context and exact_scope))
            ))
        )
        source_category = "syllabus" if syllabus_question else "course_description"
        matches = [
            record
            for record in scoped_records
            if record.get("record_category") == source_category
        ]
        evidence_acceptance = {
            "session_evidence_submitted": len(req.session_evidence),
            "session_evidence_accepted": len(valid_records),
            "session_evidence_matched": len(matches),
            "session_evidence_reused": bool(matches),
        }
        acquired: list[dict[str, Any]] = []
        if matches:
            progress("saved_source", "session_hit")
        acquisition: dict[str, Any] = {
            "status": "not_needed",
            "additional_source_acquisitions": 0,
            **evidence_acceptance,
        }
        reference = None
        if not matches:
            missing_scope = [name for name in ("term_id", "section") if not scope.get(name)]
            if source_category == "syllabus" and missing_scope:
                missing_labels = ["semester (for example, Fall 2026)" if name == "term_id" else "section number"
                                  for name in missing_scope]
                return _build_response(
                    status="clarification", raw_message=message, disposition="clarify", target_handler=target_handler,
                    response_code="SOURCE_SCOPE_INCOMPLETE",
                    response_text=(
                        f"Add the section for {scope['course_code']} in the planner above, then ask again."
                        if scope.get("term_id") and not selected_context else
                        f"Choose the semester and add the section for {scope['course_code']} in the planner above, then ask again."
                        if not selected_context else
                        f"For {scope['course_code']}, choose the {' and '.join(missing_labels)} in the planner."
                    ),
                    safe_to_route=False, engine_executed=False, extracted_courses=[scope["course_code"]],
                    missing_context=missing_scope,
                    source_scope=scope, explanation_limitations=evidence_errors,
                )
            acquisition_enabled = (
                os.getenv("SYLLABUS_ACQUISITION_ENABLED", "false").casefold() == "true"
                if source_category == "syllabus"
                else os.getenv("CATALOG_ACQUISITION_ENABLED", "false").casefold() == "true"
            )
            if source_category == "syllabus" or acquisition_enabled:
                try:
                    require_signing_key()
                except RuntimeError as exc:
                    return _build_response(
                        status="acquisition_failed", raw_message=message, disposition=disposition,
                        target_handler=target_handler, response_code="SESSION_EVIDENCE_CONFIGURATION_ERROR",
                        response_text=str(exc), safe_to_route=False, engine_executed=False,
                        extracted_courses=extracted_courses, source_scope=scope,
                        explanation_limitations=["Session evidence was not acquired."],
                    )
            crn = None
            if banner_enabled and source_category == "syllabus" and not mapped_syllabus:
                selected_crns = {
                    str(item.get("crn", "")).strip()
                    for item in (req.selected_sections or req.sections or [])
                    if isinstance(item, dict)
                    and normalize_course_code(str(item.get("course", ""))) == scope["course_code"]
                    and str(item.get("term") or req.term or "") == scope.get("term_id")
                    and str(item.get("section", "")).strip() == scope.get("section")
                    and re.fullmatch(r"[0-9]{5}", str(item.get("crn", "")).strip())
                }
                if len(selected_crns) == 1:
                    crn = selected_crns.pop()
                elif not automatic_syllabus and acquisition_enabled:
                    return _build_response(
                        status="clarification", raw_message=message, disposition="clarify", target_handler=target_handler,
                        response_code="SOURCE_SCOPE_NEEDS_PLANNER_SECTION",
                        response_text=f"Please add {scope['course_code']} section {scope['section']} from the requested semester to your planner so I can look up its exact syllabus.",
                        safe_to_route=False, engine_executed=False, extracted_courses=[scope["course_code"]],
                        missing_context=["crn"], source_scope=scope,
                    )
            if source_category == "syllabus" and not parallel_syllabus_fetch_enabled():
                preempt_unrelated_prefetch({scope["course_code"]})
            result = _acquire_source(
                source_category, scope["course_code"], scope.get("term_id"), scope.get("section"),
                **({"crn": crn} if crn else {}),
            )
            progress("source_result", result.get("status", "unknown"))
            acquisition = {
                **{key: value for key, value in result.items() if key != "record"},
                **evidence_acceptance,
            }
            acquisition["source_category"] = source_category
            acquisition["additional_source_acquisitions"] = (
                int(result["application_acquisition_attempts"])
                if "application_acquisition_attempts" in result
                else
                int(result["request_count"])
                if "request_count" in result
                else int(result.get("status") not in {"disabled", "headed_mode_not_selected", "no_exact_approved_mapping"})
            )
            if result.get("record"):
                acquired = [result["record"]]
                matches = acquired
                if acquisition.get("source_discovery", {}).get("status") == "reference_source_selected":
                    reference = acquired[0]
            elif result.get("status") in {"disabled", "headed_mode_not_selected", "no_exact_approved_mapping", "no_exact_source_match", "unsupported_term"}:
                source_label = "syllabus" if source_category == "syllabus" else "course-information source"
                if result.get("status") == "no_exact_source_match":
                    unavailable_text = f"No exact public {source_label} was found for {scope['course_code']} in the selected term and section."
                    unavailable_guidance = "Check the selection or consult the official source; SmartAdvisor will not use a different section."
                elif result.get("status") == "no_exact_approved_mapping":
                    unavailable_text = f"No approved {source_label} is configured for {scope['course_code']}."
                    unavailable_guidance = "Use the official course source or ask an authorized advisor. SmartAdvisor will not invent course content without a validated source."
                elif result.get("status") == "unsupported_term":
                    unavailable_text = "The selected term could not be matched to a supported semester and year."
                    unavailable_guidance = "Select a section with a Spring, Summer, or Fall term before requesting its syllabus."
                else:
                    unavailable_text = f"The approved {source_label} lookup is not enabled in this deployment."
                    unavailable_guidance = "Use the official course source or ask an authorized advisor."
                return _build_response(
                    status="no_relevant_evidence", raw_message=message, disposition=disposition,
                    target_handler=target_handler, response_code="RAG_NO_RELEVANT_EVIDENCE",
                    response_text=unavailable_text,
                    actionable_guidance=unavailable_guidance,
                    safe_to_route=False, engine_executed=False, extracted_courses=[scope["course_code"]],
                    source_scope=scope, acquisition=acquisition, rag_executed=True,
                    generation_source="none", explanation_limitations=evidence_errors,
                )
            else:
                acquisition_status = str(result.get("status") or "unknown")
                failure_text = {
                    "discovery_error": "The public syllabus library search could not complete.",
                    "banner_lookup_unavailable": "Banner could not resolve a public syllabus for the selected section.",
                    "banner_session_unavailable": "Banner did not establish the anonymous session needed to look up the syllabus.",
                    "banner_identity_mismatch": "Banner returned syllabus details that did not match the selected course, term, section, and CRN.",
                    "banner_syllabus_link_unavailable": "Banner did not provide a unique public syllabus link for the selected section.",
                    "banner_redirect_rejected": "The syllabus link did not resolve to an approved public FAU syllabus document.",
                    "discovery_term_control_unavailable": "The public syllabus library did not provide a usable term selector.",
                    "discovery_timeout": "The public syllabus library did not finish searching in time.",
                    "discovery_results_unconfirmed": "The public syllabus library did not show a confirmed result for that section.",
                    "source_queue_timeout": "The source lookup was still busy when this request stopped waiting.",
                    "acquisition_budget_exhausted": "The configured source lookup budget has been used.",
                    "discovery_response_budget_exhausted": "The public syllabus library exceeded the bounded response limit before an exact match was established.",
                    "discovery_response_too_large": "The public syllabus library response exceeded the bounded size limit.",
                    "source_access_denied": "The public syllabus library did not provide an anonymously accessible exact match.",
                    "source_rate_limited": "The public syllabus library rate-limited this lookup.",
                }.get(acquisition_status, "The exact approved source was not acquired, so I cannot provide a source-grounded answer.")
                return _build_response(
                    status="acquisition_failed", raw_message=message, disposition=disposition, target_handler=target_handler,
                    response_code="SOURCE_ACQUISITION_UNAVAILABLE",
                    response_text=failure_text,
                    actionable_guidance="The selected course, term, and section were preserved. Do not substitute another section; retry only after the reported source condition is resolved.",
                    safe_to_route=False, engine_executed=False, extracted_courses=[scope["course_code"]],
                    source_scope=scope, acquisition=acquisition, explanation_limitations=evidence_errors,
                )
        rag = answer_information_records(
            effective_query,
            matches,
            course_codes=[scope["course_code"]],
            term_id=reference["term_scope"]["term_id"] if reference else scope.get("term_id"),
            section=reference["section_scope"]["section"] if reference else scope.get("section"),
        )
        citations = [
            {
                **source,
                "record_id": source.get("document_id"),
            }
            for source in rag.sources
        ]
        if not citations and matches:
            citations = [
                {
                    "source_id": (record.get("source") or {}).get("source_id") or record.get("record_id"),
                    "document_id": record.get("record_id"),
                    "course_code": record.get("course_code"),
                    "record_category": record.get("record_category"),
                    "term_id": (record.get("term_scope") or {}).get("term_id"),
                    "term_name": (record.get("term_scope") or {}).get("term_name"),
                    "section": (record.get("section_scope") or {}).get("section"),
                    "title": (record.get("source") or {}).get("title") or record.get("title"),
                    "locator": "Reference syllabus" if record.get("record_category") == "syllabus" else "Course record",
                    "url": (record.get("source") or {}).get("url"),
                }
                for record in matches
                if (record.get("source") or {}).get("url")
            ]
        response_text = rag.answer
        if rag.status == "no_relevant_evidence":
            response_text = (
                "The validated source did not contain enough clearly matching information "
                "to answer that question."
            )
            if evidence_acceptance["session_evidence_reused"]:
                response_text += " I did not refetch it."
        if reference:
            response_text = (
                f"Reference syllabus only: {reference['course_code']}, {reference['term_scope']['term_name']}, "
                f"section {reference['section_scope']['section']}. An exact syllabus for your selection was unavailable. "
                "The information below applies to the cited offering. Confirm current requirements with your instructor.\n\n"
                + response_text
            )
        return _build_response(
            status="grounded_answer",
            raw_message=message,
            disposition=disposition,
            target_handler=target_handler,
            response_code="SESSION_EVIDENCE_ANSWER" if rag.status == "answered" else "SESSION_EVIDENCE_INSUFFICIENT",
            response_text=response_text,
            actionable_guidance=None,
            safe_to_route=True,
            engine_executed=False,
            extracted_courses=[scope["course_code"]],
            acquired_evidence=acquired,
            citations=citations,
            source_scope=scope,
            acquisition=acquisition,
            rag_executed=True,
            generation_source=rag.generation_source,
            model_id=rag.model_id,
            generation_fallback_used=rag.generation_fallback_used,
            generation_fallback_reason=rag.generation_fallback_reason,
            rag_sources=rag.sources,
            retrieved_evidence_count=len(rag.retrieved_evidence),
            explanation_fallback_used=rag.generation_fallback_used,
            explanation_fallback_reason=rag.generation_fallback_reason,
            explanation_limitations=list(dict.fromkeys(evidence_errors + rag.limitations)),
        )

    # 3. Allow structured context to fill missing message details (do not require text to repeat valid context)
    intent = policy_resp.get("intent")
    if intent == SCHEDULE_CONFLICT and not req.sections and req.selected_sections:
        req = req.model_copy(update={"sections": req.selected_sections})
    if intent == COURSE_COMPATIBILITY and len(req.selected_sections or req.sections or []) > 1:
        named_courses = _resolved_message_courses(
            message, extracted_courses, parser_source, req.selected_sections or req.sections,
        )
        if len(named_courses) < 2:
            return _build_response(
                status="clarification", raw_message=message, disposition="clarify",
                target_handler=HANDLER_COMPATIBILITY,
                response_code="MISSING_SECOND_COURSE" if named_courses else "MISSING_COURSE_CODES",
                response_text="Which courses should I compare? Choose from your selected classes.",
                extracted_courses=named_courses, safe_to_route=False, engine_executed=False,
            )
        extracted_courses = named_courses
        if disposition == DISPOSITION_CLARIFY:
            disposition = DISPOSITION_ROUTE_CORE
            target_handler = HANDLER_COMPATIBILITY
    if disposition == DISPOSITION_CLARIFY:
        if intent == SCHEDULE_CONFLICT and req.sections and len(req.sections) >= 2:
            disposition = DISPOSITION_ROUTE_CORE
            target_handler = HANDLER_SCHEDULING
        elif intent == ALTERNATIVE_SECTION and (req.target_section or (req.sections and len(req.sections) >= 1)):
            disposition = DISPOSITION_ROUTE_CORE
            target_handler = HANDLER_SCHEDULING

    # Clarification requested by response policy
    if disposition == DISPOSITION_CLARIFY:
        return _build_response(
            status="clarification",
            raw_message=message,
            disposition=disposition,
            target_handler=target_handler,
            response_code=response_code,
            response_text=response_text,
            actionable_guidance="Please refine your message with specific course codes or choose one clear goal.",
            safe_to_route=False,
            engine_executed=False,
            extracted_courses=extracted_courses,
        )

    # 4. Unsupported queries
    if disposition == DISPOSITION_UNSUPPORTED:
        return _build_response(
            status="unsupported",
            raw_message=message,
            disposition=disposition,
            target_handler=target_handler,
            response_code=response_code,
            response_text=response_text,
            actionable_guidance="Supported topics include course workload compatibility, schedule conflict checking, and online override screening.",
            safe_to_route=False,
            engine_executed=False,
            extracted_courses=extracted_courses,
        )

    # 5. Core Engine Routing
    if disposition == DISPOSITION_ROUTE_CORE:
        # A. Course Compatibility Engine Handoff
        if target_handler == HANDLER_COMPATIBILITY:
            if req.use_live_schedule or req.selected_sections is not None:
                include_timing = not asks_to_compare_course_topics(message) or bool(re.search(
                    r"\b(?:meeting times?|class times?|time conflicts?|schedule conflicts?|same time)\b", message, re.I,
                ))
                return _build_response(**_planner_course_comparison(req, extracted_courses, entities, include_timing=include_timing))
            # Check required student workload context
            missing_context = []
            if not req.student_id:
                missing_context.append("student_id")
            if req.recent_difficulty is None:
                missing_context.append("recent_difficulty")
            if req.satisfied_with_performance is None:
                missing_context.append("satisfied_with_performance")
            if req.work_hours is None:
                missing_context.append("work_hours")

            if missing_context:
                missing_str = ", ".join(missing_context)
                return _build_response(
                    status="clarification",
                    raw_message=message,
                    disposition=disposition,
                    target_handler=target_handler,
                    response_code="MISSING_STUDENT_CONTEXT",
                    response_text=(
                        f"Compatibility request recognized for courses: {', '.join(extracted_courses)}. "
                        f"To evaluate workload compatibility, additional student workload context is required ({missing_str})."
                    ),
                    actionable_guidance=(
                        "Please select a synthetic student profile and verify workload details "
                        "in the context controls before submitting."
                    ),
                    safe_to_route=True,
                    missing_context=missing_context,
                    extracted_courses=extracted_courses,
                    engine_executed=False,
                )

            # Context is complete -> Execute compatibility engine directly
            try:
                engine_output = evaluate_compatibility(
                    student_id=req.student_id,
                    proposed_courses=extracted_courses,
                    recent_difficulty=req.recent_difficulty,
                    satisfied_with_performance=req.satisfied_with_performance,
                    work_hours=req.work_hours,
                    preferred_max_credits=req.preferred_max_credits,
                    recent_courses=req.recent_courses,
                )
            except Exception as exc:
                logger.error(
                    "Compatibility evaluation failed with exception type %s.",
                    type(exc).__name__,
                )
                return _build_response(
                    status="engine_error",
                    raw_message=message,
                    disposition=disposition,
                    target_handler=target_handler,
                    response_code="ENGINE_EXECUTION_ERROR",
                    response_text="Compatibility engine encountered an internal error.",
                    safe_to_route=True,
                    extracted_courses=extracted_courses,
                    engine_executed=True,
                    engine_result={"error": "Internal compatibility engine error"},
                )

            if not engine_output.get("success"):
                return _build_response(
                    status="engine_error",
                    raw_message=message,
                    disposition=disposition,
                    target_handler=target_handler,
                    response_code="ENGINE_EVALUATION_FAILED",
                    response_text="Compatibility evaluation could not be completed for the requested courses.",
                    safe_to_route=True,
                    extracted_courses=extracted_courses,
                    engine_executed=True,
                    engine_result=engine_output,
                )

            assessment_summary = engine_output.get("assessment", "Assessment complete")
            return _build_response(
                status="engine_executed",
                raw_message=message,
                disposition=disposition,
                target_handler=target_handler,
                response_code="COMPATIBILITY_EVALUATION_COMPLETE",
                response_text=(
                    f"Workload compatibility evaluation completed for {', '.join(extracted_courses)}. "
                    f"Semester assessment: {assessment_summary}."
                ),
                safe_to_route=True,
                extracted_courses=extracted_courses,
                engine_executed=True,
                engine_result=engine_output,
            )

        # B. Scheduling Engine (conflict / alternative)
        if target_handler == HANDLER_SCHEDULING:
            intent = policy_resp.get("intent")
            if req.use_live_schedule:
                if intent == SCHEDULE_CONFLICT and req.sections and len(req.sections) > 2:
                    named = _resolved_message_courses(message, extracted_courses, parser_source, req.sections)
                    matched = [item for item in req.sections if isinstance(item, dict)
                               and normalize_course_code(str(item.get("course", ""))) in named]
                    if len(named) == len(matched) == 2 and len({
                        normalize_course_code(str(item.get("course", ""))) for item in matched
                    }) == 2:
                        req = req.model_copy(update={"sections": matched, "selected_sections": matched})
                    else:
                        return _build_response(
                            status="clarification", raw_message=message, disposition=disposition,
                            target_handler=target_handler, response_code="EXCESS_SECTIONS_DETECTED",
                            response_text="Which two classes should I check? Choose two below or type their course codes.",
                            safe_to_route=False, engine_executed=False, extracted_courses=extracted_courses,
                            missing_context=["two_sections_only"],
                        )
                identifiers = [*(req.sections or []), *(req.selected_sections or []), req.target_section]
                course_codes = {
                    "".join(str(item["course"]).split()).upper()
                    for item in identifiers if isinstance(item, dict) and item.get("course")
                }
                course_codes.update(extract_course_codes(message))
                section_terms = {str(item["term"]) for item in identifiers
                                 if isinstance(item, dict) and item.get("term")}
                term = next(iter(section_terms)) if len(section_terms) == 1 else req.term
                if len(section_terms) > 1 or not re.fullmatch(r"[0-9]{6}", str(term)) or not course_codes:
                    return _build_response(
                        status="clarification", raw_message=message, disposition=disposition,
                        target_handler=target_handler, response_code="MISSING_LIVE_SCHEDULE_SCOPE",
                        response_text="Select a semester and course sections to check the current schedule.",
                        safe_to_route=False, engine_executed=False, extracted_courses=extracted_courses,
                    )
                try:
                    courses_catalog = get_live_scheduling_catalog(term, sorted(course_codes))
                    req = req.model_copy(update={"term": term})
                except (ValueError, RuntimeError):
                    return _build_response(
                        status="engine_unavailable", raw_message=message, disposition=disposition,
                        target_handler=target_handler, response_code="LIVE_SCHEDULE_UNAVAILABLE",
                        response_text="Current section information is unavailable. The schedule could not be verified.",
                        safe_to_route=False, engine_executed=False, extracted_courses=extracted_courses,
                    )
            else:
                courses_catalog = get_course_catalog()

            # Helper for detecting unsupported user preferences in prompt
            unsupported_prefs = []
            if re.search(r'\b(with\s+(?:prof|professor|dr)|taught\s+by|instructor)\b', message, re.IGNORECASE):
                unsupported_prefs.append("instructor preference")
            if re.search(r'\b(morning|afternoon|evening|night)\b', message, re.IGNORECASE):
                unsupported_prefs.append("time-of-day preference")
            if re.search(r'\b(online\s+only|in[- ]person\s+only)\b', message, re.IGNORECASE):
                unsupported_prefs.append("modality preference")

            pref_note = (
                f" (Note: Requested preference [{', '.join(unsupported_prefs)}] is not filtered by this prototype; "
                f"results reflect schedule conflict and seat availability only.)"
            ) if unsupported_prefs else ""

            msg_pairs = entities.get("course_section_pairs", [])
            msg_crns = entities.get("crns", [])

            # --- B1. Schedule Conflict Check ---
            if intent == SCHEDULE_CONFLICT:
                # 1. Prevent silent truncation: Reject or clarify requests containing >2 section references
                if req.sections and len(req.sections) > 2:
                    return _build_response(
                        status="clarification",
                        raw_message=message,
                        disposition=disposition,
                        target_handler=target_handler,
                        response_code="EXCESS_SECTIONS_DETECTED",
                        response_text=(
                            f"Schedule conflict checking currently supports comparing exactly two sections at a time. "
                            f"You provided {len(req.sections)} sections ({', '.join(str(s) for s in req.sections)}). "
                            f"Please specify exactly two sections to check for conflicts."
                        ),
                        actionable_guidance="Narrow your request to exactly two sections.",
                        safe_to_route=True,
                        missing_context=["two_sections_only"],
                        extracted_courses=extracted_courses,
                        engine_executed=False,
                    )

                if (not req.sections or len(req.sections) <= 2) and (len(msg_pairs) > 2 or len(msg_crns) > 2):
                    count = max(len(msg_pairs), len(msg_crns))
                    return _build_response(
                        status="clarification",
                        raw_message=message,
                        disposition=disposition,
                        target_handler=target_handler,
                        response_code="EXCESS_SECTIONS_DETECTED",
                        response_text=(
                            f"Schedule conflict checking currently supports comparing exactly two sections at a time. "
                            f"Your query references {count} sections. "
                            f"Please specify exactly two sections to check for conflicts."
                        ),
                        actionable_guidance="Narrow your request to exactly two sections.",
                        safe_to_route=True,
                        missing_context=["two_sections_only"],
                        extracted_courses=extracted_courses,
                        engine_executed=False,
                    )

                sec1_input = None
                sec2_input = None

                # Check explicit structured sections in request
                if req.sections and len(req.sections) == 2:
                    sec1_input = req.sections[0]
                    sec2_input = req.sections[1]

                    # Cross-check structured sections against explicit message references for contradictions
                    s1_res, s1_err, _ = resolve_section(courses_catalog, sec1_input, req.term)
                    s2_res, s2_err, _ = resolve_section(courses_catalog, sec2_input, req.term)

                    if not s1_err and not s2_err:
                        s_crns = {str(s1_res["CRN"]).replace(".0", ""), str(s2_res["CRN"]).replace(".0", "")}

                        # Check if message explicitly mentions conflicting CRNs
                        if msg_crns:
                            contradictory_crns = [c for c in msg_crns if c not in s_crns]
                            if contradictory_crns:
                                return _build_response(
                                    status="clarification",
                                    raw_message=message,
                                    disposition=disposition,
                                    target_handler=target_handler,
                                    response_code="CONTRADICTORY_SECTION_DETAILS",
                                    response_text=(
                                        f"Contradictory section information detected: Message references CRN {', '.join(contradictory_crns)}, "
                                        f"which does not match structured sections ({', '.join(s_crns)}). "
                                        f"Please clarify which sections you wish to check."
                                    ),
                                    actionable_guidance="Resolve the mismatch between your message CRNs and structured sections.",
                                    safe_to_route=True,
                                    missing_context=["consistent_sections"],
                                    extracted_courses=extracted_courses,
                                    engine_executed=False,
                                )

                        # Check if message explicitly mentions conflicting course-section pairs
                        if msg_pairs:
                            for p in msg_pairs:
                                p_code = normalize_course_code(p["course"])
                                p_sec = str(p["section"]).strip().upper().lstrip("0")
                                matched = [s for s in [s1_res, s2_res] if normalize_course_code(s["COURSE"]) == p_code]
                                if matched:
                                    struct_sec = str(matched[0]["SECT"]).strip().upper().lstrip("0")
                                    if p_sec != struct_sec:
                                        return _build_response(
                                            status="clarification",
                                            raw_message=message,
                                            disposition=disposition,
                                            target_handler=target_handler,
                                            response_code="CONTRADICTORY_SECTION_DETAILS",
                                            response_text=(
                                                f"Contradictory section information detected: Message references {p['course']} section {p['section']}, "
                                                f"but structured input specifies section {matched[0]['SECT']} (CRN {str(matched[0]['CRN']).replace('.0', '')}). "
                                                f"Please clarify which section you want to evaluate."
                                            ),
                                            actionable_guidance="Resolve the mismatch between message text and structured section context.",
                                            safe_to_route=True,
                                            missing_context=["consistent_sections"],
                                            extracted_courses=extracted_courses,
                                            engine_executed=False,
                                        )
                                elif len(msg_pairs) >= 2:
                                    return _build_response(
                                        status="clarification",
                                        raw_message=message,
                                        disposition=disposition,
                                        target_handler=target_handler,
                                        response_code="CONTRADICTORY_SECTION_DETAILS",
                                        response_text=(
                                            f"Contradictory course information detected: Message references course {p['course']}, "
                                            f"which does not match structured courses ({s1_res['COURSE']}, {s2_res['COURSE']}). "
                                            f"Please clarify which courses you want to evaluate."
                                        ),
                                        actionable_guidance="Ensure message text and structured sections reference the same courses.",
                                        safe_to_route=True,
                                        missing_context=["consistent_sections"],
                                        extracted_courses=extracted_courses,
                                        engine_executed=False,
                                    )

                # Check bound course-section pairs extracted from message
                elif len(msg_pairs) == 2:
                    sec1_input = msg_pairs[0]
                    sec2_input = msg_pairs[1]
                # Check CRNs extracted from message
                elif len(msg_crns) == 2:
                    sec1_input = msg_crns[0]
                    sec2_input = msg_crns[1]

                # Check if sections are missing
                if not sec1_input or not sec2_input:
                    missing_parts = []
                    if len(extracted_courses) < 2 and len(msg_crns) < 2:
                        missing_parts.append("two courses")
                    if not msg_pairs and not msg_crns:
                        missing_parts.append("specific section numbers or CRNs")

                    detail_msg = f" ({', '.join(missing_parts)})" if missing_parts else ""
                    return _build_response(
                        status="clarification",
                        raw_message=message,
                        disposition=disposition,
                        target_handler=target_handler,
                        response_code="MISSING_SECTION_DETAILS",
                        response_text=(
                            f"To check for schedule conflicts, please provide the specific section numbers or CRNs "
                            f"for both courses{detail_msg} (e.g. 'Do COP 3530C section 001 and MAC 2312 section 006 overlap?')."
                        ),
                        actionable_guidance="Provide course codes along with section numbers or CRNs.",
                        safe_to_route=True,
                        missing_context=["section_identifiers"],
                        extracted_courses=extracted_courses,
                        engine_executed=False,
                    )

                # Attempt resolution and conflict calculation
                try:
                    conflict_res = evaluate_schedule_conflict(
                        courses=courses_catalog,
                        section1_input=sec1_input,
                        section2_input=sec2_input,
                        term=req.term,
                    )
                except Exception as exc:
                    logger.error(
                        "Conflict evaluation failed with exception type %s.",
                        type(exc).__name__,
                    )
                    return _build_response(
                        status="engine_error",
                        raw_message=message,
                        disposition=disposition,
                        target_handler=target_handler,
                        response_code="ENGINE_EXECUTION_ERROR",
                        response_text="An internal error occurred while evaluating schedule conflicts.",
                        safe_to_route=True,
                        extracted_courses=extracted_courses,
                        engine_executed=False,
                        engine_result={"error": "Internal scheduling engine error"},
                    )

                if not conflict_res.get("success"):
                    is_ambiguous = conflict_res.get("is_ambiguous", False)
                    resp_code = "AMBIGUOUS_SECTION_MATCH" if is_ambiguous else "SECTION_NOT_FOUND"
                    status_val = "clarification" if is_ambiguous else "engine_error"
                    return _build_response(
                        status=status_val,
                        raw_message=message,
                        disposition=disposition,
                        target_handler=target_handler,
                        response_code=resp_code,
                        response_text=conflict_res.get("error", "Could not resolve sections for conflict check."),
                        safe_to_route=True,
                        extracted_courses=extracted_courses,
                        engine_executed=False,
                        engine_result=conflict_res,
                    )

                # Real engine execution completed!
                s1 = conflict_res["section_1"]
                s2 = conflict_res["section_2"]

                # Check if timing information was uncertain / TBA / incomplete
                if conflict_res.get("is_uncertain"):
                    resp_code = "SCHEDULE_UNCERTAIN_TIMING"
                    resp_text = (
                        f"Cannot verify schedule conflict: {conflict_res.get('reason')} "
                        f"Without verified meeting times or confirmed asynchronous status, "
                        f"non-conflict cannot be guaranteed for {s1['course']} section {s1['section']} "
                        f"and {s2['course']} section {s2['section']}."
                    )
                    if unsupported_prefs:
                        resp_text += pref_note
                    return _build_response(
                        status="engine_executed",
                        raw_message=message,
                        disposition=disposition,
                        target_handler=target_handler,
                        response_code=resp_code,
                        response_text=resp_text,
                        actionable_guidance="Please consult the official course schedule or department for confirmed meeting times.",
                        safe_to_route=True,
                        extracted_courses=extracted_courses,
                        engine_executed=True,
                        engine_result=conflict_res,
                    )

                has_conflict = conflict_res.get("has_conflict", False)
                if has_conflict:
                    resp_code = "SCHEDULE_CONFLICT_FOUND"
                    resp_text = (
                        f"Schedule conflict detected: {s1['course']} section {s1['section']} and "
                        f"{s2['course']} section {s2['section']} overlap on {conflict_res.get('shared_days', '')} "
                        f"({s1['time']} vs {s2['time']})."
                    )
                else:
                    resp_code = "NO_SCHEDULE_CONFLICT"
                    if conflict_res.get("note"):
                        resp_text = (
                            f"No schedule conflict found: {s1['course']} section {s1['section']} and "
                            f"{s2['course']} section {s2['section']} do not conflict ({conflict_res.get('note')})."
                        )
                    else:
                        resp_text = (
                            f"No schedule conflict found: {s1['course']} section {s1['section']} ({s1['days']} {s1['time']}) "
                            f"and {s2['course']} section {s2['section']} ({s2['days']} {s2['time']}) do not overlap."
                        )

                if unsupported_prefs:
                    resp_text += pref_note

                return _build_response(
                    status="engine_executed",
                    raw_message=message,
                    disposition=disposition,
                    target_handler=target_handler,
                    response_code=resp_code,
                    response_text=resp_text,
                    safe_to_route=True,
                    extracted_courses=extracted_courses,
                    engine_executed=True,
                    engine_result=conflict_res,
                )

            # --- B2. Alternative Section Search ---
            if intent == ALTERNATIVE_SECTION:
                target_sec_input = req.target_section
                if not target_sec_input and req.sections:
                    named_alt = _resolved_message_courses(message, extracted_courses, parser_source, req.sections)
                    if len(named_alt) == 1:
                        matched_alt = [
                            item for item in req.sections
                            if isinstance(item, dict) and normalize_course_code(str(item.get("course", ""))) == named_alt[0]
                        ]
                        target_sec_input = matched_alt[0] if len(matched_alt) == 1 else None
                    if not target_sec_input:
                        target_sec_input = req.sections[0]
                if not target_sec_input and msg_pairs:
                    target_sec_input = msg_pairs[0]
                if not target_sec_input and msg_crns:
                    target_sec_input = msg_crns[0]

                # Check for contradictions between target_sec_input and message references
                if req.target_section:
                    t_row, t_err, _ = resolve_section(courses_catalog, req.target_section, req.term)
                    if not t_err:
                        t_crn = str(t_row["CRN"]).replace(".0", "")
                        t_code = normalize_course_code(t_row["COURSE"])
                        t_sect = str(t_row["SECT"]).strip().upper().lstrip("0")
                        if msg_crns and msg_crns[0] != t_crn:
                            return _build_response(
                                status="clarification",
                                raw_message=message,
                                disposition=disposition,
                                target_handler=target_handler,
                                response_code="CONTRADICTORY_SECTION_DETAILS",
                                response_text=(
                                    f"Contradictory section information detected: Message references CRN {msg_crns[0]}, "
                                    f"but target_section specifies CRN {t_crn}. Please clarify which section to replace."
                                ),
                                actionable_guidance="Resolve the mismatch between message CRN and target_section.",
                                safe_to_route=True,
                                missing_context=["consistent_target_section"],
                                extracted_courses=extracted_courses,
                                engine_executed=False,
                            )
                        if msg_pairs:
                            p = msg_pairs[0]
                            p_code = normalize_course_code(p["course"])
                            p_sect = str(p["section"]).strip().upper().lstrip("0")
                            if p_code != t_code or p_sect != t_sect:
                                return _build_response(
                                    status="clarification",
                                    raw_message=message,
                                    disposition=disposition,
                                    target_handler=target_handler,
                                    response_code="CONTRADICTORY_SECTION_DETAILS",
                                    response_text=(
                                        f"Contradictory section information detected: Message references {p['course']} section {p['section']}, "
                                        f"but target_section specifies {t_row['COURSE']} section {t_row['SECT']}. "
                                        f"Please clarify which section you wish to replace."
                                    ),
                                    actionable_guidance="Resolve the mismatch between message course/section and target_section.",
                                    safe_to_route=True,
                                    missing_context=["consistent_target_section"],
                                    extracted_courses=extracted_courses,
                                    engine_executed=False,
                                )

                if not target_sec_input and extracted_courses:
                    course_name = extracted_courses[0]
                    return _build_response(
                        status="clarification",
                        raw_message=message,
                        disposition=disposition,
                        target_handler=target_handler,
                        response_code="MISSING_TARGET_SECTION",
                        response_text=(
                            f"To find alternatives for {course_name}, please specify the current section number or CRN "
                            f"you wish to replace (e.g. 'Is there another section for {course_name} section 001?')."
                        ),
                        actionable_guidance="Specify the section number or CRN of the course to be replaced.",
                        safe_to_route=True,
                        missing_context=["target_section"],
                        extracted_courses=extracted_courses,
                        engine_executed=False,
                    )

                if not target_sec_input:
                    return _build_response(
                        status="clarification",
                        raw_message=message,
                        disposition=disposition,
                        target_handler=target_handler,
                        response_code="MISSING_TARGET_SECTION",
                        response_text="Please specify the course and section number or CRN you want to find alternatives for.",
                        actionable_guidance="Provide the target course and section to replace.",
                        safe_to_route=True,
                        missing_context=["target_section"],
                        extracted_courses=extracted_courses,
                        engine_executed=False,
                    )

                # Selected schedule handling: distinguish None (omitted) from [] (explicitly empty schedule)
                if req.selected_sections is None:
                    return _build_response(
                        status="clarification",
                        raw_message=message,
                        disposition=disposition,
                        target_handler=target_handler,
                        response_code="MISSING_SCHEDULE_CONTEXT",
                        response_text=(
                            "To find non-conflicting alternative sections, please provide your current schedule or "
                            "enrolled section CRNs in selected_sections (or provide an empty list if you have no other enrolled classes)."
                        ),
                        actionable_guidance="Provide enrolled section CRNs in selected_sections context, or supply [] for an empty schedule.",
                        safe_to_route=True,
                        missing_context=["selected_sections"],
                        extracted_courses=extracted_courses,
                        engine_executed=False,
                    )

                try:
                    alt_res = evaluate_alternative_sections(
                        courses=courses_catalog,
                        target_section_input=target_sec_input,
                        selected_sections_input=req.selected_sections,
                        term=req.term,
                        max_results=3,
                    )
                except Exception as exc:
                    logger.error(
                        "Alternative section search failed with exception type %s.",
                        type(exc).__name__,
                    )
                    return _build_response(
                        status="engine_error",
                        raw_message=message,
                        disposition=disposition,
                        target_handler=target_handler,
                        response_code="ENGINE_EXECUTION_ERROR",
                        response_text="An internal error occurred while searching for alternative sections.",
                        safe_to_route=True,
                        extracted_courses=extracted_courses,
                        engine_executed=False,
                        engine_result={"error": "Internal alternative section search error"},
                    )

                if not alt_res.get("success"):
                    if alt_res.get("is_engine_error"):
                        resp_code = "ENGINE_EXECUTION_ERROR"
                        status_val = "engine_error"
                    elif alt_res.get("is_ambiguous"):
                        resp_code = "AMBIGUOUS_SECTION_MATCH"
                        status_val = "clarification"
                    else:
                        resp_code = "SECTION_NOT_FOUND"
                        status_val = "engine_error"
                    return _build_response(
                        status=status_val,
                        raw_message=message,
                        disposition=disposition,
                        target_handler=target_handler,
                        response_code=resp_code,
                        response_text=alt_res.get("error", "Could not evaluate alternative sections."),
                        safe_to_route=True,
                        extracted_courses=extracted_courses,
                        engine_executed=False,
                        engine_result=alt_res,
                    )

                # Real engine execution completed!
                alt_count = alt_res.get("count", 0)
                target_rec = alt_res.get("target_section", {})
                course_label = target_rec.get("course", "course")
                sec_label = target_rec.get("section", "")
                limits = alt_res.get("limitations", [])

                if alt_count > 0:
                    resp_code = "ALTERNATIVE_SECTIONS_FOUND"
                    alt_summaries = []
                    for a in alt_res.get("alternatives", []):
                        note_suffix = f", {a['schedule_note']}" if not a.get("timing_verified", True) else ""
                        alt_summaries.append(
                            f"Section {a['section']} (CRN {a['crn']}, {a['days']} {a['time']}, {a['seats_remaining']} seats open{note_suffix})"
                        )
                    alt_text = "; ".join(alt_summaries)
                    resp_text = (
                        f"Found {alt_count} non-conflicting alternative section(s) for {course_label} "
                        f"(replacing Section {sec_label}): {alt_text}."
                    )
                else:
                    resp_code = "NO_ALTERNATIVE_SECTIONS_FOUND"
                    resp_text = (
                        f"No non-conflicting alternative sections with open seats were found for {course_label} "
                        f"in the course catalog."
                    )

                if limits:
                    resp_text += f" Limitation: {'; '.join(limits)}"
                if unsupported_prefs:
                    resp_text += pref_note

                return _build_response(
                    status="engine_executed",
                    raw_message=message,
                    disposition=disposition,
                    target_handler=target_handler,
                    response_code=resp_code,
                    response_text=resp_text,
                    safe_to_route=True,
                    extracted_courses=extracted_courses,
                    engine_executed=True,
                    engine_result=alt_res,
                )

        # C. Online Override Screening - Directed to UI
        if target_handler == HANDLER_OVERRIDE:
            return _build_response(
                status="engine_unavailable",
                raw_message=message,
                disposition=disposition,
                target_handler=target_handler,
                response_code="OVERRIDE_DIRECTED_TO_UI",
                response_text=(
                    "Online course override screening is available in the Online Course Override Evaluator "
                    "form below. Please provide your circumstance and documentation status there."
                ),
                actionable_guidance="Fill in the Online Course Override Evaluator form below.",
                safe_to_route=True,
                extracted_courses=extracted_courses,
                engine_executed=False,
            )

    # Fallback
    return _build_response(
        status="unsupported",
        raw_message=message,
        disposition=disposition or "unsupported",
        target_handler=target_handler or "none",
        response_code=response_code,
        response_text=response_text or "Unable to process query.",
        safe_to_route=False,
        engine_executed=False,
    )
