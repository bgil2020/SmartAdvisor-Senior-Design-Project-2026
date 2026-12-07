"""Concrete bounded Playwright session using an operator-installed browser."""
from __future__ import annotations

import os
import platform
import time
import threading
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlparse

from backend.conversation_progress import progress
from backend.source_cache import current_acquisition_cancelled


WINDOWS_CHROME = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")


class BrowserExecutableConfigurationError(RuntimeError):
    """Safe, operator-actionable browser configuration failure."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ResolvedBrowserExecutable:
    path: Path
    source: str


def resolve_browser_executable(
    playwright_executable: str | Path,
    *,
    explicit_path: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    platform_name: str | None = None,
) -> ResolvedBrowserExecutable:
    """Resolve and validate the acquisition browser without silent fallback.

    Precedence is an explicit factory argument, ``ACQUISITION_CHROME_PATH``,
    the intentional local Windows Chrome default, then Playwright's supported
    bundled Chromium discovery on other platforms.
    """
    environment = os.environ if environ is None else environ
    configured = str(explicit_path).strip() if explicit_path is not None else environment.get("ACQUISITION_CHROME_PATH", "").strip()
    system = platform.system() if platform_name is None else platform_name
    if configured:
        candidate, source, code = Path(configured), "explicit", "explicit_browser_executable_invalid"
    elif system == "Windows":
        candidate, source, code = WINDOWS_CHROME, "windows_default", "windows_browser_executable_invalid"
    else:
        candidate, source, code = Path(playwright_executable), "playwright", "playwright_browser_executable_invalid"
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        raise BrowserExecutableConfigurationError(code, f"Acquisition browser executable is invalid ({source}).")
    return ResolvedBrowserExecutable(path=candidate, source=source)


def classify_response_role(url: str, status: int, resource_type: str, document_id: str) -> str:
    lower = url.casefold()
    if any(token in lower for token in ("sentry", "analytics", "telemetry", "google-analytics")):
        return "telemetry"
    same_host = urlparse(url).hostname in {"fau.simplesyllabus.com", "lmsapps.fau.edu"}
    if same_host and resource_type == "document" and (not document_id or document_id.startswith("lmsapps-")):
        return "essential_document"
    if same_host and resource_type in {"xhr", "fetch"} and (status in {401, 403} or document_id in url):
        return "essential_document"
    return "other"


_worker_browser = threading.local()


def _stop_browser(playwright, browser) -> None:
    try:
        browser.close()
    finally:
        playwright.stop()


def acquisition_browser_mode() -> str:
    return os.getenv("ACQUISITION_BROWSER_MODE", "").strip().casefold()


def _open_browser(sync_playwright, chrome, visible, reuse):
    config = (chrome, os.getenv("ACQUISITION_CHROME_PATH"), visible)
    previous = getattr(_worker_browser, "instance", None) if reuse else None
    if previous:
        old_config, old_pw, old_browser, source = previous
        if old_config == config and old_browser.is_connected():
            progress("syllabus_browser", "reusing_chromium")
            return old_pw, old_browser, source
        _worker_browser.instance = None
        _stop_browser(old_pw, old_browser)
    progress("syllabus_browser", "starting_playwright")
    playwright = sync_playwright().start()
    try:
        resolved = resolve_browser_executable(playwright.chromium.executable_path, explicit_path=chrome)
        progress("syllabus_browser", "launching_chromium")
        browser = playwright.chromium.launch(executable_path=str(resolved.path), headless=not visible)
    except BaseException:
        playwright.stop()
        raise
    if reuse:
        _worker_browser.instance = (config, playwright, browser, resolved.source)
    return playwright, browser, resolved.source


class PlaywrightSession:
    """One fresh nonpersistent browser context with a single shared deadline."""

    def __init__(self, *, chrome: Path | None = None, document_id: str, readiness_text: str, visible: bool, deadline_seconds: float, reuse_browser: bool = False):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError("Install the optional Python playwright package before browser collection") from exc
        if deadline_seconds <= 0:
            raise ValueError("Browser deadline must be positive")
        self._reuse_browser = reuse_browser
        self._pw, self._browser, self.browser_executable_source = _open_browser(
            sync_playwright, chrome, visible, reuse_browser,
        )
        self._context = None
        try:
            progress("syllabus_browser", "creating_context")
            self._context = self._browser.new_context()
            self._page = self._context.new_page()
        except BaseException:
            try:
                if self._context is not None:
                    self._context.close()
            finally:
                if reuse_browser:
                    _worker_browser.instance = None
                _stop_browser(self._pw, self._browser)
            raise
        self._document_id = document_id
        self._readiness_text = readiness_text
        self._deadline_seconds = deadline_seconds
        self._deadline_at: float | None = None
        self._queue: list[dict] = []
        self._cancelled = False
        self._closed = False
        self.last_html = ""
        self.final_url = ""
        self.readiness_visible = False
        self.observed: Counter[tuple[str, int]] = Counter()
        self._page.on("response", self._on_response)

    def _on_response(self, response) -> None:
        role = classify_response_role(response.url, response.status, response.request.resource_type, self._document_id)
        self.observed[(role, response.status)] += 1
        self._queue.append({"kind": "response", "status": response.status, "role": role})

    def _restrict_syllabus_handoff(self, route) -> None:
        request = route.request
        if request.resource_type == "document":
            target = urlparse(request.url)
            if target.scheme != "https" or target.netloc not in {"fau.simplesyllabus.com", "lmsapps.fau.edu"}:
                route.abort()
                return
        route.continue_()

    def navigate(self, url: str) -> None:
        self.final_url = url
        self._deadline_at = time.monotonic() + self._deadline_seconds
        if not self._document_id:
            self._page.route("**/*", self._restrict_syllabus_handoff)
        progress("syllabus_browser", "navigating")
        self._page.goto(url, wait_until="commit", timeout=max(1_000, int(self._deadline_seconds * 1_000)))
        progress("syllabus_browser", "waiting_for_document")

    def events(self):
        seen = 0
        deadline = self._deadline_at or time.monotonic() + self._deadline_seconds
        while not self._cancelled and time.monotonic() < deadline:
            if current_acquisition_cancelled():
                self.cancel()
                return
            self._page.wait_for_timeout(100)
            if current_acquisition_cancelled():
                self.cancel()
                return
            while seen < len(self._queue):
                event = self._queue[seen]
                seen += 1
                yield event
                if self._cancelled:
                    return
            try:
                self.readiness_visible = self._page.get_by_text(self._readiness_text, exact=True).first.is_visible(timeout=100)
                if not self.readiness_visible and self._document_id.startswith("lmsapps-"):
                    self.readiness_visible = self._page.locator("main.document-body h2").first.is_visible(timeout=100)
            except Exception:
                self.readiness_visible = False
            if self.readiness_visible:
                progress("syllabus_browser", "document_ready")
                self.last_html = self._page.content()
                self.final_url = self._page.url
                yield {"kind": "snapshot", "html": self.last_html, "final_url": self.final_url}
                return
        if not self._cancelled:
            progress("syllabus_browser", "readiness_deadline_reached")
            self.last_html = self._page.content()
            self.final_url = self._page.url
            yield {"kind": "snapshot", "html": self.last_html, "final_url": self.final_url}

    def cancel(self) -> None:
        self._cancelled = True

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._context.close()
        except BaseException:
            if self._reuse_browser:
                _worker_browser.instance = None
                _stop_browser(self._pw, self._browser)
            raise
        finally:
            if not self._reuse_browser:
                _stop_browser(self._pw, self._browser)
