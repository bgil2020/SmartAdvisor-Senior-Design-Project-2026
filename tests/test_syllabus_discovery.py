from __future__ import annotations


import pytest
from backend.syllabi.discovery import (
    classify_discovery_response,
    discover_exact_syllabus,
    display_course_code,
    exact_syllabus_candidates,
    term_name_from_id,
)


LIBRARY_HTML = """
<main>
  <a href="/doc/wrongterm/Spring-2026-MAP-3305-003-Engineering-Math?mode=view">MAP 3305 003</a>
  <a href="/doc/wrongsection/Fall-2026-1-Full-Term-MAP-3305-004-Engineering-Math?mode=view">MAP 3305 004</a>
  <a href="https://evil.example/doc/notallowed/Fall-2026-MAP-3305-003">MAP 3305 003</a>
  <a href="/en-US/doc/firstdoc/Fall-2026-1-Full-Term-MAP-3305-003-Engineering-Math">View MAP 3305 003</a>
  <a href="/doc/seconddoc/Fall-2026-MAP-3305-003-Engineering-Math?mode=view">Another MAP 3305 003</a>
</main>
"""


def test_term_id_converts_to_user_facing_semester_and_year():
    assert term_name_from_id("202601") == "Spring 2026"
    assert term_name_from_id("202605") == "Summer 2026"
    assert term_name_from_id("202608") == "Fall 2026"
    assert term_name_from_id("Fall 2026") is None
    assert display_course_code("MAP3305") == "MAP 3305"
    assert display_course_code("COP 3035C") == "COP 3035C"


def test_discovery_budget_counts_source_data_not_static_assets_or_telemetry():
    assert classify_discovery_response("https://fau.simplesyllabus.com/en-US/syllabus-library", "document") == "relevant_source"
    assert classify_discovery_response("https://fau.simplesyllabus.com/api/library", "fetch") == "relevant_source"
    assert classify_discovery_response("https://fau.simplesyllabus.com/assets/app.js", "script") == "static_asset"
    assert classify_discovery_response("https://fau.simplesyllabus.com/fonts/app.woff", "font") == "static_asset"
    assert classify_discovery_response("https://sentry.example/envelope", "fetch") == "telemetry"
    assert classify_discovery_response("https://cdn.example/app.js", "script") == "external"


def test_exact_candidates_reject_wrong_term_section_and_host():
    candidates = exact_syllabus_candidates(
        LIBRARY_HTML,
        course_code="MAP 3305",
        term_id="202608",
        section="003",
    )

    assert [candidate["source_document_id"] for candidate in candidates] == ["firstdoc", "seconddoc"]
    assert candidates[0]["term_name"] == "Fall 2026"
    assert candidates[0]["view_url"].startswith("https://fau.simplesyllabus.com/en-US/doc/firstdoc/")
    assert candidates[0]["view_url"].endswith("?mode=view")


def test_course_code_and_section_are_distinct_identity_tokens():
    html = """
    <a href="/doc/a/Fall-2026-MAP-33050-003-Wrong-Course">wrong course</a>
    <a href="/doc/b/Fall-2026-MAP-3305-1003-Wrong-Section">wrong section</a>
    """
    assert exact_syllabus_candidates(html, course_code="MAP3305", term_id="202608", section="003") == []


class FakeSession:
    instances: list["FakeSession"] = []

    def __init__(self, *, visible, limits):
        self.visible = visible
        self.limits = limits
        self.closed = False
        self.query = None
        self.__class__.instances.append(self)

    def search(self, query, *, term_name, section, matches):
        self.query = query
        return {
            "status": "rendered",
            "html": LIBRARY_HTML,
            "logical_navigations": 1,
            "actual_observed_responses": 8,
            "rendered_html_bytes": len(LIBRARY_HTML),
        }

    def close(self):
        self.closed = True


def test_discovery_selects_first_exact_match_and_cleans_up(monkeypatch):
    FakeSession.instances.clear()
    monkeypatch.setenv("SYLLABUS_AUTO_DISCOVERY_ENABLED", "true")

    result = discover_exact_syllabus("MAP3305", "202608", "003", session_factory=FakeSession)

    assert result["status"] == "exact_source_selected"
    assert result["exact_match_count"] == 2
    assert result["selection_strategy"] == "first_exact_course_term_section_match"
    assert result["mapping"]["source_document_id"] == "firstdoc"
    assert FakeSession.instances[0].query == "MAP 3305"
    assert FakeSession.instances[0].closed is True


def test_discovery_disabled_makes_no_browser_session(monkeypatch):
    FakeSession.instances.clear()
    monkeypatch.setenv("SYLLABUS_AUTO_DISCOVERY_ENABLED", "false")

    result = discover_exact_syllabus("MAP3305", "202608", "003", session_factory=FakeSession)

    assert result == {"status": "disabled", "mapping": None, "logical_navigations": 0}
    assert FakeSession.instances == []


