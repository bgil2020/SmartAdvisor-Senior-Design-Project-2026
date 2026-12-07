"""Bounded public library search for exact syllabi and labeled same-course references."""
from __future__ import annotations

import os
import math
import re
import time
from dataclasses import dataclass
from html import escape
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import unquote, urljoin, urlparse, urlunparse

from backend.course_descriptions.models import normalize_course_code
from backend.conversation_progress import progress
from backend.source_cache import AcquisitionCancelled, current_acquisition_cancelled
from .playwright_driver import resolve_browser_executable, acquisition_browser_mode

LIBRARY_URL = "https://fau.simplesyllabus.com/en-US/syllabus-library"
ALLOWED_HOST = "fau.simplesyllabus.com"
_TERM_SEASONS = {"01": "Spring", "05": "Summer", "08": "Fall"}
_TELEMETRY_TOKENS = ("sentry", "analytics", "telemetry", "google-analytics")


class _DocumentLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join(self._text)))
            self._href = None
            self._text = []


def term_name_from_id(term_id: str) -> str | None:
    match = re.fullmatch(r"(\d{4})(01|05|08)", str(term_id).strip())
    return f"{_TERM_SEASONS[match.group(2)]} {match.group(1)}" if match else None


def display_course_code(course_code: str) -> str:
    normalized = normalize_course_code(course_code)
    match = re.fullmatch(r"([A-Z]+)(\d+[A-Z]*)", normalized)
    return f"{match.group(1)} {match.group(2)}" if match else normalized


def classify_discovery_response(url: str, resource_type: str) -> str:
    """Count source data traffic, not fonts/images/static bundles, toward the cap."""
    lowered = url.casefold()
    if any(token in lowered for token in _TELEMETRY_TOKENS):
        return "telemetry"
    if urlparse(url).hostname != ALLOWED_HOST:
        return "external"
    if resource_type in {"document", "xhr", "fetch"}:
        return "relevant_source"
    return "static_asset"


def _canonical_document_url(href: str, *, base_url: str = LIBRARY_URL) -> tuple[str, str, str] | None:
    absolute = urljoin(base_url, href)
    parsed = urlparse(absolute)
    if parsed.scheme != "https" or parsed.hostname != ALLOWED_HOST:
        return None
    match = re.fullmatch(r"/(?:en-US/)?doc/([A-Za-z0-9_-]+)/([^/]+)", parsed.path)
    if not match:
        return None
    if parsed.netloc != ALLOWED_HOST:
        return None
    canonical = urlunparse(("https", ALLOWED_HOST, parsed.path, "", "mode=view", ""))
    return canonical, match.group(1), unquote(match.group(2))


def _course_documents(html: str, course_code: str, base_url: str = LIBRARY_URL):
    parser = _DocumentLinkParser()
    parser.feed(html)
    parser.close()
    course = normalize_course_code(course_code)
    seen = set()
    for href, card_text in parser.links:
        link = _canonical_document_url(href, base_url=base_url)
        if not link:
            continue
        url, doc, slug = link
        identity = re.fullmatch(
            r"(Spring|Summer|Fall)-(\d{4})-(?:\d+-(?:(?:Full|Half|First|Second|Short)-Term|"
            r"(?:First|Second|Third|Fourth)(?:-\d+-Week|-Half)-Term|Intersession)-)?"
            r"([A-Z]+)-?(\d+[A-Z]*)-([A-Z0-9]+)(?:-.*)?", slug, re.I,
        )
        if not identity or doc in seen:
            continue
        season, year, subject, number, section = identity.groups()
        if (subject + number).upper() != course:
            continue
        term = year + next(code for code, name in _TERM_SEASONS.items() if name.lower() == season.lower())
        seen.add(doc)
        yield {"course_code": course, "term_id": term, "term_name": term_name_from_id(term),
               "section": section.upper(), "source_document_id": doc, "view_url": url,
               "discovered_from": base_url}, card_text


