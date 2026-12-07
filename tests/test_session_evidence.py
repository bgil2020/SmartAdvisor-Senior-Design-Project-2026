from pathlib import Path
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

os.environ["CONVERSATIONAL_PARSER_MODE"] = "deterministic"
os.environ["SESSION_EVIDENCE_SIGNING_KEY"] = "test-only-session-evidence-key-32-bytes-minimum"

from backend.conversational_router import ConversationRequest, handle_conversation
from backend.session_evidence import attach_provenance, validate_session_records
from backend.rag.generation import BaseRAGProvider, GroundedProposal
from backend.syllabi.models import stable_syllabus_id, syllabus_content_hash
from backend.syllabi.parser import parse_rendered_syllabus


FIXTURE = Path(__file__).parent / "syllabi" / "fixtures" / "rendered_complete.html"


def record(section: str = "002", source_id: str = "sb4d8l8wb") -> dict:
    parsed = parse_rendered_syllabus(
        FIXTURE.read_text(encoding="utf-8"), course_code="COP4331", term_id="202608",
        term_name="Fall 2026 1 Full Term", section=section, source_document_id=source_id,
        source_url=f"https://fau.simplesyllabus.com/doc/{source_id}/COP-4331?mode=view",
        fetched_at="2026-11-08T00:00:00Z", raw_evidence_ref="session-memory:test",
    )
    return attach_provenance(parsed)


def ask(message: str, evidence: list[dict], context: dict | None = None) -> dict:
    response = handle_conversation(ConversationRequest(message=message, session_evidence=evidence, session_context=context))
    return response.model_dump()


def test_prefetched_syllabus_is_reused_by_normal_conversation(monkeypatch):
    from fastapi.testclient import TestClient
    from backend.api import app
    from backend import conversational_router, source_cache

    monkeypatch.setenv("SOURCE_PREFETCH_ENABLED", "true")
    monkeypatch.setenv("SYLLABUS_ACQUISITION_ENABLED", "true")
    monkeypatch.setenv("ACQUISITION_BROWSER_MODE", "headed")
    monkeypatch.setenv("CATALOG_ACQUISITION_ENABLED", "false")
    monkeypatch.setenv("RAG_GENERATION_MODE", "fallback")
    monkeypatch.setattr(source_cache, "_cache", source_cache.OrderedDict())
    evidence = record()
    calls = []

    def fake_acquire(*scope):
        calls.append(scope)
        return {"status": "acquired", "record": evidence, "request_count": 1}

    monkeypatch.setattr(conversational_router, "acquire_exact_syllabus", fake_acquire)
    client = TestClient(app)
    selection = {"course": "COP 4331", "term": "202608", "section": "002"}
    assert client.post("/conversation/prefetch", json=selection).json() == {
        "status": "complete", "sources": {"syllabus": "acquired"},
    }
    result = client.post("/conversation", json={
        "message": "What grading information is in the syllabus for COP 4331?",
        "selected_sections": [selection],
    }).json()
    assert calls == [("COP4331", "202608", "002")]
    assert result["status"] == "grounded_answer"
    assert result["acquisition"]["cache_hit"] is True
    assert result["acquisition"]["additional_source_acquisitions"] == 0
    assert result["citations"]


import pytest