def test_discovery_error_is_sanitized_and_cleanup_still_runs(monkeypatch):
    class BrokenSession(FakeSession):
        def search(self, query, *, term_name, section, matches):
            raise RuntimeError("raw browser detail")

    BrokenSession.instances.clear()
    monkeypatch.setenv("SYLLABUS_AUTO_DISCOVERY_ENABLED", "true")

    result = discover_exact_syllabus("MAP3305", "202608", "003", session_factory=BrokenSession)

    assert result["status"] == "discovery_error"
    assert result["error_type"] == "RuntimeError"
    assert "raw browser detail" not in str(result)
    assert BrokenSession.instances[0].closed is True


def test_rendered_exact_match_survives_optional_access_denial_diagnostics(monkeypatch):
    class DeniedButRenderedSession(FakeSession):
        def search(self, query, *, term_name, section, matches):
            result = super().search(query, term_name=term_name, section=section, matches=matches)
            return {**result, "access_denials": 1, "relevant_source_responses": 3}

    DeniedButRenderedSession.instances.clear()
    monkeypatch.setenv("SYLLABUS_AUTO_DISCOVERY_ENABLED", "true")

    result = discover_exact_syllabus("MAP3305", "202608", "003", session_factory=DeniedButRenderedSession)

    assert result["status"] == "exact_source_selected"
    assert result["mapping"]["source_document_id"] == "firstdoc"
    assert result["access_denials"] == 1


def test_access_denial_without_exact_rendered_match_fails_closed(monkeypatch):
    class DeniedWithoutResultSession(FakeSession):
        def search(self, query, *, term_name, section, matches):
            return {
                "status": "rendered", "html": "<main>No results</main>",
                "logical_navigations": 1, "actual_observed_responses": 3,
                "relevant_source_responses": 2, "access_denials": 1, "page_access_denials": 1,
                "rendered_html_bytes": 23,
            }

    DeniedWithoutResultSession.instances.clear()
    monkeypatch.setenv("SYLLABUS_AUTO_DISCOVERY_ENABLED", "true")

    result = discover_exact_syllabus("MAP3305", "202608", "003", session_factory=DeniedWithoutResultSession)

    assert result["status"] == "source_access_denied"
    assert result["mapping"] is None


def test_optional_auth_denial_without_result_does_not_claim_library_access_denial(monkeypatch):
    class OptionalAuthDeniedSession(FakeSession):
        def search(self, query, *, term_name, section, matches):
            return {
                "status": "rendered", "html": "<main>No results</main>",
                "logical_navigations": 1, "actual_observed_responses": 3,
                "relevant_source_responses": 2, "access_denials": 1, "page_access_denials": 0,
                "rendered_html_bytes": 23,
            }

    OptionalAuthDeniedSession.instances.clear()
    monkeypatch.setenv("SYLLABUS_AUTO_DISCOVERY_ENABLED", "true")

    result = discover_exact_syllabus("MAP3305", "202608", "003", session_factory=OptionalAuthDeniedSession)

    assert result["status"] == "no_exact_source_match"


def test_unrelated_numbers_in_title_do_not_match_the_requested_section():
    html = '<a href="/doc/other/Fall-2026-MAP-3305-004-Topic-003">MAP 3305 003</a>'
    assert exact_syllabus_candidates(html, course_code="MAP3305", term_id="202608", section="003") == []


