from html import escape

import pytest

from backend.syllabi import banner_lookup

DOWNLOAD = "https://lmsapps.fau.edu/syllabus/syllabussearch/pdf/202608119067"
HANDOFF = "https://fau.simplesyllabus.com/ui/syllabus-redirect?fixture=opaque"
TAB = f"""
<a href="{escape(DOWNLOAD)}">Download Link</a>
<span id="term">202608</span>
<span id="courseReferenceNumber">19067</span>
<span id="subject">CDA-Computer Design</span>
<span id="courseNumber">4240C</span>
<span id="sectionNumber">001</span>
"""


class Response:
    def __init__(self, status, text="", location=None):
        self.status_code = status
        self.text = text
        self.headers = {"Location": location} if location else {}
        self.is_redirect = bool(location)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_content(self, _size):
        yield self.text.encode()


class Session:
    def __init__(self, tab=TAB, redirect=HANDOFF):
        self.calls = []
        self.tab = tab
        self.redirect = redirect

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def request(self, method, url, **options):
        self.calls.append((method, url))
        assert options["allow_redirects"] is False and options["stream"] is True
        if url == banner_lookup.BROWSE_URL:
            return Response(302, location="/StudentRegistrationSsb/ssb/registration/registration")
        if url.endswith("/registration/registration"):
            return Response(200, '<meta name="synchronizerToken" content="fixture-anonymous-verifier">')
        if url == banner_lookup.TERM_URL:
            assert options["data"]["term"] == "202608"
            return Response(200)
        if url == banner_lookup.TAB_URL:
            assert method == "POST"
            assert options["data"] == {"term": "202608", "courseReferenceNumber": "19067"}
            assert options["headers"]["X-Synchronizer-Token"] == "fixture-anonymous-verifier"
            return Response(200, self.tab)
        assert url == DOWNLOAD and "headers" not in options
        return Response(302, location=self.redirect)


@pytest.mark.parametrize(("tab", "redirect", "status", "count"), [
    (TAB, HANDOFF, "banner_public_handoff_selected", 5),
    (TAB.replace(">001<", ">002<"), HANDOFF, "banner_identity_mismatch", 4),
    (TAB.replace(DOWNLOAD, "https://untrusted.example/path"), HANDOFF, "banner_syllabus_link_unavailable", 4),
    (TAB, "https://untrusted.example/doc/x", "banner_redirect_rejected", 5),
])
def test_banner_resolver_is_scoped_and_bounded(tab, redirect, status, count):
    session = Session(tab, redirect)
    result = banner_lookup.resolve_banner_syllabus("CDA4240C", "202608", "001", "19067", session_factory=lambda: session)
    assert result["status"] == status and result["request_count"] == count
    assert len(session.calls) == count
    assert all(url != HANDOFF for _, url in session.calls)
    if result["mapping"]:
        assert result["mapping"]["view_url"] == HANDOFF
    else:
        assert result["mapping"] is None


