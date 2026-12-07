from fastapi.testclient import TestClient

from backend.api import app


client = TestClient(app)


def test_runtime_config_uses_bounded_conversation_timeout(monkeypatch):
    monkeypatch.delenv("SOURCE_PREFETCH_ENABLED", raising=False)
    monkeypatch.setenv("CONVERSATION_REQUEST_TIMEOUT_SECONDS", "75")
    assert client.get("/runtime-config").json() == {"conversation_request_timeout_ms": 75000, "source_prefetch_enabled": False, "banner_syllabus_available": False}

    monkeypatch.setenv("SYLLABUS_BANNER_LOOKUP_ENABLED", "true")
    monkeypatch.setenv("SYLLABUS_ACQUISITION_ENABLED", "true")
    monkeypatch.setenv("ACQUISITION_BROWSER_MODE", "headed")
    assert client.get("/runtime-config").json()["banner_syllabus_available"] is True
    monkeypatch.setenv("SYLLABUS_ACQUISITION_ENABLED", "false")
    assert client.get("/runtime-config").json()["banner_syllabus_available"] is False

    monkeypatch.setenv("CONVERSATION_REQUEST_TIMEOUT_SECONDS", "999")
    assert client.get("/runtime-config").json()["conversation_request_timeout_ms"] == 120000

    monkeypatch.setenv("CONVERSATION_REQUEST_TIMEOUT_SECONDS", "invalid")
    assert client.get("/runtime-config").json()["conversation_request_timeout_ms"] == 75000


def test_get_all_courses():
    response = client.get("/courses")
    assert response.status_code == 200

    data = response.json()

    assert "count" in data
    assert "courses" in data
    assert data["count"] > 0


def test_courses_report_only_enabled_exact_approved_information_sources(monkeypatch):
    monkeypatch.setenv("CATALOG_ACQUISITION_ENABLED", "true")
    monkeypatch.setenv("SYLLABUS_ACQUISITION_ENABLED", "true")
    response = client.get("/courses")
    assert response.status_code == 200
    records = response.json()["courses"]
    cap = next(record for record in records if record["COURSE"].replace(" ", "") == "CAP4773")
    map_course = next(record for record in records if record["COURSE"].replace(" ", "") == "MAP3305")
    assert cap["INFORMATION_SOURCE_MAPPINGS"] == ["course_description", "syllabus"]
    assert cap["INFORMATION_SOURCES"] == ["course_description", "syllabus"]
    assert map_course["INFORMATION_SOURCE_MAPPINGS"] == ["syllabus"]
    assert map_course["INFORMATION_SOURCES"] == ["syllabus"]


def test_courses_do_not_advertise_disabled_source_workflows(monkeypatch):
    monkeypatch.setenv("CATALOG_ACQUISITION_ENABLED", "false")
    monkeypatch.setenv("SYLLABUS_ACQUISITION_ENABLED", "true")
    records = client.get("/courses").json()["courses"]
    cap = next(record for record in records if record["COURSE"].replace(" ", "") == "CAP4773")
    assert cap["INFORMATION_SOURCE_MAPPINGS"] == ["course_description", "syllabus"]
    assert cap["INFORMATION_SOURCES"] == ["syllabus"]


def test_courses_advertise_opt_in_syllabus_discovery_without_claiming_static_mapping(monkeypatch):
    monkeypatch.setenv("CATALOG_ACQUISITION_ENABLED", "false")
    monkeypatch.setenv("SYLLABUS_ACQUISITION_ENABLED", "true")
    monkeypatch.setenv("SYLLABUS_AUTO_DISCOVERY_ENABLED", "true")

    records = client.get("/courses").json()["courses"]
    unmapped_course = next(record for record in records if record["COURSE"].replace(" ", "") == "EGN3343")

    assert unmapped_course["INFORMATION_SOURCE_MAPPINGS"] == []
    assert unmapped_course["INFORMATION_SOURCES"] == ["syllabus"]
    assert unmapped_course["INFORMATION_SOURCE_DISCOVERY"] == ["syllabus"]


def test_get_cap_4773_sections():
    response = client.get(
        "/sections",
        params={"course": "CAP 4773"},
    )

    assert response.status_code == 200

    data = response.json()

    assert data["count"] > 0

    for section in data["sections"]:
        assert section["COURSE"].upper() == "CAP 4773"


def test_get_section_by_crn():
    response = client.get(
        "/sections",
        params={"crn": "19417"},
    )

    assert response.status_code == 200

    data = response.json()

    assert data["count"] == 1
    assert str(data["sections"][0]["CRN"]) == "19417"


def test_department_filter():
    response = client.get(
        "/courses",
        params={"department": "CAP"},
    )

    assert response.status_code == 200

    data = response.json()

    assert data["count"] > 0

    for course in data["courses"]:
        assert course["COURSE"].upper().startswith("CAP")