@pytest.mark.parametrize("search_mode", ["filters", "fill", "keyboard", "hidden", "library_shell", "term_hidden"])
@pytest.mark.parametrize("hover_timeout", [False, True])
@pytest.mark.parametrize("term_click_timeout", [False, True])
def test_driver_waits_for_exact_result_after_unrelated_links(search_mode, hover_timeout, term_click_timeout):
    from backend.syllabi.discovery import DiscoveryLimits, PlaywrightDiscoverySession

    class SyntheticPage:
        url = "https://fau.simplesyllabus.com/en-US/syllabus-library"
        first = property(lambda self: self)
        selected = []
        current = None
        pending_group = None
        typed_prefix = ""
        keyboard = property(lambda self: self)
        query = None
        submitted = False
        waits = 0
        term_open = False
        filters_open = False
        scrolled = False
        scrolled_to_cards = False
        hover_attempts = 0
        last = property(lambda self: self)

        def goto(self, url, **kwargs):
            assert url == self.url

        def get_by_placeholder(self, *args, **kwargs): return self
        def get_by_role(self, role, name=None, **kwargs):
            self.current = name
            return self
        def is_checked(self, **kwargs): return self.current in ("Future", "Current") or self.current in self.selected
        def click(self, **kwargs):
            assert self.current != "Historic"
            self.selected.append(self.current)
            if self.current == "term":
                if term_click_timeout:
                    from playwright.sync_api import TimeoutError as BrowserTimeout
                    raise BrowserTimeout("Term control did not receive the pointer click")
                self.term_open = True
            elif self.current == "subject":
                assert self.filters_open

        def wait_for(self, *, state, timeout):
            assert 0 < timeout <= 2000
            if state == "hidden":
                assert self.current == "expanded_term" and not self.term_open
                return
            if state == "visible":
                if self.current == "term" and search_mode in ("library_shell", "term_hidden"):
                    from playwright.sync_api import TimeoutError as BrowserTimeout
                    raise BrowserTimeout("No term control")
                if self.current in ("term", "expanded_term"):
                    assert self.term_open == (self.current == "expanded_term")
                    return
                assert not self.term_open
                assert self.current == ("subject" if self.filters_open else "filters")
                return
            assert state == "attached"
            assert self.pending_group == "Historic" and self.current == "checked_input"
            self.selected.append(self.pending_group)
            self.pending_group = None
        get_by_label = get_by_placeholder

        def get_by_text(self, pattern, **kwargs):
            if isinstance(pattern, str):
                self.current = "missing_heading"
                return self
            caption = "Fall 2026 - 1 Full Term • MAP 3305 003"
            self.current = "card" if pattern.fullmatch(caption) else "pager"

            class CardLocator:
                def count(locator):
                    return int(self.waits > 0)

                def evaluate(locator, expression, **kwargs):
                    assert "center" in expression
                    assert not pattern.fullmatch("Fall 2026 - 1 Full Term • MAP 3305 004")
                    assert not pattern.fullmatch("Spring 2027 - 1 Full Term • MAP 3305 003")
                    self.scrolled_to_cards = True

                def hover(locator, **kwargs):
                    assert self.scrolled_to_cards
                    self.hover_attempts += 1
                    if hover_timeout:
                        from playwright.sync_api import TimeoutError as BrowserTimeout

                        raise BrowserTimeout("Overlay appeared while hovering")

            return CardLocator() if self.current == "card" else self

        def count(self):
            if search_mode == "filters" and self.current in ("number", "3305"):
                return 1
            return int(self.current == "Syllabus Library" or (self.current == "search" and search_mode not in ("hidden", "library_shell")))

        def scroll_into_view_if_needed(self, **kwargs):
            assert self.current == "Syllabus Library"
            self.scrolled = True

        def filter_control(self, name):
            page = self

            class Control:
                first = property(lambda self: self)

                def or_(self, other):
                    return self if name == "term" else other

                def and_(self, other):
                    return other if other is not page else self

                def count(self):
                    return int(name == "filters" or page.filters_open)

                def wait_for(self, *, state, timeout):
                    page.current = name
                    page.wait_for(state=state, timeout=timeout)

                def is_visible(self):
                    return name == "expanded_term" and page.term_open

                def click(self, **kwargs):
                    page.current = name
                    page.click(**kwargs)

                def press(self, key, **kwargs):
                    if name == "filters":
                        assert key == "Enter" and not page.term_open
                        page.selected.append(name)
                        page.filters_open = True
                    else:
                        if name == "term":
                            page.current = name
                        page.press(key, **kwargs)

            return Control()

        def locator(self, selector):
            if selector == "app-library-doc-card":
                class CardScope:
                    def filter(scope, *, has):
                        scope.caption = has
                        return scope

                    def locator(scope, selector):
                        assert selector == ".library-doc"
                        return scope.caption

                return CardScope()
            if selector.startswith("app-term-selector-advanced"):
                return self.filter_control("term")
            if selector == '[aria-expanded="true"]:visible':
                return self.filter_control("expanded_term")
            elif selector.startswith("app-subject-selector"):
                return self.filter_control("subject")
            elif selector == "button.inline-filter-button:visible":
                return self.filter_control("filters")
            elif selector.startswith("app-course-number-selector"):
                self.current = "number"
            elif selector == 'input.syllabus-search-input:visible, input[aria-label="Search" i]:visible':
                self.current = "search"
            if selector == "label":
                self.selected.append(self.current)
            if selector.endswith(":checked"):
                self.current = "checked_input"
            return self
        def filter(self, *, has=None, has_text=None):
            if has_text is not None:
                self.current = has_text.pattern.strip(r"^$\s*")
            return self
        def is_visible(self):
            return self.current == "number" and search_mode == "filters"

        def is_enabled(self):
            return self.is_visible()

        or_ = get_by_placeholder

        def fill(self, query, **kwargs):
            from playwright.sync_api import TimeoutError as BrowserTimeout

            assert self.current == "search" and search_mode != "filters"
            if search_mode not in ("fill", "term_hidden"):
                raise BrowserTimeout("Search fill timed out")
            self.query = query

        def press_sequentially(self, query, **kwargs):
            assert self.current == "search" and search_mode == "keyboard"
            self.query = query

        def input_value(self, **kwargs):
            return self.query

        def press(self, key, **kwargs):
            if self.current == "term" and key == "Enter":
                assert term_click_timeout
                self.term_open = True
                return
            if key == "Space":
                assert self.current == "Historic"
                self.pending_group = self.current
            elif key == "Escape":
                self.term_open = False
            elif key in ("m", "a", "p"):
                self.typed_prefix += key
            else:
                self.submitted = key == "Enter"

        def content(self):
            if self.hover_attempts and self.waits >= (2 if hover_timeout else 1):
                return LIBRARY_HTML
            return '<a href="/doc/unrelated/Fall-2026-CAP-4773-001">Other</a>'

        def wait_for_timeout(self, timeout):
            self.waits += 1

    session = PlaywrightDiscoverySession.__new__(PlaywrightDiscoverySession)
    from time import monotonic
    session._deadline = monotonic() + 2
    session._limits = DiscoveryLimits()
    session._page = SyntheticPage()
    session._responses = session._relevant_responses = session._access_denials = session._page_access_denials = 0
    session._rate_limited = session._response_budget_exhausted = False
    session._library_data_failures = session._library_script_failures = session._library_page_errors = 0
    session._library_transport_failures = set()
    result = session.search("MAP 3305", term_name="Fall 2026", section="003", matches=lambda html: exact_syllabus_candidates(
        html, course_code="MAP3305", term_id="202608", section="003",
    ))
    if search_mode == "library_shell":
        assert result["status"] == "discovery_term_control_unavailable"
        assert result["html"] == ""
        assert not session._page.selected
        return
    if search_mode == "term_hidden":
        assert result["status"] == "rendered"
        assert session._page.query == "MAP 3305"
        assert session._page.submitted
        assert "Historic" not in session._page.selected
        return
    assert result["status"] == "rendered"
    assert session._page.query == ("MAP 3305" if search_mode in ("fill", "keyboard") else None)
    assert session._page.submitted is (search_mode in ("fill", "keyboard"))
    if search_mode == "filters":
        assert "3305" in session._page.selected
    assert session._page.scrolled and session._page.scrolled_to_cards
    assert session._page.hover_attempts == 1
    assert session._page.waits == (2 if hover_timeout else 1)
    assert session._page.typed_prefix == "map"
    assert "Historic" in session._page.selected and "MAP" in session._page.selected
    assert session._page.selected.index("filters") < session._page.selected.index("subject")

