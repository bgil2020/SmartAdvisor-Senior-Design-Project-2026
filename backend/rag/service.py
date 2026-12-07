from __future__ import annotations

import os
from backend.conversation_progress import progress
import re
from pathlib import Path
from typing import Any

from .corpus import chunks_from_record
from .generation import BaseRAGProvider, GeminiRAGProvider, OpenRouterRAGProvider, provider_from_environment
from .grade_relationships import (
    GradeRelationshipIncorrect,
    GradeRelationshipInconclusive,
    requested_letter_grade,
    validate_grade_relationships,
)
from .models import EvidenceChunk, RAGResult, RetrievedEvidence
from .retriever import LexicalRetriever, Retriever

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CORPUS = ROOT / "data" / "rag" / "local-corpus.json"


def _source(item: RetrievedEvidence) -> dict:
    return {
        "source_id": item.chunk_id,
        "document_id": item.document_id,
        "course_code": item.course_code,
        "record_category": item.record_category,
        "term_id": item.term_id,
        "term_name": item.term_name,
        "section": item.section,
        "title": item.title,
        "locator": item.locator,
        "url": item.source_url,
        "source_version": item.source_version,
    }


def _normalize_cited_source_ids(cited_ids: list[str], evidence: list[RetrievedEvidence]) -> list[str]:
    known = {item.chunk_id for item in evidence}
    normalized: list[str] = []
    for raw_id in cited_ids:
        cleaned = str(raw_id).strip().strip("[]")
        if cleaned in known:
            normalized.append(cleaned)
        elif f"rag:{cleaned}" in known:
            normalized.append(f"rag:{cleaned}")
        elif cleaned.isdigit() and 1 <= int(cleaned) <= len(evidence):
            normalized.append(evidence[int(cleaned) - 1].chunk_id)
        else:
            normalized.append(raw_id)
    return list(dict.fromkeys(normalized))


def _scoped_chunks_for_llm_fallback(
    retriever: Retriever,
    *,
    course_codes: list[str] | None,
    term_id: str | None,
    section: str | None,
    max_chunks: int = 10,
    max_chars: int = 12_000,
) -> list[RetrievedEvidence]:
    if not course_codes or len(course_codes) != 1:
        return []
    target_course = re.sub(r"[^A-Z0-9]", "", course_codes[0].upper())
    chunks = getattr(retriever, "chunks", None)
    if not chunks:
        return []
    selected: list[RetrievedEvidence] = []
    total_chars = 0
    for item in chunks:
        if item.course_code != target_course:
            continue
        if term_id and item.record_category == "syllabus" and item.term_id != str(term_id):
            continue
        if section and item.record_category == "syllabus" and item.section != str(section):
            continue
        text_len = len(item.text)
        if selected and total_chars + text_len > max_chars:
            break
        selected.append(RetrievedEvidence(**item.model_dump(), score=0.0, matched_terms=[]))
        total_chars += text_len
        if len(selected) >= max_chunks:
            break
    return selected


def _fallback(evidence: list[RetrievedEvidence]) -> str:
    excerpts = []
    for item in evidence[:3]:
        clean = re.sub(r"\s+", " ", item.text).strip()
        excerpts.append(f"{item.course_code} — {item.locator}: {clean} [{item.chunk_id}]")
    return "Source-excerpt fallback (no live model answer): " + " ".join(excerpts)