@pytest.mark.parametrize("requested_term", ["202608", "202701"])
def test_unmapped_syllabus_discovery_reaches_real_parser_and_citation(monkeypatch, requested_term):
    from fastapi.testclient import TestClient
    from backend.api import app
    from backend.syllabi import discovery, runtime

    monkeypatch.setenv("SYLLABUS_ACQUISITION_ENABLED", "true")
    monkeypatch.setenv("SYLLABUS_AUTO_DISCOVERY_ENABLED", "true")
    monkeypatch.setenv("ACQUISITION_BROWSER_MODE", "headed")
    monkeypatch.setenv("ACQUISITION_TEST_SYLLABUS_BUDGET", "1")
    monkeypatch.setenv("SOURCE_PREFETCH_ENABLED", "false")
    monkeypatch.setenv("RAG_GENERATION_MODE", "fallback")
    monkeypatch.setattr(runtime, "_mapping", lambda *args: None)
    monkeypatch.setattr(runtime, "claim_test_budget", lambda kind: {"allowed": kind == "syllabus", "enforced": True})
    observed = []
    slug = "/doc/fixture-discovered/Fall-2026-COP-4331-002-Object-Oriented-Design"
    url = "https://fau.simplesyllabus.com" + slug + "?mode=view"

    class Library:
        def __init__(self, **kwargs): pass

        def search(self, query, *, term_name, section, matches):
            assert query == "COP 4331"
            html = f'<a href="{slug}">View syllabus</a>'
            assert bool(matches(html)) == (requested_term == "202608")
            return {"status": "rendered", "html": html, "logical_navigations": 1}

        def close(self): observed.append("library_closed")

    class Document:
        def __init__(self, **kwargs):
            assert kwargs["document_id"] == "fixture-discovered"
            self.last_html = FIXTURE.read_text(encoding="utf-8")
            self.final_url = url

        def navigate(self, target): assert target == url
        def events(self): yield {"kind": "snapshot", "html": self.last_html, "final_url": self.final_url}
        def close(self): observed.append("document_closed")

    monkeypatch.setattr(runtime, "discover_exact_syllabus", lambda *scope: discovery.discover_exact_syllabus(*scope, instructor="Fixture", session_factory=Library))
    monkeypatch.setattr(runtime, "PlaywrightSession", Document)
    result = TestClient(app).post("/conversation", json={
        "message": "What grading information is in the syllabus for COP 4331?",
        "selected_sections": [{"course": "COP4331", "term": requested_term, "section": "002"}],
    }).json()
    assert observed == ["library_closed", "document_closed"]
    assert result["status"] == "grounded_answer"
    reference = requested_term != "202608"
    assert result["acquisition"]["source_discovery"]["status"] == ("reference_source_selected" if reference else "exact_source_selected")
    assert ("Reference syllabus only" in result["response_text"]) == reference
    assert result["source_scope"]["term_id"] == requested_term
    assert result["acquired_evidence"][0]["term_scope"]["term_id"] == "202608"
    assert result["acquisition"]["additional_source_acquisitions"] == 1
    assert result["acquisition"]["request_count"] == 2
    assert result["citations"][0]["url"] == url
    assert validate_session_records(result["acquired_evidence"])[1] == []


class FixtureGenerationProvider(BaseRAGProvider):
    model_id = "offline-fixture-provider"

    def generate(self, question, evidence):
        return GroundedProposal(
            answer="The fixture identifies tests and quizzes as assessment components.",
            cited_source_ids=[evidence[0].chunk_id],
        )


class FailingFixtureGenerationProvider(BaseRAGProvider):
    model_id = "offline-fixture-provider"

    def generate(self, question, evidence):
        raise TimeoutError("offline forced provider failure")


class CountingFixtureGenerationProvider(BaseRAGProvider):
    model_id = "gemini-3.5-flash-lite"

    def __init__(self):
        self.calls = 0

    def generate(self, question, evidence):
        self.calls += 1
        return GroundedProposal(
            answer="The cited grading evidence answers this question.",
            cited_source_ids=[evidence[0].chunk_id],
        )


def test_conversation_route_accepts_fixture_generation_with_citation_and_model(monkeypatch):
    monkeypatch.setattr("backend.rag.service.provider_from_environment", lambda: FixtureGenerationProvider())
    data = ask(
        "What does the grading section say for COP 4331?",
        [record()],
        {"course_code": "COP4331", "term_id": "202608", "section": "002"},
    )
    assert data["response_code"] == "SESSION_EVIDENCE_ANSWER"
    assert data["generation_source"] == "provider"
    assert data["generation_fallback_used"] is False
    assert data["model_id"] == "offline-fixture-provider"
    assert data["citations"]
    assert data["citations"][0]["source_id"] in data["response_text"]


def test_conversation_route_labels_fixture_provider_failure_as_fallback(monkeypatch):
    monkeypatch.setattr("backend.rag.service.provider_from_environment", lambda: FailingFixtureGenerationProvider())
    data = ask(
        "What does the grading section say for COP 4331?",
        [record()],
        {"course_code": "COP4331", "term_id": "202608", "section": "002"},
    )
    assert data["generation_source"] == "source_excerpt_fallback"
    assert data["generation_fallback_used"] is True
    assert data["model_id"] == "offline-fixture-provider"
    assert data["citations"]