def test_reference_order_preserves_course_and_actual_source_scope():
    from backend.syllabi.discovery import reference_candidate
    html = """
        <a href="/doc/future/Spring-2027-MAP-3305-003">Peele</a>
        <a href="/doc/wrong/Fall-2026-MAP-3305C-003">Peele</a>
        <a href="/doc/current/Fall-2026-MAP-3305-004">Other</a>
        <a href="/doc/old/Spring-2026-MAP-3305-003">Other</a>
        <a href="/doc/same/Fall-2025-MAP-3305-003">Russell Peele</a>
    """
    def choose(section, instructor):
        return reference_candidate(html, "MAP 3305", "202608", section, instructor)["source_document_id"]
    assert choose("003", "Peele, Russell") == "same"
    assert choose("003", "") == "old"
    assert choose("009", "") == "current"
    assert reference_candidate(html, "MAP3310", "202608", "003") is None


def test_timeout_with_visible_reference_never_substitutes_it(monkeypatch):
    class TimedOut(FakeSession):
        def search(self, query, *, term_name, section, matches):
            return {"status": "discovery_timeout", "html": LIBRARY_HTML}
    monkeypatch.setenv("SYLLABUS_AUTO_DISCOVERY_ENABLED", "true")
    result = discover_exact_syllabus("MAP3305", "202701", "003", session_factory=TimedOut)
    assert result["status"] == "discovery_timeout"
    assert result["mapping"] is None



def test_library_readiness_diagnostics_do_not_log_raw_browser_errors(monkeypatch):
    from types import SimpleNamespace
    from backend.syllabi import discovery

    events = []
    monkeypatch.setattr(discovery, "progress", lambda stage, outcome: events.append((stage, outcome)))
    session = discovery.PlaywrightDiscoverySession.__new__(discovery.PlaywrightDiscoverySession)
    session._library_data_failures = session._library_script_failures = session._library_page_errors = 0
    session._library_transport_failures = set()
    session._on_page_error(RuntimeError("raw browser details"))
    session._on_request_failed(SimpleNamespace(
        url="https://fau.simplesyllabus.com/library.js?private-query", resource_type="script",
    ))
    session._report_library_readiness_failure()

    assert events == [
        ("library_search", "library_javascript_error"),
        ("library_search", "library_resource_transport_error"),
    ]