def answer_information_question(
    question: str,
    *,
    course_codes: list[str] | None = None,
    term_id: str | None = None,
    section: str | None = None,
    retriever: Retriever | None = None,
    provider: BaseRAGProvider | None = None,
    corpus_path: Path | None = None,
) -> RAGResult:
    path = corpus_path or Path(os.getenv("RAG_CORPUS_PATH", str(DEFAULT_CORPUS)))
    if not path.is_absolute():
        path = ROOT / path
    if retriever is None:
        if not path.exists():
            return RAGResult(status="no_relevant_evidence", answer="No validated local RAG corpus is available. Build the corpus before asking informational questions.", generation_source="none", limitations=["No corpus file was loaded."])
        retriever = LexicalRetriever.from_path(path)
    if not course_codes:
        available_courses = {
            item.course_code for item in getattr(retriever, "chunks", [])
        }
        if len(available_courses) > 1:
            return RAGResult(
                status="clarification",
                answer="The available evidence applies to multiple courses. Please name the course code you mean.",
                generation_source="none",
                limitations=["No cross-course claim was generated from ambiguous evidence."],
            )
    progress("retrieval")
    evidence = retriever.search(question, course_codes=course_codes, term_id=term_id, section=section)
    selected_provider = provider if provider is not None else provider_from_environment()
    llm_semantic_fallback = False
    if not evidence:
        if selected_provider is not None and not requested_letter_grade(question):
            evidence = _scoped_chunks_for_llm_fallback(
                retriever, course_codes=course_codes, term_id=term_id, section=section,
            )
            llm_semantic_fallback = bool(evidence)
        if not evidence:
            scope = ", ".join(course_codes or []) or "the requested scope"
            return RAGResult(status="no_relevant_evidence", answer=f"No relevant validated evidence was found for {scope}. I cannot answer this from the available sources.", generation_source="none", limitations=["Absence from this small corpus does not prove the information is absent from official sources."])
    if not course_codes and len({item.course_code for item in evidence}) > 1:
        return RAGResult(status="clarification", answer="The available evidence applies to multiple courses. Please name the course code you mean.", generation_source="none", sources=[_source(item) for item in evidence], retrieved_evidence=evidence, limitations=["No cross-course claim was generated from ambiguous evidence."])

    if selected_provider is not None:
        try:
            progress("generation")
            proposal = selected_provider.generate(question, evidence)
        except Exception as primary_exc:
            if (
                provider is None
                and isinstance(selected_provider, GeminiRAGProvider)
                and os.getenv("OPENROUTER_API_KEY", "").strip()
            ):
                try:
                    fallback_provider = OpenRouterRAGProvider()
                    proposal = fallback_provider.generate(question, evidence)
                    selected_provider = fallback_provider
                except Exception as exc:
                    if llm_semantic_fallback:
                        scope = ", ".join(course_codes or []) or "the requested scope"
                        return RAGResult(status="no_relevant_evidence", answer=f"No relevant validated evidence was found for {scope}. I cannot answer this from the available sources.", generation_source="none", limitations=["LLM semantic lookup could not confirm an answer from the available sections."])
                    progress("excerpt_fallback", type(exc).__name__)
                    return RAGResult(status="answered", answer=_fallback(evidence), generation_source="source_excerpt_fallback", generation_fallback_used=True, generation_fallback_reason=f"Provider unavailable or rejected ({type(exc).__name__})", model_id=getattr(selected_provider, "model_id", None), sources=[_source(item) for item in evidence], retrieved_evidence=evidence, limitations=["This is an extractive fallback, not a live LLM-generated answer."])
            else:
                if llm_semantic_fallback:
                    scope = ", ".join(course_codes or []) or "the requested scope"
                    return RAGResult(status="no_relevant_evidence", answer=f"No relevant validated evidence was found for {scope}. I cannot answer this from the available sources.", generation_source="none", limitations=["LLM semantic lookup could not confirm an answer from the available sections."])
                progress("excerpt_fallback", type(primary_exc).__name__)
                return RAGResult(status="answered", answer=_fallback(evidence), generation_source="source_excerpt_fallback", generation_fallback_used=True, generation_fallback_reason=f"Provider unavailable or rejected ({type(primary_exc).__name__})", model_id=getattr(selected_provider, "model_id", None), sources=[_source(item) for item in evidence], retrieved_evidence=evidence, limitations=["This is an extractive fallback, not a live LLM-generated answer."])
        try:
            progress("answer_validation")
            known = {item.chunk_id for item in evidence}
            normalized_ids = _normalize_cited_source_ids(proposal.cited_source_ids, evidence)
            cited = set(normalized_ids)
            if not cited or not cited.issubset(known):
                raise ValueError("Provider cited an unknown or missing source ID")
            used = [item for item in evidence if item.chunk_id in cited]
            grade_validation = validate_grade_relationships(
                proposal.answer,
                [item.text for item in used],
            )
            if grade_validation["verdict"] == "incorrect":
                raise GradeRelationshipIncorrect("Generated grade relationship contradicts cited evidence")
            if grade_validation["verdict"] == "inconclusive":
                raise GradeRelationshipInconclusive("Cited evidence could not verify the generated grade relationship")
            inline_citations = " ".join(f"[{source_id}]" for source_id in normalized_ids)
            answer = proposal.answer if all(f"[{source_id}]" in proposal.answer for source_id in normalized_ids) else f"{proposal.answer} {inline_citations}"
            limitations = ["Citation-ID validation confirms source identity, not the truth of every generated statement."]
            if grade_validation["verdict"] == "verified":
                limitations.append("Explicit parseable grade relationships were checked against cited text; this is not universal semantic verification.")
            return RAGResult(status="answered", answer=answer, generation_source="provider", model_id=selected_provider.model_id, sources=[_source(item) for item in used], retrieved_evidence=evidence, limitations=limitations)
        except Exception as exc:
            if llm_semantic_fallback:
                scope = ", ".join(course_codes or []) or "the requested scope"
                return RAGResult(status="no_relevant_evidence", answer=f"No relevant validated evidence was found for {scope}. I cannot answer this from the available sources.", generation_source="none", limitations=["LLM semantic lookup could not confirm an answer from the available sections."])
            progress("excerpt_fallback", type(exc).__name__)
            return RAGResult(status="answered", answer=_fallback(evidence), generation_source="source_excerpt_fallback", generation_fallback_used=True, generation_fallback_reason=f"Provider unavailable or rejected ({type(exc).__name__})", model_id=getattr(selected_provider, "model_id", None), sources=[_source(item) for item in evidence], retrieved_evidence=evidence, limitations=["This is an extractive fallback, not a live LLM-generated answer."])
    progress("excerpt_fallback", "provider_unconfigured")
    return RAGResult(status="answered", answer=_fallback(evidence), generation_source="source_excerpt_fallback", generation_fallback_used=True, generation_fallback_reason="No live generation provider is configured", sources=[_source(item) for item in evidence], retrieved_evidence=evidence, limitations=["This is an extractive fallback, not a live LLM-generated answer."])