def test_reuses_exact_session_syllabus_with_zero_acquisition_and_citations():
    evidence = [record()]
    first = ask("What does the grading section say for COP 4331?", evidence, {"course_code": "COP4331", "term_id": "202608", "section": "002"})
    assert first["status"] == "grounded_answer"
    assert first["acquisition"]["additional_source_acquisitions"] == 0
    assert first["acquisition"]["session_evidence_submitted"] == 1
    assert first["acquisition"]["session_evidence_accepted"] == 1
    assert first["acquisition"]["session_evidence_matched"] == 1
    assert first["acquisition"]["session_evidence_reused"] is True
    assert first["citations"]
    follow_up = ask("What are the learning outcomes for that class?", evidence, first["source_scope"])
    assert follow_up["status"] == "grounded_answer"
    assert follow_up["acquisition"]["additional_source_acquisitions"] == 0
    assert follow_up["acquisition"]["session_evidence_submitted"] == 1
    assert follow_up["acquisition"]["session_evidence_accepted"] == 1
    assert follow_up["acquisition"]["session_evidence_matched"] == 1
    assert follow_up["acquisition"]["session_evidence_reused"] is True
    assert follow_up["source_scope"] == {"course_code": "COP4331", "term_id": "202608", "section": "002"}


def test_combined_acquisition_provider_generation_and_follow_up_reuse_offline(monkeypatch):
    acquired_record = record()
    acquisition_calls = 0

    def fake_acquisition(*_args):
        nonlocal acquisition_calls
        acquisition_calls += 1
        return {
            "status": "acquired",
            "probe_status": "anonymous_full_document",
            "record": acquired_record,
            "request_count": 1,
            "actual_observed_responses": 12,
            "cleanup": "completed",
        }

    provider = CountingFixtureGenerationProvider()
    monkeypatch.setenv("SYLLABUS_ACQUISITION_ENABLED", "true")
    monkeypatch.setattr("backend.conversational_router.acquire_exact_syllabus", fake_acquisition)
    monkeypatch.setattr("backend.rag.service.provider_from_environment", lambda: provider)
    context = {"course_code": "COP4331", "term_id": "202608", "section": "002"}

    first = ask("What grading information is in the syllabus for COP 4331?", [], context)
    assert first["acquisition"]["status"] == "acquired"
    assert first["acquisition"]["additional_source_acquisitions"] == 1
    assert first["generation_source"] == "provider"
    assert first["generation_fallback_used"] is False
    assert first["model_id"] == "gemini-3.5-flash-lite"
    assert len(first["acquired_evidence"]) == 1

    follow_up = ask(
        "Which letter grade ranges are listed in that same syllabus grading scale?",
        first["acquired_evidence"],
        first["source_scope"],
    )
    assert follow_up["generation_source"] == "provider"
    assert follow_up["generation_fallback_used"] is False
    assert follow_up["model_id"] == "gemini-3.5-flash-lite"
    assert follow_up["acquisition"]["additional_source_acquisitions"] == 0
    assert follow_up["acquisition"]["session_evidence_submitted"] == 1
    assert follow_up["acquisition"]["session_evidence_accepted"] == 1
    assert follow_up["acquisition"]["session_evidence_matched"] == 1
    assert follow_up["acquisition"]["session_evidence_reused"] is True
    assert acquisition_calls == 1
    assert provider.calls == 2


def test_reuses_localized_redirect_source_with_zero_acquisition(monkeypatch):
    localized = {key: value for key, value in record().items() if key != "session_provenance"}
    localized["source"] = {
        **localized["source"],
        "url": "https://fau.simplesyllabus.com/en-US/doc/sb4d8l8wb/Fall-2026-COP-4331-002?mode=view",
    }
    localized = attach_provenance(localized)
    monkeypatch.setenv("SYLLABUS_ACQUISITION_ENABLED", "true")
    data = ask(
        "What are the learning outcomes for that class?",
        [localized],
        {"course_code": "COP4331", "term_id": "202608", "section": "002"},
    )
    assert data["status"] == "grounded_answer"
    assert data["acquisition"]["additional_source_acquisitions"] == 0
    assert data["citations"][0]["url"].startswith("https://fau.simplesyllabus.com/en-US/doc/sb4d8l8wb/")


def test_missing_information_does_not_refetch_loop():
    data = ask("What does the COP 4331 syllabus say about the cafeteria menu?", [record()], {"course_code": "COP4331", "term_id": "202608", "section": "002"})
    assert data["status"] == "grounded_answer"
    assert data["response_code"] == "SESSION_EVIDENCE_INSUFFICIENT"
    assert data["acquisition"]["additional_source_acquisitions"] == 0
    assert "did not refetch" in data["response_text"]
    assert data["citations"]
    assert data["citations"][0]["url"].startswith("https://fau.simplesyllabus.com/doc/sb4d8l8wb/")