def exact_syllabus_candidates(html, *, course_code, term_id, section, base_url=LIBRARY_URL):
    return [doc for doc, _ in _course_documents(html, course_code, base_url)
            if doc["term_id"] == str(term_id) and doc["section"] == str(section).strip().upper()]


def reference_candidate(html, course_code, term_id, section, instructor=""):
    def priority(item):
        doc, text = item
        names = re.findall(r"[a-z]+", instructor.lower())
        same_instructor = bool(names) and all(name in re.findall(r"[a-z]+", text.lower()) for name in names)
        return (doc["section"] == section, doc["term_id"] == term_id, same_instructor, doc["term_id"])
    eligible = [item for item in _course_documents(html, course_code) if item[0]["term_id"] <= term_id]
    return max(eligible, key=priority)[0] if eligible else None


@dataclass(frozen=True)
class DiscoveryLimits:
    timeout_seconds: float = 20.0
    total_response_budget: int = 60
    max_rendered_html_bytes: int = 2 * 1024 * 1024

    def __post_init__(self) -> None:
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0 or self.total_response_budget < 1 or self.max_rendered_html_bytes < 1024:
            raise ValueError("Discovery limits must be positive")


class LibraryTermControlUnavailable(TimeoutError):
    """The library loaded without a usable semester selector."""


