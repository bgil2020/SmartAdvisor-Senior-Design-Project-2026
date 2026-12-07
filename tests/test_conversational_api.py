"""Tests for the Conversational Assistant API endpoint (POST /conversation)."""
from fastapi.testclient import TestClient
from backend.api import app

client = TestClient(app)


def test_complete_compatibility_request_executes_engine():
    """Valid message with complete synthetic student profile executes compatibility engine."""
    payload = {
        "message": "Can I take COP 4331 and MAP 3305 together?",
        "student_id": "Z24567901",
        "recent_difficulty": 1,
        "satisfied_with_performance": "yes",
        "work_hours": 5.0,
        "preferred_max_credits": 15.0,
        "recent_courses": ["CDA4240C", "CDA4102", "MAC2313"],
    }
    resp = client.post("/conversation", json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "engine_executed"
    assert data["engine_executed"] is True
    assert data["safe_to_route"] is True
    assert data["disposition"] == "route_core_engine"
    assert data["target_handler"] == "course_compatibility_engine"
    assert "COP4331" in data["extracted_courses"]
    assert "MAP3305" in data["extracted_courses"]
    assert data["engine_result"] is not None
    assert "assessment" in data["engine_result"]
    assert data["engine_result"]["success"] is True


def test_missing_student_context_does_not_execute_engine():
    """Compatibility query recognized, but missing student context returns clarification without engine execution."""
    payload = {
        "message": "Can I take COP 4331 and MAP 3305 together?",
        # No student_id or workload details provided
    }
    resp = client.post("/conversation", json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "clarification"
    assert data["engine_executed"] is False
    assert data["safe_to_route"] is True
    assert data["target_handler"] == "course_compatibility_engine"
    assert "student_id" in data["missing_context"]
    assert "work_hours" in data["missing_context"]
    assert data["engine_result"] is None
    assert data["actionable_guidance"] is not None


def test_planner_compatibility_compares_exact_syllabi_and_meeting_times(monkeypatch):
    import pandas as pd
    from backend import conversational_router
    from backend.rag import service
    from backend.rag.generation import GroundedProposal

    monkeypatch.setenv("CONVERSATIONAL_PARSER_MODE", "deterministic")
    monkeypatch.setenv("RAG_GENERATION_MODE", "fallback")
    sections = [
        {"course": "CAP4773", "section": "003", "crn": "19409", "term": "202701"},
        {"course": "MAP3305", "section": "001", "crn": "15394", "term": "202701"},
    ]
    catalog = pd.DataFrame([
        {"COURSE": "CAP4773", "SECT": "003", "CRN": 19409, "TERM": 202701,
         "DAYS": "W", "BEG TIME": "04:00 PM", "END TIME": "06:50 PM", "METHOD": "In Person"},
        {"COURSE": "MAP3305", "SECT": "001", "CRN": 15394, "TERM": 202701,
         "DAYS": "MWF", "BEG TIME": "12:00 PM", "END TIME": "12:50 PM", "METHOD": "In Person"},
    ])
    monkeypatch.setattr(conversational_router, "get_live_scheduling_catalog", lambda *_: catalog)

    def syllabus(course, section, topics):
        return {
            "record_id": f"{course}-{section}", "record_category": "syllabus",
            "course_code": course, "term_scope": {"term_id": "202701", "term_name": "Spring 2027"},
            "section_scope": {"section": section}, "title": course,
            "source": {"url": f"https://fau.simplesyllabus.com/doc/{course}"},
            "content_sha256": "0" * 64,
            "academic_sections": [{"heading": "Course Topical Outline", "locator": "heading:Course Topical Outline", "text": topics}],
        }

    records = [
        syllabus("CAP4773", "003", "Data wrangling and regression."),
        syllabus("MAP3305", "001", "Differential equations and Laplace transforms."),
        syllabus("MAP3305", "004", "Unrelated section content."),
    ]
    monkeypatch.setattr(conversational_router, "validate_session_records", lambda _: (records, []))
    payload = {"message": "Can I take CAP4773 and MAP3305 together?", "selected_sections": sections, "use_live_schedule": True}
    data = client.post("/conversation", json=payload).json()
    assert data["response_code"] == "PLANNER_COURSE_COMPARISON", data
    assert "Data wrangling" in data["response_text"]
    assert "Laplace transforms" in data["response_text"]
    assert "Unrelated section" not in data["response_text"]
    assert data["engine_result"]["has_conflict"] is False
    assert {(citation["course_code"], citation["section"]) for citation in data["citations"]} == {
        ("CAP4773", "003"), ("MAP3305", "001"),
    }
    catalog.loc[1, ["BEG TIME", "END TIME"]] = ["04:30 PM", "05:20 PM"]
    conflict = client.post("/conversation", json=payload).json()
    assert conflict["engine_result"]["has_conflict"] is True
    assert "meeting-time conflict" in conflict["response_text"]

    class TopicProvider:
        def generate(self, question, evidence):
            assert "do not establish dated or weekly coverage" in question
            assert {item.course_code for item in evidence} == {"CAP4773", "MAP3305"}
            return GroundedProposal(answer="The syllabi describe different main topics.",
                                    cited_source_ids=[item.chunk_id for item in evidence])

    monkeypatch.setattr(service, "provider_from_environment", TopicProvider)
    generated = client.post("/conversation", json=payload).json()
    assert generated["generation_source"] == "provider"
    assert "do not verify when shared topics are taught" in generated["response_text"]

    def forbidden(*args, **kwargs):
        raise AssertionError("This path should not call the model parser or fetch a syllabus")

    monkeypatch.setattr(conversational_router, "parse_query", forbidden)
    monkeypatch.setattr(conversational_router, "_acquire_source", forbidden)
    for wording in ("Do these classes conflict?", "Do CAP4773 and MAP3305 have a time conflict?"):
        schedule_only = client.post("/conversation", json={**payload, "message": wording}).json()
        assert schedule_only["response_code"] == "SCHEDULE_CONFLICT_FOUND", schedule_only
        assert schedule_only["parser_source"] == "deterministic"
        assert not schedule_only["citations"]

    monkeypatch.setattr(conversational_router, "get_live_scheduling_catalog", forbidden)
    topics_only = client.post("/conversation", json={
        **payload, "message": "Do the topics covered in CAP4773 and MAP3305 overlap?",
    }).json()
    assert topics_only["response_code"] == "PLANNER_COURSE_COMPARISON", topics_only
    assert "Meeting times" not in topics_only["response_text"]
    assert {source["course_code"] for source in topics_only["citations"]} == {"CAP4773", "MAP3305"}


def test_advisor_escalation_does_not_execute_engine():
    """Requests requiring official university action are escalated without engine execution."""
    payload = {"message": "Can you register me for COP 3530?"}
    resp = client.post("/conversation", json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "escalation"
    assert data["engine_executed"] is False
    assert data["safe_to_route"] is False
    assert data["disposition"] == "advisor_escalation"
    assert data["target_handler"] == "academic_advisor"


def test_rag_missing_source_does_not_execute_core_engine():
    """Informational questions fail closed when the local corpus lacks the course."""
    payload = {"message": "What topics are covered in COP 3530?"}
    resp = client.post("/conversation", json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "no_relevant_evidence"
    assert data["engine_executed"] is False
    assert data["rag_executed"] is True
    assert data["safe_to_route"] is False
    assert data["disposition"] == "future_rag_candidate"


def test_conflicting_details_returns_clarification():
    """Conflicting time or modality constraints return clarification without routing."""
    payload = {"message": "Can I take COP 3330 online and in-person?"}
    resp = client.post("/conversation", json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "clarification"
    assert data["engine_executed"] is False


def test_schedule_conflict_detection_executes_engine():
    """Scheduling conflict intent executes real overlap detector when valid sections provided."""
    payload = {"message": "Do COP 3530C section 001 and MAC 2312 section 006 overlap?"}
    resp = client.post("/conversation", json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "engine_executed"
    assert data["engine_executed"] is True
    assert data["response_code"] == "SCHEDULE_CONFLICT_FOUND"
    assert data["target_handler"] == "scheduling_engine"
    assert "COP3530C" in data["extracted_courses"]
    assert "MAC2312" in data["extracted_courses"]
    assert data["engine_result"] is not None
    assert data["engine_result"]["has_conflict"] is True
    assert "T, R" in data["engine_result"]["shared_days"]


def test_schedule_conflict_non_overlapping_pair():
    """Non-overlapping sections execute real engine and return no-conflict outcome."""
    payload = {"message": "Do COP 3530C section 001 and MAC 2312 section 002 overlap?"}
    resp = client.post("/conversation", json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "engine_executed"
    assert data["engine_executed"] is True
    assert data["response_code"] == "NO_SCHEDULE_CONFLICT"
    assert data["engine_result"]["has_conflict"] is False


def test_alternative_section_search_executes_engine():
    """Alternative section search executes find_alternative_sections with real catalog data."""
    payload = {
        "message": "Find another section of COP 3530C section 001 that fits around my schedule.",
        "target_section": "20158",
        "selected_sections": ["17077"],
    }
    resp = client.post("/conversation", json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "engine_executed"
    assert data["engine_executed"] is True
    assert data["response_code"] == "ALTERNATIVE_SECTIONS_FOUND"
    assert data["engine_result"]["count"] == 2
    assert len(data["engine_result"]["alternatives"]) == 2


def test_alternative_section_missing_schedule_clarification():
    """Alternative section request missing enrolled schedule context asks for clarification."""
    payload = {
        "message": "Find another section of COP 3530C section 001 that fits around my schedule.",
        "target_section": "20158",
        # selected_sections omitted
    }
    resp = client.post("/conversation", json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "clarification"
    assert data["engine_executed"] is False
    assert data["response_code"] == "MISSING_SCHEDULE_CONTEXT"
    assert "selected_sections" in data["missing_context"]


def test_online_override_directed_to_structured_ui():
    """Override intent is recognized and directed to the existing structured form."""
    payload = {"message": "Can I take COP 3330 online because I am deployed in the military?"}
    resp = client.post("/conversation", json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "engine_unavailable"
    assert data["engine_executed"] is False
    assert data["target_handler"] == "online_override_eligibility_engine"
    assert "Online Course Override Evaluator" in data["response_text"]


def test_unsupported_query():
    """Out-of-scope query receives honest unsupported response."""
    payload = {"message": "What grade will I get if I take COP 3530 and CEN 4010?"}
    resp = client.post("/conversation", json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "unsupported"
    assert data["engine_executed"] is False
    assert data["safe_to_route"] is False
    assert data["disposition"] == "unsupported"


def test_empty_message_validation():
    """Empty or whitespace-only message is rejected with 422 or 400."""
    resp = client.post("/conversation", json={"message": ""})
    assert resp.status_code in [400, 422]


def test_invalid_workload_parameters_validation():
    """Out-of-range workload context is rejected with 422 validation error."""
    resp = client.post(
        "/conversation",
        json={"message": "Can I take COP 3330 and CEN 4010?", "recent_difficulty": 10},
    )
    assert resp.status_code == 422


def test_general_chat_handles_unrelated_question_warmly_with_offline_fallback(monkeypatch):
    """Casual greetings like 'how are you' avoid robotic unsupported-scope errors."""
    monkeypatch.setenv("CONVERSATIONAL_PARSER_MODE", "deterministic")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    resp = client.post(
        "/conversation",
        json={
            "message": "how are you",
            "selected_sections": [
                {"course": "CAP4773", "section": "003", "crn": "19409", "term": "202701"},
                {"course": "MAP3305", "section": "001", "crn": "15394", "term": "202701"},
            ],
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "general_chat"
    assert data["disposition"] == "general_chat"
    assert data["target_handler"] == "general_llm_chat"
    assert data["engine_executed"] is False
    assert data["safe_to_route"] is False
    assert data["extracted_courses"] == []
    assert data["actionable_guidance"] is None
    assert "not enabled" not in data["response_text"].lower()
    assert "this prototype can currently help" not in data["response_text"].lower()


def test_general_chat_uses_llm_provider_when_hybrid_or_openrouter_configured(monkeypatch):
    """Unrelated prompts classified as unsupported_scope or general_chat receive an LLM reply."""
    from types import SimpleNamespace
    from unittest.mock import patch
    import httpx
    from backend.app.conversational.general_chat import generate_general_chat_reply
    from backend.app.conversational.parser_contract import CanonicalParsingResult, INTENT_GENERAL_CHAT

    monkeypatch.setenv("CONVERSATIONAL_PARSER_MODE", "hybrid")
    monkeypatch.setenv("RAG_GENERATION_MODE", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_TEST_REQUEST_BUDGET", raising=False)

    captured_payloads = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json as _json
        captured_payloads.append(_json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "model": "openrouter/test-free",
                "choices": [{"message": {"content": "Doing great, thanks for asking! Happy to chat or help with your classes anytime."}}],
            },
        )

    parsed = CanonicalParsingResult(
        raw_message="how are you",
        intent=INTENT_GENERAL_CHAT,
        parser_source="llm",
        model_id="gemini-3.5-flash-lite",
    )

    real_client_cls = httpx.Client

    def mock_client_factory(*args, **kwargs):
        return real_client_cls(transport=httpx.MockTransport(handler))

    with (
        patch("backend.conversational_router.parse_query", return_value=parsed),
        patch("backend.app.conversational.general_chat.httpx.Client", side_effect=mock_client_factory),
    ):
        resp = client.post(
            "/conversation",
            json={
                "message": "how are you",
                "student_id": "Z24567901",
                "work_hours": 15,
                "recent_difficulty": 4,
                "conversation_history": [
                    {"role": "user", "text": "What topics are covered in map?"},
                    {"role": "assistant", "text": "Ordinary differential equations.", "courses": ["MAP3305"]},
                ],
            },
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "general_chat"
    assert data["generation_source"] == "provider"
    assert data["generation_fallback_used"] is False
    assert "Doing great, thanks for asking!" in data["response_text"]
    assert captured_payloads
    serialized = str(captured_payloads[0])
    assert "Z24567901" not in serialized
    assert "work_hours" not in serialized