def test_nearby_legitimate_questions_still_retrieve_after_stop_word_fix():
    evidence = [record()]
    context = {"course_code": "COP4331", "term_id": "202608", "section": "002"}
    cases = {
        "What is the course description for this class?": "course description",
        "What does the grading section say for COP 4331?": "assessments",
        "Which software design skills are learning outcomes?": "learning",
    }
    for question, expected_locator in cases.items():
        data = ask(question, evidence, context)
        assert data["response_code"] == "SESSION_EVIDENCE_ANSWER"
        assert data["acquisition"]["additional_source_acquisitions"] == 0
        assert any(expected_locator in str(item["locator"]).casefold() for item in data["citations"])


def test_tampered_client_verification_is_rejected():
    tampered = record()
    tampered["document_text"] = "invented"
    valid, errors = validate_session_records([tampered])
    assert not valid
    assert any("content_sha256" in item or "provenance" in item for item in errors)


def test_tampered_session_evidence_is_not_reported_as_accepted_or_reused(monkeypatch):
    tampered = record()
    tampered["document_text"] = "invented"
    monkeypatch.setenv("SYLLABUS_ACQUISITION_ENABLED", "false")

    data = ask(
        "What does the grading section say for COP 4331?",
        [tampered],
        {"course_code": "COP4331", "term_id": "202608", "section": "002"},
    )

    assert data["acquisition"]["session_evidence_submitted"] == 1
    assert data["acquisition"]["session_evidence_accepted"] == 0
    assert data["acquisition"]["session_evidence_matched"] == 0
    assert data["acquisition"]["session_evidence_reused"] is False


def test_contextual_reference_with_multiple_sections_requires_clarification():
    second = {key: value for key, value in record().items() if key != "session_provenance"}
    second["section_scope"] = {"section": "003"}
    second["source"] = {**second["source"], "source_id": "anotherdoc", "url": "https://fau.simplesyllabus.com/doc/anotherdoc/COP-4331?mode=view"}
    second["record_id"] = stable_syllabus_id("COP4331", "202608", "003", "anotherdoc")
    second["content_sha256"] = syllabus_content_hash(second)
    second = attach_provenance(second)
    data = ask("What does that class say about grading?", [record(), second])
    assert data["status"] == "clarification"
    assert data["response_code"] == "SOURCE_SCOPE_AMBIGUOUS"


def test_record_count_limit_is_rejected_without_partial_trust():
    valid, errors = validate_session_records([record()] * 7)
    assert valid == []
    assert "record limit exceeded" in errors[0]


def test_stable_backend_key_allows_browser_evidence_after_restart(monkeypatch):
    monkeypatch.setenv("SESSION_EVIDENCE_SIGNING_KEY", "test-only-stable-key-with-sufficient-length")
    retained = record()
    # Revalidation uses only the configured backend secret and retained browser record;
    # it does not depend on an in-process server corpus.
    valid, errors = validate_session_records([retained])
    assert errors == []
    assert valid[0]["record_id"] == retained["record_id"]


def test_legacy_signed_record_remains_valid_without_reparsing_table_whitespace():
    legacy = {key: value for key, value in record().items() if key != "session_provenance"}
    legacy["academic_sections"][-1]["text"] = "A90% - 100%B80% - 89%"
    legacy["document_text"] = "\n\n".join(
        f"{section['heading']}\n{section['text']}" for section in legacy["academic_sections"]
    )
    legacy["exact_source_text"] = legacy["document_text"]
    legacy["content_sha256"] = syllabus_content_hash(legacy)
    retained = attach_provenance(legacy)

    valid, errors = validate_session_records([retained])

    assert errors == []
    assert valid[0]["content_sha256"] == retained["content_sha256"]
    assert valid[0]["academic_sections"][-1]["text"] == "A90% - 100%B80% - 89%"