def answer_information_records(
    question: str,
    records: list[dict[str, Any]],
    *,
    course_codes: list[str] | None = None,
    term_id: str | None = None,
    section: str | None = None,
    provider: BaseRAGProvider | None = None,
) -> RAGResult:
    """Run the existing grounded generation path over validated session records.

    Record trust and size checks remain the caller's responsibility. This adapter
    intentionally builds an in-memory retriever and never publishes operational
    storage or refetches a source merely because a requested detail is absent.
    """
    chunks = [
        EvidenceChunk.model_validate(chunk)
        for record in records
        for chunk in chunks_from_record(record)
    ]
    return answer_information_question(
        question,
        course_codes=course_codes,
        term_id=term_id,
        section=section,
        retriever=LexicalRetriever(chunks),
        provider=provider,
    )


def compare_syllabus_topics(records: list[dict[str, Any]]) -> RAGResult:
    """Compare topical evidence from both exact sections, independent of meeting times."""
    evidence = []
    for record in records:
        chunks = [
            EvidenceChunk.model_validate(chunk)
            for chunk in chunks_from_record(record)
            if re.search(r"topic|outline|description|objective|learning outcome|schedule|calendar|weekly", chunk["locator"], re.I)
        ]
        chunks.sort(key=lambda item: not bool(re.search(r"schedule|calendar|weekly|outline|topic", item.locator, re.I)))
        evidence.extend(RetrievedEvidence(**chunk.model_dump(), score=0, matched_terms=[]) for chunk in chunks[:3])
    courses = {item.course_code for item in evidence}
    if len(courses) < 2:
        answer = "I could not verify topic overlap because topical evidence was unavailable for one or both exact sections."
    else:
        progress("retrieval")
        calendar_courses = {
            item.course_code for item in evidence
            if re.search(r"\bweek\s+\d{1,2}\b|\b\d{1,2}/\d{1,2}\b|\b(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+\d{1,2}\b", item.text, re.I)
        }
        timing_prompt = (
            "Only report overlapping weeks or dates if both excerpts explicitly tie the same topic to that timing."
            if calendar_courses == courses else
            "Compare topic content only. The excerpts do not establish dated or weekly coverage for both courses."
        )
        try:
            provider = provider_from_environment()
            if provider is not None:
                progress("generation")
                proposal = provider.generate(
                    "Compare the topics covered in these two syllabi. Briefly state the main topics of each course, "
                    "then identify meaningful shared topics or say that no clear overlap is documented. "
                    f"{timing_prompt} Do not make claims about meeting conflicts or enrollment.",
                    evidence,
                )
                progress("answer_validation")
                cited_ids = _normalize_cited_source_ids(proposal.cited_source_ids, evidence)
                known = {item.chunk_id: item for item in evidence}
                if set(cited_ids) <= known.keys() and {known[key].course_code for key in cited_ids} == courses:
                    missing_markers = " ".join(f"[{key}]" for key in cited_ids if f"[{key}]" not in proposal.answer)
                    answer = f"{proposal.answer} {missing_markers}".strip()
                    if calendar_courses != courses:
                        answer += "\nThe syllabus excerpts do not verify when shared topics are taught."
                    return RAGResult(status="answered", answer=answer, generation_source="provider",
                                     sources=[_source(known[key]) for key in cited_ids])
        except Exception:
            progress("excerpt_fallback", "comparison_provider_unavailable")
        excerpts = []
        for course in sorted(courses):
            item = next(item for item in evidence if item.course_code == course)
            text = re.sub(r"\s+", " ", item.text).strip()
            excerpt = text if len(text) <= 350 else text[:350].rsplit(" ", 1)[0] + "…"
            excerpts.append(f"{course} — {excerpt} [{item.chunk_id}]")
        answer = "\n".join([*excerpts, "Topic overlap and its timing could not be reliably verified from these excerpts alone."])
    return RAGResult(status="answered", answer=answer, generation_source="source_excerpt_fallback",
                     sources=[_source(item) for item in evidence])