class PlaywrightDiscoverySession:
    """Fresh browser context that uses only the public library's visible UI."""

    def __init__(self, *, visible: bool, limits: DiscoveryLimits):
        from playwright.sync_api import sync_playwright

        self._deadline = time.monotonic() + limits.timeout_seconds
        progress("library_search", "starting_playwright")
        self._pw = sync_playwright().start()
        try:
            resolved = resolve_browser_executable(self._pw.chromium.executable_path)
            progress("library_search", "launching_chromium")
            self._browser = self._pw.chromium.launch(
                executable_path=str(resolved.path), headless=not visible, timeout=self._remaining_ms(),
            )
            try:
                progress("library_search", "creating_browser_context")
                self._context = self._browser.new_context()
                self._page = self._context.new_page()
            except BaseException:
                self._browser.close()
                raise
        except BaseException:
            self._pw.stop()
            raise
        self._limits = limits
        self._responses = 0
        self._relevant_responses = 0
        self._access_denials = 0
        self._page_access_denials = 0
        self._library_data_failures = 0
        self._library_script_failures = 0
        self._library_page_errors = 0
        self._library_transport_failures = set()
        self._rate_limited = False
        self._response_budget_exhausted = False
        self._page.on("response", self._on_response)
        self._page.on("requestfailed", self._on_request_failed)
        self._page.on("pageerror", self._on_page_error)

    def _on_page_error(self, _error) -> None:
        self._library_page_errors += 1

    def _on_request_failed(self, request) -> None:
        if classify_discovery_response(request.url, request.resource_type) not in {"relevant_source", "static_asset"}:
            return
        if request.resource_type in {"script", "fetch", "xhr"}:
            self._library_transport_failures.add(request.resource_type)

    def _report_library_readiness_failure(self) -> None:
        if self._library_page_errors:
            progress("library_search", "library_javascript_error")
        if self._library_transport_failures:
            progress("library_search", "library_resource_transport_error")
        if self._library_data_failures:
            progress("library_search", "library_data_http_error")
        if self._library_script_failures:
            progress("library_search", "library_script_http_error")
        if not (self._library_page_errors or self._library_transport_failures
                or self._library_data_failures or self._library_script_failures):
            progress("library_search", "no_library_resource_error_observed")

    def _on_response(self, response) -> None:
        # Check these flags between browser actions. Calling sync Playwright
        # from this callback would reenter the driver during an in-flight action.
        self._responses += 1
        role = classify_discovery_response(response.url, response.request.resource_type)
        if role != "relevant_source":
            if role == "static_asset" and response.request.resource_type == "script" and response.status >= 400:
                self._library_script_failures += 1
            return
        if response.request.resource_type in {"xhr", "fetch"} and response.status >= 400:
            self._library_data_failures += 1
        self._relevant_responses += 1
        if response.status in {401, 403}:
            self._access_denials += 1
            if response.request.resource_type == "document":
                self._page_access_denials += 1
        if response.status == 429:
            self._rate_limited = True
        if self._relevant_responses >= self._limits.total_response_budget:
            self._response_budget_exhausted = True

    def _remaining_ms(self) -> int:
        if current_acquisition_cancelled():
            raise AcquisitionCancelled("Prefetch preempted by foreground query")
        remaining = int((self._deadline - time.monotonic()) * 1000)
        if remaining < 1:
            raise TimeoutError
        return remaining

    def _prepare_filters(self, query: str) -> bool:
        from playwright.sync_api import TimeoutError as BrowserTimeout

        page = self._page
        term_selector = 'app-term-selector-advanced mat-select[role="combobox"]'
        term_controls = page.locator(term_selector).or_(
            page.get_by_role("combobox", name=re.compile(r"^term(?: selector)?$", re.I)),
        )
        term_control = term_controls.and_(page.locator(':visible:not([aria-disabled="true"]):not([disabled])')).first
        expanded_term = term_controls.and_(page.locator('[aria-expanded="true"]:visible')).first
        progress("library_search", "waiting_for_enabled_term_control")
        try:
            term_control.wait_for(state="visible", timeout=min(12_000, self._remaining_ms()))
        except BrowserTimeout:
            self._check_library_access()
            if term_controls.count():
                if term_controls.and_(page.locator(":visible")).count():
                    progress("library_search", "term_control_disabled")
                else:
                    progress("library_search", "term_control_hidden")
            elif page.get_by_text("Syllabus Library", exact=True).count():
                progress("library_search", "library_visible_without_term_control")
            else:
                progress("library_search", "library_shell_without_term_control")
            self._report_library_readiness_failure()
            raise LibraryTermControlUnavailable from None
        progress("library_search", "opening_term_dropdown")
        try:
            term_control.click(timeout=min(2_000, self._remaining_ms()))
            expanded_term.wait_for(state="visible", timeout=min(1_000, self._remaining_ms()))
        except BrowserTimeout:
            self._check_library_access()
            if not expanded_term.is_visible():
                progress("library_search", "opening_term_dropdown_by_keyboard")
                term_control.press("Enter", timeout=min(2_000, self._remaining_ms()))
                expanded_term.wait_for(state="visible", timeout=min(2_000, self._remaining_ms()))
        self._check_library_access()
        for group in ("Current", "Future", "Historic"):
            progress("library_search", f"term_group_{group.lower()}")
            fieldset = page.locator("fieldset:visible").filter(
                has=page.locator("legend").filter(has_text=re.compile(rf"^\s*{group}\s*$")),
            )
            header = fieldset.locator("mat-checkbox").first
            progress("library_search", f"reading_term_group_{group.lower()}")
            box = header.locator('input[type="checkbox"]')
            if not box.is_checked(timeout=self._remaining_ms()):
                progress("library_search", f"selecting_term_group_{group.lower()}")
                box.press("Space", timeout=self._remaining_ms())
                progress("library_search", f"waiting_for_term_group_{group.lower()}")
                header.locator('input[type="checkbox"]:checked').wait_for(
                    state="attached", timeout=self._remaining_ms(),
                )
                self._check_library_access()
        page.keyboard.press("Escape")
        progress("library_search", "waiting_for_term_dropdown_to_close")
        expanded_term.wait_for(
            state="hidden", timeout=self._remaining_ms(),
        )

        progress("library_search", "subject_filter")
        subject_control = page.locator('app-subject-selector mat-select[role="combobox"]:visible')
        filters_button = page.locator("button.inline-filter-button:visible")
        progress("library_search", "waiting_for_filter_controls")
        try:
            subject_control.or_(filters_button).first.wait_for(
                state="visible", timeout=self._remaining_ms(),
            )
        except BrowserTimeout:
            if page.locator("button.inline-filter-button").count():
                progress("library_search", "filters_button_hidden")
            else:
                progress("library_search", "filters_button_missing")
            raise

        if not subject_control.count():
            progress("library_search", "opening_filters_panel")
            if filters_button.count() > 1:
                progress("library_search", "multiple_visible_filters_buttons")
            filters_button.press("Enter", timeout=self._remaining_ms())
            progress("library_search", "waiting_for_subject_control")
            subject_control.wait_for(state="visible", timeout=self._remaining_ms())
            self._check_library_access()
        progress("library_search", "opening_subject_dropdown")
        subject_control.click(timeout=self._remaining_ms())
        subject, number = query.split()
        option = page.get_by_role("option", name=subject, exact=True)
        if not option.count():
            progress("library_search", "typing_subject_prefix")
            for character in subject.lower():
                subject_control.press(character, timeout=self._remaining_ms())
        progress("library_search", "selecting_subject_option")
        option.click(timeout=self._remaining_ms())
        number_control = page.locator('app-course-number-selector mat-select[role="combobox"]')
        if number_control.count() and number_control.is_visible() and number_control.is_enabled():
            progress("library_search", "course_number_filter")
            number_control.click(timeout=self._remaining_ms())
            option = page.get_by_role("option", name=number, exact=True)
            if option.count():
                option.click(timeout=self._remaining_ms())
                return True
            page.keyboard.press("Escape")
        return False

    def search(self, query: str, *, term_name: str, section: str, matches) -> dict[str, Any]:
        from playwright.sync_api import TimeoutError as BrowserTimeout

        started = time.monotonic()
        html = ""
        status = "discovery_timeout"
        exact_only = False
        try:
            progress("library_search", "navigating_library")
            self._page.goto(LIBRARY_URL, wait_until="domcontentloaded", timeout=self._remaining_ms())
            self._check_library_access()
            progress("library_search", "library_dom_ready")
            try:
                course_filtered = self._prepare_filters(query)
            except LibraryTermControlUnavailable:
                exact_only = True
                course_filtered = False
                progress("library_search", "searching_without_term_filter")
            self._check_library_access()
            query_entered = False
            if not course_filtered:
                search = self._page.locator(
                    'input.syllabus-search-input:visible, input[aria-label="Search" i]:visible',
                )
                progress("library_search", "filling_search_input")
                try:
                    search.fill(query, timeout=min(3_000, self._remaining_ms()))
                except BrowserTimeout as exc:
                    detail = str(exc)
                    if "element is not enabled" in detail:
                        outcome = "search_input_disabled"
                    elif "element is not editable" in detail:
                        outcome = "search_input_read_only"
                    elif not search.count():
                        outcome = "search_input_not_visible"
                    else:
                        outcome = "search_input_fill_timed_out"
                    progress("library_search", outcome)
                    if outcome == "search_input_fill_timed_out" and search.count() == 1:
                        self._check_library_access()
                        progress("library_search", "typing_search_query")
                        try:
                            search.press("ControlOrMeta+A", timeout=min(1_000, self._remaining_ms()))
                            search.press_sequentially(query, timeout=min(2_000, self._remaining_ms()))
                            query_entered = search.input_value(timeout=min(1_000, self._remaining_ms())) == query
                        except BrowserTimeout:
                            progress("library_search", "search_typing_timed_out")
                else:
                    query_entered = True
                if query_entered:
                    self._check_library_access()
                    progress("library_search", "submitting_search")
                    search.press("Enter", timeout=self._remaining_ms())
                elif exact_only:
                    self._report_library_readiness_failure()
                    raise LibraryTermControlUnavailable
            results_heading = self._page.get_by_role("heading", name="Syllabus Library", exact=True)
            if results_heading.count() == 1:
                progress("library_search", "scrolling_to_library_results")
                try:
                    results_heading.scroll_into_view_if_needed(timeout=min(1_000, self._remaining_ms()))
                except BrowserTimeout:
                    pass
            progress("library_search", "waiting_for_exact_result" if query_entered else "checking_filtered_results")
            stable_since = time.monotonic()
            previous = None
            scanned = {}
            expected_start = 1
            total_expected = None
            exact_caption = self._page.get_by_text(re.compile(
                rf"^{re.escape(term_name)}\b[^•]*•\s*{re.escape(query)}\s+{re.escape(section)}\s*$",
                re.I,
            ))
            exact_card = self._page.locator("app-library-doc-card").filter(has=exact_caption)
            card_surface = exact_card.locator(".library-doc")
            hover_attempted = False
            reported_links = False
            while True:
                self._remaining_ms()
                self._check_library_access()
                if not hover_attempted and card_surface.count() == 1:
                    hover_attempted = True
                    progress("library_search", "hovering_exact_result_card")
                    try:
                        card_surface.evaluate(
                            "(card) => card.scrollIntoView({block: 'center'})",
                            timeout=min(1_000, self._remaining_ms()),
                        )
                        card_surface.hover(timeout=min(1_000, self._remaining_ms()))
                    except BrowserTimeout:
                        progress("library_search", "exact_result_hover_timed_out")
                html = self._page.content()
                if len(html.encode("utf-8")) > self._limits.max_rendered_html_bytes:
                    status = "discovery_response_too_large"
                    break
                if matches(html):
                    progress("library_search", "exact_result_link_found")
                    status = "rendered"
                    break
                if not reported_links and any(_course_documents(html, query)):
                    progress("library_search", "course_result_links_found")
                    reported_links = True
                if not (course_filtered or query_entered):
                    self._page.wait_for_timeout(min(200, self._remaining_ms()))
                    continue
                # A fallback needs a complete, settled list for this course.
                pager = self._page.get_by_text(re.compile(r"^\d+\s*[-\u2013]\s*\d+\s+of\s+\d+$"))
                if pager.count() == 1:
                    start, end, total = map(int, re.findall(r"\d+", pager.inner_text(timeout=self._remaining_ms())))
                    docs = {doc["view_url"]: text for doc, text in _course_documents(html, query)}
                    snapshot = (start, end, total, tuple(docs))
                    if snapshot != previous:
                        previous, stable_since = snapshot, time.monotonic()
                    elif (start == expected_start and end - start + 1 == len(docs)
                          and total_expected in (None, total) and time.monotonic() - stable_since >= 1):
                        scanned.update(docs)
                        if len(scanned) != end:
                            status = "discovery_results_unconfirmed"
                            break
                        if sum(len(url.encode()) + len(text.encode()) for url, text in scanned.items()) > self._limits.max_rendered_html_bytes:
                            status = "discovery_response_too_large"
                            break
                        if end == total:
                            if exact_only:
                                status = "discovery_term_control_unavailable"
                                break
                            html = "".join(f'<a href="{escape(url, quote=True)}">{escape(text)}</a>'
                                           for url, text in scanned.items())
                            status = "rendered"
                            break
                        progress("library_search", "next_results_page")
                        self._page.get_by_role("button", name=re.compile("next page", re.I)).click(timeout=self._remaining_ms())
                        expected_start, total_expected = end + 1, total
                        hover_attempted = reported_links = False
                status = "discovery_results_unconfirmed"
                self._page.wait_for_timeout(min(200, self._remaining_ms()))
        except LibraryTermControlUnavailable:
            status = "discovery_term_control_unavailable"
        except (BrowserTimeout, TimeoutError):
            pass
        except PermissionError:
            status = "source_access_denied"
        if self._rate_limited:
            status = "source_rate_limited"
        elif self._response_budget_exhausted:
            status = "discovery_response_budget_exhausted"
        elif self._page_access_denials:
            status = "source_access_denied"
        rendered_bytes = len(html.encode("utf-8"))
        return {
            "status": status,
            "html": html if status == "rendered" else "",
            "actual_observed_responses": self._responses,
            "relevant_source_responses": self._relevant_responses,
            "access_denials": self._access_denials,
            "page_access_denials": self._page_access_denials,
            "rendered_html_bytes": rendered_bytes,
            "logical_navigations": 1,
            "duration_ms": round((time.monotonic() - started) * 1000),
        }

    def _check_library_access(self):
        url = urlparse(self._page.url)
        if (
            url.scheme != "https" or url.netloc != ALLOWED_HOST or "login" in url.path.lower()
            or self._page_access_denials or self._rate_limited or self._response_budget_exhausted
        ):
            raise PermissionError

    def close(self) -> None:
        try:
            self._context.close()
        finally:
            try:
                self._browser.close()
            finally:
                self._pw.stop()