def test_provenance_survives_separate_backend_processes():
    unsigned = {key: value for key, value in record().items() if key != "session_provenance"}
    environment = os.environ.copy()
    environment["SESSION_EVIDENCE_SIGNING_KEY"] = "restart-stable-test-key-at-least-32-bytes"
    issuer = subprocess.run(
        [sys.executable, "-c", "import json,sys; from backend.session_evidence import attach_provenance; print(json.dumps(attach_provenance(json.load(sys.stdin))))"],
        input=json.dumps(unsigned), text=True, capture_output=True, check=True,
        cwd=Path(__file__).parents[1], env=environment,
    )
    validator = subprocess.run(
        [sys.executable, "-c", "import json,sys; from backend.session_evidence import validate_session_records; valid,errors=validate_session_records([json.load(sys.stdin)]); print(json.dumps({'valid':len(valid),'errors':errors}))"],
        input=issuer.stdout, text=True, capture_output=True, check=True,
        cwd=Path(__file__).parents[1], env=environment,
    )
    assert json.loads(validator.stdout) == {"valid": 1, "errors": []}


def test_missing_backend_key_fails_clearly(monkeypatch):
    monkeypatch.delenv("SESSION_EVIDENCE_SIGNING_KEY", raising=False)
    response = handle_conversation(ConversationRequest(
        message="What does the grading section say for COP 4331?",
        session_context={"course_code": "COP4331", "term_id": "202608", "section": "002"},
    ))
    assert response.status == "acquisition_failed"
    assert response.response_code == "SESSION_EVIDENCE_CONFIGURATION_ERROR"
    assert "SESSION_EVIDENCE_SIGNING_KEY is required" in response.response_text


def test_oversized_record_is_rejected_before_trust():
    oversized = record()
    oversized["document_text"] = "x" * 121_000
    valid, errors = validate_session_records([oversized])
    assert valid == []
    assert "per-record byte limit" in errors[0]


def test_concurrent_exact_acquisition_is_deduplicated(monkeypatch):
    from backend.syllabi import runtime

    monkeypatch.setenv("SYLLABUS_ACQUISITION_ENABLED", "true")
    monkeypatch.setenv("ACQUISITION_BROWSER_MODE", "headed")
    monkeypatch.setattr(runtime, "_mapping", lambda *_args: {"view_url": "https://fau.simplesyllabus.com/doc/test/exact"})
    calls = 0
    call_lock = threading.Lock()

    def fake_run(_mapping):
        nonlocal calls
        with call_lock:
            calls += 1
        time.sleep(0.1)
        return {"status": "generic_access_denied", "record": None, "duration_ms": 100, "cleanup": "attempted"}

    monkeypatch.setattr(runtime, "_run_mapping", fake_run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _index: runtime.acquire_exact_syllabus("COP4331", "202608", "002"), range(2)))
    assert calls == 1
    assert [item["status"] for item in results] == ["generic_access_denied", "generic_access_denied"]


def test_syllabus_test_budget_blocks_second_browser_start(monkeypatch):
    from backend.acquisition_budget import reset_test_budgets
    from backend.syllabi import runtime

    monkeypatch.setenv("SYLLABUS_ACQUISITION_ENABLED", "true")
    monkeypatch.setenv("ACQUISITION_BROWSER_MODE", "headed")
    monkeypatch.setenv("ACQUISITION_TEST_SYLLABUS_BUDGET", "1")
    monkeypatch.setattr(runtime, "_mapping", lambda *_args: {"view_url": "https://fau.simplesyllabus.com/doc/test/exact"})
    reset_test_budgets()
    starts = 0

    def fake_run(_mapping):
        nonlocal starts
        starts += 1
        return {"status": "generic_access_denied", "record": None, "request_count": 1, "duration_ms": 1, "cleanup": "completed"}

    monkeypatch.setattr(runtime, "_run_mapping", fake_run)
    first = runtime.acquire_exact_syllabus("COP4331", "202608", "002")
    second = runtime.acquire_exact_syllabus("COP4331", "202608", "002")
    assert first["status"] == "generic_access_denied"
    assert second["status"] == "acquisition_budget_exhausted"
    assert second["request_count"] == 0
    assert starts == 1


def test_conversation_exposes_final_and_probe_acquisition_statuses_separately(monkeypatch):
    monkeypatch.setenv("SYLLABUS_ACQUISITION_ENABLED", "true")
    monkeypatch.setattr(
        "backend.conversational_router.acquire_exact_syllabus",
        lambda *_args: {
            "status": "course_identity_mismatch",
            "probe_status": "anonymous_full_document",
            "record": None,
            "request_count": 1,
            "actual_observed_responses": 7,
            "cleanup": "completed",
        },
    )

    data = ask(
        "What does the grading section say for COP 4331?",
        [],
        {"course_code": "COP4331", "term_id": "202608", "section": "002"},
    )

    assert data["status"] == "acquisition_failed"
    assert data["acquisition"]["status"] == "course_identity_mismatch"
    assert data["acquisition"]["probe_status"] == "anonymous_full_document"