@pytest.mark.parametrize(("final_host", "prefetch"), [
    ("fau.simplesyllabus.com", False),
    ("fau.simplesyllabus.com", True),
    ("untrusted.example", False),
])
@pytest.mark.parametrize("browser_mode", ["headed", "headless"])
def test_conversation_uses_banner_and_cites_final_validated_document(monkeypatch, final_host, prefetch, browser_mode):
    from fastapi.testclient import TestClient

    from backend import source_cache
    from backend.api import app
    from backend.syllabi import runtime

    for name, value in {
        "SYLLABUS_BANNER_LOOKUP_ENABLED": "true", "SYLLABUS_ACQUISITION_ENABLED": "true",
        "ACQUISITION_BROWSER_MODE": browser_mode, "SYLLABUS_AUTO_DISCOVERY_ENABLED": "false",
        "CONVERSATIONAL_PARSER_MODE": "deterministic", "RAG_GENERATION_MODE": "fallback",
        "SESSION_EVIDENCE_SIGNING_KEY": "offline-banner-fixture-signing-key-only",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("ACQUISITION_REUSE_BROWSER", str(browser_mode == "headless").lower())
    monkeypatch.setenv("SOURCE_PREFETCH_ENABLED", str(prefetch).lower())
    monkeypatch.setattr(source_cache, "_cache", source_cache.OrderedDict())
    session = Session()
    monkeypatch.setattr(runtime, "resolve_banner_syllabus", lambda *args: banner_lookup.resolve_banner_syllabus(
        *args, session_factory=lambda: session,
    ))
    monkeypatch.setattr(runtime, "claim_test_budget", lambda kind: {"allowed": kind == "syllabus", "enforced": False})

    class Browser:
        last_html = """<main data-syllabus-document>
        <h1>CDA 4240C-001</h1><p>Fall 2026</p>
        <h2>Course Description</h2><p>Synthetic course description.</p>
        <h2>Course Evaluation Method</h2><p>Labs and an exam are assessed.</p></main>"""
        final_url = f"https://{final_host}/en-US/doc/zwhz6fwyv"

        def __init__(self, **options):
            assert options["document_id"] == ""
            assert options["visible"] == (browser_mode == "headed")
            assert options.get("reuse_browser", False) == (browser_mode == "headless")

    def probe(browser, url, *, limits):
        assert url == HANDOFF
        return {"status": "anonymous_full_document", "logical_navigations": 1}

    monkeypatch.setattr(runtime, "PlaywrightSession", Browser)
    monkeypatch.setattr(runtime, "probe_browser_session", probe)
    client = TestClient(app)
    selection = {"course": "CDA4240C", "term": "202608", "section": "001", "crn": "19067"}
    if prefetch:
        assert client.post("/conversation/prefetch", json=selection).json() == {
            "status": "complete", "sources": {"syllabus": "acquired"},
        }
    result = client.post("/conversation", json={
        "message": "What grading information is in the syllabus for CDA 4240C?",
        "selected_sections": [selection],
    }).json()

    if final_host != "fau.simplesyllabus.com":
        assert result["status"] == "acquisition_failed"
        assert result["acquisition"]["status"] == "banner_redirect_rejected"
        assert not result["citations"]
        return

    assert result["status"] == "grounded_answer", result.get("acquisition")
    assert result["acquisition"]["status"] == "acquired"
    assert result["acquisition"]["request_count"] == (0 if prefetch else 6)
    assert result["acquisition"]["additional_source_acquisitions"] == (0 if prefetch else 1)
    assert result["acquisition"].get("cache_hit", False) is prefetch
    assert len(session.calls) == 5
    assert result["citations"][0]["url"] == Browser.final_url + "?mode=view"


def test_banner_resolves_direct_lmsapps_html_syllabus(monkeypatch):
    from fastapi.testclient import TestClient

    from backend import source_cache
    from backend.api import app
    from backend.syllabi import runtime

    for name, value in {
        "SYLLABUS_BANNER_LOOKUP_ENABLED": "true", "SYLLABUS_ACQUISITION_ENABLED": "true",
        "ACQUISITION_BROWSER_MODE": "headed", "SYLLABUS_AUTO_DISCOVERY_ENABLED": "false",
        "CONVERSATIONAL_PARSER_MODE": "deterministic", "RAG_GENERATION_MODE": "fallback",
        "SESSION_EVIDENCE_SIGNING_KEY": "offline-banner-fixture-signing-key-only",
        "SOURCE_PREFETCH_ENABLED": "false",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(source_cache, "_cache", source_cache.OrderedDict())

    lms_url = "https://lmsapps.fau.edu/syllabus/syllabussearch/pdf/202701115386"
    lms_tab = f"""
    <a href="{escape(lms_url)}">Syllabus</a>
    <span id="term">202701</span>
    <span id="courseReferenceNumber">15386</span>
    <span id="subject">MAC-Mathematics</span>
    <span id="courseNumber">2313</span>
    <span id="sectionNumber">002</span>
    """

    class DirectHtmlSession(Session):
        def request(self, method, url, **options):
            if url == lms_url:
                self.calls.append((method, url))
                resp = Response(200, "<html></html>")
                resp.headers["Content-Type"] = "text/html;charset=UTF-8"
                return resp
            if url == banner_lookup.TERM_URL:
                self.calls.append((method, url))
                assert options["data"]["term"] == "202701"
                return Response(200)
            if url == banner_lookup.TAB_URL:
                self.calls.append((method, url))
                return Response(200, self.tab)
            return super().request(method, url, **options)

    session = DirectHtmlSession(lms_tab, None)
    monkeypatch.setattr(runtime, "resolve_banner_syllabus", lambda *args: banner_lookup.resolve_banner_syllabus(
        *args, session_factory=lambda: session,
    ))
    monkeypatch.setattr(runtime, "claim_test_budget", lambda kind: {"allowed": kind == "syllabus", "enforced": False})

    class Browser:
        last_html = """<!DOCTYPE html>
        <html lang="en"><head><title>MAC 2313 002 Calculus-Analytic Geometry 3</title></head>
        <body><main class="document-body">
          <section id="header"><span>MAC 2313-002 15386</span><span>Spring 2027 - 1 Full Term</span></section>
          <section id="course-description"><h2>Course Description</h2><div>Vector space, multiple integrals, theorems of Green, Stokes and Gauss.</div></section>
          <section id="course-evaluation-method"><h2>Course Evaluation Method</h2><div>Homework and exams.</div></section>
        </main></body></html>"""
        final_url = lms_url

        def __init__(self, **options):
            assert options["document_id"] == "lmsapps-202701115386"

    def probe(browser, url, *, limits):
        assert url == lms_url
        return {"status": "anonymous_full_document", "logical_navigations": 1}

    monkeypatch.setattr(runtime, "PlaywrightSession", Browser)
    monkeypatch.setattr(runtime, "probe_browser_session", probe)
    client = TestClient(app)
    selection = {"course": "MAC 2313", "term": "202701", "section": "002", "crn": "15386"}
    result = client.post("/conversation", json={
        "message": "What topics are covered in MAC2313?",
        "selected_sections": [selection],
    }).json()

    assert result["status"] == "grounded_answer", result
    assert result["acquisition"]["status"] == "acquired"
    assert result["citations"][0]["url"] == lms_url
    assert result["citations"][0]["title"] == "MAC 2313 002 Calculus-Analytic Geometry 3"
    assert "Vector space" in result["response_text"]


def test_banner_rejects_non_html_direct_response():
    lms_url = "https://lmsapps.fau.edu/syllabus/syllabussearch/pdf/202701115386"
    lms_tab = f"""
    <a href="{escape(lms_url)}">Syllabus</a>
    <span id="term">202701</span>
    <span id="courseReferenceNumber">15386</span>
    <span id="subject">MAC-Mathematics</span>
    <span id="courseNumber">2313</span>
    <span id="sectionNumber">002</span>
    """

    class BinaryPdfSession(Session):
        def request(self, method, url, **options):
            if url == lms_url:
                self.calls.append((method, url))
                resp = Response(200, "%PDF-1.7")
                resp.headers["Content-Type"] = "application/pdf"
                return resp
            if url == banner_lookup.TERM_URL:
                self.calls.append((method, url))
                return Response(200)
            if url == banner_lookup.TAB_URL:
                self.calls.append((method, url))
                return Response(200, self.tab)
            return super().request(method, url, **options)

    result = banner_lookup.resolve_banner_syllabus(
        "MAC2313", "202701", "002", "15386", session_factory=lambda: BinaryPdfSession(lms_tab, None),
    )
    assert result["status"] == "banner_redirect_rejected"
    assert result["mapping"] is None