def discover_exact_syllabus(
    course_code: str,
    term_id: str,
    section: str,
    *,
    instructor: str = "",
    session_factory: Callable[..., Any] = PlaywrightDiscoverySession,
) -> dict[str, Any]:
    """Find and select the first rendered result with exact requested identity."""
    if os.getenv("SYLLABUS_AUTO_DISCOVERY_ENABLED", "false").casefold() != "true":
        return {"status": "disabled", "mapping": None, "logical_navigations": 0}
    term_name = term_name_from_id(str(term_id))
    if term_name is None:
        return {"status": "unsupported_term", "mapping": None, "logical_navigations": 0}
    limits = DiscoveryLimits(
        timeout_seconds=max(1.0, float(os.getenv("SYLLABUS_DISCOVERY_TIMEOUT_SECONDS", "20"))),
        total_response_budget=max(1, int(os.getenv("SYLLABUS_DISCOVERY_MAX_RESPONSES", "60"))),
        max_rendered_html_bytes=max(1024, int(os.getenv("SYLLABUS_DISCOVERY_MAX_RENDERED_HTML_BYTES", str(2 * 1024 * 1024)))),
    )
    def candidates(html):
        return exact_syllabus_candidates(html, course_code=course_code, term_id=str(term_id), section=str(section))

    session = None
    try:
        progress("library_search", "opening_library")
        session = session_factory(visible=acquisition_browser_mode() != "headless", limits=limits)
        result = session.search(
            display_course_code(course_code), term_name=term_name,
            section=str(section).strip().upper(), matches=candidates,
        )
    except AcquisitionCancelled:
        progress("library_search", "prefetch_preempted")
        return {"status": "prefetch_preempted", "mapping": None, "logical_navigations": 0}
    except Exception as exc:
        progress("library_search_error", type(exc).__name__)
        return {"status": "discovery_error", "mapping": None, "logical_navigations": 1, "error_type": type(exc).__name__}
    finally:
        if session is not None:
            session.close()
    diagnostics = {key: value for key, value in result.items() if key != "html"}
    if result.get("status") != "rendered":
        return {**diagnostics, "mapping": None}
    matches = candidates(str(result.get("html", "")))
    if not matches:
        if int(result.get("page_access_denials") or 0) > 0:
            return {**diagnostics, "status": "source_access_denied", "mapping": None, "exact_match_count": 0}
        if not instructor and any(_course_documents(result.get("html", ""), course_code)):
            from backend.scheduling_service import get_course_catalog, resolve_section
            row, _, _ = resolve_section(get_course_catalog(), {"course": course_code, "section": section}, term=term_id)
            if row is not None:
                instructor = str(row.get("INSTRUCTOR") or "")
        reference = reference_candidate(result.get("html", ""), course_code, str(term_id), str(section), instructor)
        if reference:
            return {**diagnostics, "status": "reference_source_selected", "mapping": reference,
                    "exact_match_count": 0, "selection_strategy": "same_course_reference"}
        return {**diagnostics, "status": "no_exact_source_match", "mapping": None, "exact_match_count": 0}
    return {
        **diagnostics,
        "status": "exact_source_selected",
        "mapping": matches[0],
        "exact_match_count": len(matches),
        "selection_strategy": "first_exact_course_term_section_match",
    }