def test_question_joins_inflight_prefetch_without_a_second_acquisition(monkeypatch):
    from backend import source_cache

    monkeypatch.setenv("SOURCE_PREFETCH_ENABLED", "true")
    monkeypatch.setattr(source_cache, "_cache", source_cache.OrderedDict())
    monkeypatch.setattr(source_cache, "_inflight", {})
    key = ("syllabus", "COP4331", "202608", "002")
    evidence = record()
    acquisition_started = threading.Event()
    joined = threading.Event()
    release = threading.Event()
    calls = []

    def capture_progress(stage, outcome="started"):
        if (stage, outcome) == ("source_queue", "joined"):
            joined.set()

    def acquire():
        calls.append("acquire")
        acquisition_started.set()
        assert release.wait(5)
        return {"status": "acquired", "record": evidence, "request_count": 1}

    monkeypatch.setattr(source_cache, "progress", capture_progress)
    with ThreadPoolExecutor(max_workers=2) as pool:
        prefetch = pool.submit(source_cache.cached_source, key, acquire)
        try:
            assert acquisition_started.wait(5)
            question = pool.submit(source_cache.cached_source, key, acquire)
            assert joined.wait(5)
        finally:
            release.set()
        assert prefetch.result(timeout=5)["request_count"] == 1
        result = question.result(timeout=5)
    assert calls == ["acquire"]
    assert result["coalesced"] is True
    assert result["application_acquisition_attempts"] == 0
    assert source_cache.cached_source(key, acquire)["cache_hit"] is True


def test_different_syllabus_waits_for_active_prefetch(monkeypatch):
    from backend import conversational_router, source_cache

    monkeypatch.setenv("SOURCE_PREFETCH_ENABLED", "true")
    monkeypatch.setenv("SYLLABUS_ACQUISITION_ENABLED", "true")
    monkeypatch.setenv("ACQUISITION_BROWSER_MODE", "headed")
    monkeypatch.setenv("CATALOG_ACQUISITION_ENABLED", "false")
    monkeypatch.setattr(source_cache, "_cache", source_cache.OrderedDict())
    monkeypatch.setattr(source_cache, "_inflight", {})
    monkeypatch.setattr(conversational_router, "syllabus_mapping", lambda *_: True)
    prefetch_started = threading.Event()
    same_source_joined = threading.Event()
    other_source_waiting = threading.Event()
    release_prefetch = threading.Event()
    calls = []

    def capture_progress(stage, outcome="started"):
        if (stage, outcome) == ("source_queue", "joined"):
            same_source_joined.set()
        if (stage, outcome) == ("source_queue", "waiting_for_other_syllabus"):
            other_source_waiting.set()

    def acquire(course, term, section):
        calls.append(section)
        if section == "002":
            prefetch_started.set()
            assert release_prefetch.wait(5)
            return {"status": "acquired", "record": record(), "request_count": 1}
        return {"status": "no_exact_match", "request_count": 1}

    monkeypatch.setattr(conversational_router, "progress", capture_progress)
    monkeypatch.setattr(source_cache, "progress", capture_progress)
    monkeypatch.setattr(conversational_router, "acquire_exact_syllabus", acquire)
    scope = ("syllabus", "COP4331", "202608")
    with ThreadPoolExecutor(max_workers=3) as pool:
        prefetched = pool.submit(
            conversational_router.prefetch_section,
            conversational_router.PrefetchSection(course="COP4331", term="202608", section="002"),
        )
        try:
            assert prefetch_started.wait(5)
            same_section = pool.submit(conversational_router._acquire_source, *scope, "002")
            other_section = pool.submit(conversational_router._acquire_source, *scope, "003")
            assert same_source_joined.wait(5)
            assert other_source_waiting.wait(5)
            assert calls == ["002"]
        finally:
            release_prefetch.set()
        assert prefetched.result(timeout=5)["sources"]["syllabus"] == "acquired"
        assert same_section.result(timeout=5)["coalesced"] is True
        assert other_section.result(timeout=5)["status"] == "no_exact_match"
    assert calls == ["002", "003"]