def test_online_modality_filter():
    response = client.get(
        "/courses",
        params={"modality": "online"},
    )

    assert response.status_code == 200

    data = response.json()

    assert data["count"] > 0
    assert data["filters"]["modality"] == "online"


def test_planner_chat_conflict_uses_scoped_banner_rows(monkeypatch):
    from backend.course_data import scheduling_adapter

    def banner_rows(term, codes):
        assert term == "202701"
        assert set(codes) == {"CAP4773", "MAP3305"}
        return {
            code: {"stale": False, "sections": [{
                "term": term, "crn": str(91001 + index), "course_code": code, "section": "001",
                "meetings": [{"days": ["Tuesday"], "display_start_time": "04:00 PM",
                              "display_end_time": "05:00 PM"}],
            }]}
            for index, code in enumerate(codes)
        }

    monkeypatch.setattr(scheduling_adapter, "get_semester_courses", banner_rows)
    payload = {
        "message": "Do these classes conflict?",
        "use_live_schedule": True,
        "sections": [
            {"course": "CAP 4773", "crn": "91001", "section": "001", "term": "202701"},
            {"course": "MAP 3305", "crn": "91002", "section": "001", "term": "202701"},
        ],
    }
    result = client.post("/conversation", json=payload).json()
    assert result["response_code"] == "SCHEDULE_CONFLICT_FOUND"
    assert result["engine_executed"] is True

    third = {"course": "CDA4240C", "crn": "91003", "section": "001", "term": "202701"}
    larger_schedule = {**payload, "sections": [*payload["sections"], third]}
    unclear = client.post("/conversation", json=larger_schedule).json()
    assert unclear["status"] == "clarification"
    assert "Which two" in unclear["response_text"]
    named = client.post("/conversation", json={
        **larger_schedule, "message": "Do CAP 4773 and MAP 3305 conflict?",
    }).json()
    assert named["response_code"] == "SCHEDULE_CONFLICT_FOUND"

    monkeypatch.setattr(scheduling_adapter, "get_semester_courses", lambda term, codes: {
        code: {"stale": True, "sections": []} for code in codes
    })
    result = client.post("/conversation", json=payload).json()
    assert result["response_code"] == "LIVE_SCHEDULE_UNAVAILABLE"
    assert result["engine_executed"] is False

def test_filtered_section_search_returns_matching_sections_across_courses(monkeypatch):
    from backend import api

    def row(crn, course, title, campus="Boca Raton", seats=4, instructor="Jane Smith", term="202608"):
        return {
            "courseReferenceNumber": str(crn), "subjectCourse": course, "courseTitle": title,
            "term": term, "sequenceNumber": "001", "campusDescription": campus,
            "instructionalMethodDescription": "In-Person", "seatsAvailable": seats,
            "faculty": [{"displayName": instructor}],
        }

    rows = [
        row(10001, "COP1000", "Intro to Data Systems"),
        row(10002, "COP2000", "Data Structures and Systems"),
        row(10003, "COP3000", "Data Systems", seats=0),
        row(10004, "COP4000", "Data Systems", campus="Davie"),
        row(10005, "COP5000", "Data Systems", instructor="John Jones"),
        row(10006, "COP6000", "Operating Systems"),
        row(10007, "COP7000", "Data Systems", term="202701"),
        row(10008, "CDA4240C", "Data Systems"),
    ]

    def fetch(term, subject, number, *, max_sections):
        assert (term, subject, number, max_sections) == ("202608", "COP", "", 300)
        return {"data": rows}

    monkeypatch.setattr(api, "retrieve_courses", fetch)
    response = client.get("/sections/search", params={
        "term": "202608", "subject": "cop", "campus": "boca", "instructor": "smith",
        "keyword": "DATA systems", "modality": "in-person", "open_only": "true",
    })
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 2
    assert [section["COURSE"] for section in payload["sections"]] == ["COP1000", "COP2000"]


def test_filtered_section_search_reports_broad_queries_without_partial_results(monkeypatch):
    from backend import api
    from backend.course_data.banner_collector import collect_all_pages

    calls = []

    def fetch(term, subject, number, *, max_sections):
        def page(offset):
            calls.append(offset)
            return {"success": True, "totalCount": 301, "data": [{"term": term, "courseReferenceNumber": "10001"}]}
        return collect_all_pages(page, max_sections=max_sections)

    monkeypatch.setattr(api, "retrieve_courses", fetch)
    response = client.get("/sections/search", params={"term": "202608", "subject": "COP"})
    assert response.status_code == 422
    assert "Add a course number" in response.json()["detail"]
    assert calls == [0]