def test_parallel_syllabus_fetch_reserves_foreground_slot_and_joins_same_source(monkeypatch):
    from backend import conversational_router, source_cache
    from backend.syllabi import runtime

    for key, value in {
        "ACQUISITION_PARALLEL_SYLLABUS_FETCH": "true",
        "ACQUISITION_REUSE_BROWSER": "true",
        "ACQUISITION_BROWSER_MODE": "headed",
        "SOURCE_PREFETCH_ENABLED": "true",
        "SYLLABUS_ACQUISITION_ENABLED": "true",
        "CATALOG_ACQUISITION_ENABLED": "false",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(source_cache, "_cache", source_cache.OrderedDict())
    monkeypatch.setattr(source_cache, "_inflight", {})
    monkeypatch.setattr(conversational_router, "syllabus_mapping", lambda *_: True)
    background_started, foreground_started, joined, release = (threading.Event() for _ in range(4))
    calls = []

    def read_mapping(mapping, *_args, reuse_browser):
        assert reuse_browser
        course = mapping["course_code"]
        calls.append(course)
        (background_started if course == "COP4331" else foreground_started).set()
        assert release.wait(5)
        assert not source_cache.current_acquisition_cancelled()
        return {"status": "no_exact_match", "request_count": 1}

    def capture_progress(stage, outcome="started"):
        if (stage, outcome) == ("source_queue", "joined"):
            joined.set()

    monkeypatch.setattr(runtime, "_read_mapping", read_mapping)
    monkeypatch.setattr(source_cache, "progress", capture_progress)
    monkeypatch.setattr(conversational_router, "acquire_exact_syllabus",
                        lambda course, *_: runtime._run_mapping({"course_code": course}))
    with ThreadPoolExecutor(max_workers=3) as pool:
        background = pool.submit(conversational_router.prefetch_section,
                                 conversational_router.PrefetchSection(course="COP4331", term="202608", section="002"))
        try:
            assert background_started.wait(5)
            foreground = pool.submit(conversational_router._acquire_source, "syllabus", "MAP3305", "202608", "001")
            same_source = pool.submit(conversational_router._acquire_source, "syllabus", "COP4331", "202608", "002")
            assert foreground_started.wait(5)
            assert joined.wait(5)
            third = conversational_router.prefetch_section(
                conversational_router.PrefetchSection(course="CAP4773", term="202608", section="001"),
            )
            assert third["status"] == "busy"
        finally:
            release.set()
        assert background.result(timeout=5)["sources"]["syllabus"] == "no_exact_match"
        assert foreground.result(timeout=5)["status"] == "no_exact_match"
        assert same_source.result(timeout=5)["coalesced"]
    assert calls == ["COP4331", "MAP3305"]


def test_foreground_question_preempts_unrelated_background_prefetch(monkeypatch):
    from backend import conversational_router, source_cache

    monkeypatch.setenv("SOURCE_PREFETCH_ENABLED", "true")
    monkeypatch.setenv("SYLLABUS_ACQUISITION_ENABLED", "true")
    monkeypatch.setenv("ACQUISITION_BROWSER_MODE", "headed")
    monkeypatch.setenv("CATALOG_ACQUISITION_ENABLED", "false")
    monkeypatch.setattr(source_cache, "_cache", source_cache.OrderedDict())
    monkeypatch.setattr(source_cache, "_inflight", {})
    monkeypatch.setattr(conversational_router, "syllabus_mapping", lambda *_: True)

    cap_started = threading.Event()
    cap_cancelled = threading.Event()
    order = []

    def acquire(course, term, section):
        order.append(("start", course))
        if course == "CAP4773":
            cap_started.set()
            deadline = threading.Event()
            for _ in range(100):
                if source_cache.current_acquisition_cancelled():
                    cap_cancelled.set()
                    order.append(("preempted", course))
                    return {"status": "prefetch_preempted", "record": None, "request_count": 0}
                deadline.wait(0.02)
            return {"status": "acquired", "record": record(), "request_count": 1}
        order.append(("acquired", course))
        return {"status": "acquired", "record": record(), "request_count": 1}

    monkeypatch.setattr(conversational_router, "acquire_exact_syllabus", acquire)
    with ThreadPoolExecutor(max_workers=2) as pool:
        bg = pool.submit(
            conversational_router.prefetch_section,
            conversational_router.PrefetchSection(course="CAP4773", term="202701", section="003"),
        )
        assert cap_started.wait(5)
        fg_res = pool.submit(
            conversational_router._acquire_source, "syllabus", "MAP3305", "202701", "001",
        ).result(timeout=5)
        bg_res = bg.result(timeout=5)

    assert cap_cancelled.is_set()
    assert bg_res["sources"]["syllabus"] == "prefetch_preempted"
    assert fg_res["status"] == "acquired"
    assert ("preempted", "CAP4773") in order
    assert order.index(("preempted", "CAP4773")) < order.index(("acquired", "MAP3305"))


def test_browser_worker_observes_unrelated_prefetch_cancellation(monkeypatch):
    from backend import source_cache
    from backend.syllabi import runtime

    started = threading.Event()
    cancelled = threading.Event()
    monkeypatch.setenv("ACQUISITION_REUSE_BROWSER", "true")
    monkeypatch.setattr(source_cache, "_preempted_prefetch", None)

    def read_mapping(*args, reuse_browser):
        assert reuse_browser
        assert not source_cache.current_acquisition_cancelled()
        started.set()
        assert cancelled.wait(5)
        return {"status": "prefetch_preempted" if source_cache.current_acquisition_cancelled() else "acquired"}

    def prefetch():
        with source_cache.background_prefetch_scope("CAP4773", term="202701", section="003"):
            return runtime._run_mapping({})

    monkeypatch.setattr(runtime, "_read_mapping", read_mapping)
    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(prefetch)
        try:
            assert started.wait(5)
            assert not source_cache.preempt_unrelated_prefetch({"CAP4773"})
            assert source_cache.preempt_unrelated_prefetch({"MAP3305"})
        finally:
            cancelled.set()
        assert request.result(timeout=5)["status"] == "prefetch_preempted"


def test_preempted_prefetch_resumes_after_foreground_request_finishes(monkeypatch):
    from backend import conversational_router, source_cache

    monkeypatch.setenv("SOURCE_PREFETCH_ENABLED", "true")
    monkeypatch.setenv("SYLLABUS_ACQUISITION_ENABLED", "true")
    monkeypatch.setenv("ACQUISITION_BROWSER_MODE", "headed")
    monkeypatch.setenv("CATALOG_ACQUISITION_ENABLED", "false")
    monkeypatch.setenv("SESSION_EVIDENCE_SIGNING_KEY", "offline-resume-prefetch-fixture-key")
    monkeypatch.setattr(source_cache, "_cache", source_cache.OrderedDict())
    monkeypatch.setattr(source_cache, "_inflight", {})
    monkeypatch.setattr(source_cache, "_preempted_prefetch", None)
    monkeypatch.setattr(conversational_router, "syllabus_mapping", lambda *_: True)

    cap_started = threading.Event()
    cap_resumed_done = threading.Event()
    calls = []

    def acquire(course, term, section):
        calls.append(course)
        if course == "CAP4773" and len([c for c in calls if c == "CAP4773"]) == 1:
            cap_started.set()
            waiter = threading.Event()
            for _ in range(100):
                if source_cache.current_acquisition_cancelled():
                    return {"status": "prefetch_preempted", "record": None, "request_count": 0}
                waiter.wait(0.02)
            return {"status": "acquired", "record": record(), "request_count": 1}
        if course == "CAP4773":
            cap_resumed_done.set()
            return {"status": "acquired", "record": record(), "request_count": 1}
        return {"status": "acquired", "record": record(), "request_count": 1}

    monkeypatch.setattr(conversational_router, "acquire_exact_syllabus", acquire)
    with ThreadPoolExecutor(max_workers=2) as pool:
        bg = pool.submit(
            conversational_router.prefetch_section,
            conversational_router.PrefetchSection(course="CAP4773", term="202701", section="003"),
        )
        assert cap_started.wait(5)
        res = conversational_router.handle_conversation(conversational_router.ConversationRequest(
            message="What topics are covered in MAP3305?",
            selected_sections=[{"course": "MAP 3305", "term": "202701", "section": "001", "crn": "15394"}],
        ))
        assert bg.result(timeout=5)["sources"]["syllabus"] == "prefetch_preempted"
        assert res.source_scope["course_code"] == "MAP3305"
        assert cap_resumed_done.wait(5)
    assert calls == ["CAP4773", "MAP3305", "CAP4773"]
