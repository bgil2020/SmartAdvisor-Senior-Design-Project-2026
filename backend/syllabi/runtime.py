"""Explicit Chromium acquisition runtime for exact approved mappings."""
from __future__ import annotations

import json
import os
import re
from urllib.parse import urlsplit
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
from typing import Any

from backend.course_descriptions.models import utc_now
from backend.acquisition_budget import claim_test_budget
from backend.conversation_progress import progress
from backend.session_evidence import attach_provenance
from backend.source_cache import current_acquisition_cancelled, parallel_syllabus_fetch_enabled
from .parser import SyllabusParseError, parse_rendered_syllabus
from .browser_probe import BrowserProbeLimits, probe_browser_session
from .playwright_driver import BrowserExecutableConfigurationError, PlaywrightSession, acquisition_browser_mode
from .discovery import discover_exact_syllabus
from .banner_lookup import resolve_banner_syllabus
from .storage import validate_record

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MANIFEST = ROOT / "data" / "syllabi" / "sample-manifest.json"
_browser_slot = threading.BoundedSemaphore(1)
_browser_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="syllabus-browser")
_parallel_browser_slots = threading.BoundedSemaphore(2)
_parallel_browser_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="syllabus-parallel")
_inflight_lock = threading.Lock()
_inflight: dict[tuple[str, str, str, str | None], Future] = {}


def _mapping(course_code: str, term_id: str, section: str, manifest_path: Path = DEFAULT_MANIFEST) -> dict[str, Any] | None:
    documents = json.loads(manifest_path.read_text(encoding="utf-8")).get("documents", [])
    wanted = (course_code.replace(" ", "").upper(), str(term_id), str(section))
    matches = [item for item in documents if (str(item.get("course_code", "")).replace(" ", "").upper(), str(item.get("term_id")), str(item.get("section"))) == wanted]
    return matches[0] if len(matches) == 1 else None


def acquire_exact_syllabus(course_code: str, term_id: str, section: str, *, crn: str | None = None) -> dict[str, Any]:
    """Acquire an exact syllabus using a tracked or exactly discovered identity."""
    if os.getenv("SYLLABUS_ACQUISITION_ENABLED", "false").casefold() != "true":
        return {"status": "disabled", "record": None, "duration_ms": 0, "cleanup": "not_started"}
    if acquisition_browser_mode() not in {"headed", "headless"}:
        return {"status": "headed_mode_not_selected", "record": None, "duration_ms": 0, "cleanup": "not_started"}
    key = (course_code.replace(" ", "").upper(), str(term_id), str(section))
    banner_crn = crn if os.getenv("SYLLABUS_BANNER_LOOKUP_ENABLED", "false").casefold() == "true" else None
    inflight_key = (*key, banner_crn)
    with _inflight_lock:
        future = _inflight.get(inflight_key)
        owner = future is None
        if owner:
            future = Future()
            _inflight[inflight_key] = future
    if not owner:
        progress("source_queue", "joined")
        timeout = float(os.getenv("ACQUISITION_TIMEOUT_SECONDS", "20")) + float(
            os.getenv("SYLLABUS_DISCOVERY_TIMEOUT_SECONDS", "20")
        ) + 10
        try:
            return {**future.result(timeout=timeout), "request_count": 0, "application_acquisition_attempts": 0, "coalesced": True}
        except TimeoutError:
            return {"status": "source_queue_timeout", "record": None, "request_count": 0}
    try:
        if current_acquisition_cancelled():
            result = {"status": "prefetch_preempted", "record": None, "duration_ms": 0, "cleanup": "not_started"}
            future.set_result(result)
            return result
        budget = claim_test_budget("syllabus")
        if not budget["allowed"]:
            result = {
                "status": "acquisition_budget_exhausted", "record": None,
                "request_count": 0, "duration_ms": 0, "cleanup": "not_started",
                "test_budget": budget,
            }
        else:
            mapping = _mapping(course_code, term_id, section)
            discovery: dict[str, Any] = {
                "status": "not_needed",
                "logical_navigations": 0,
                "exact_match_count": 1,
                "selection_strategy": "tracked_exact_mapping",
            }
            if mapping is None and banner_crn:
                discovery = resolve_banner_syllabus(*key, banner_crn)
                mapping = discovery.get("mapping")
            elif mapping is None:
                progress("source_queue")
                browser_slot = _parallel_browser_slots if parallel_syllabus_fetch_enabled() else _browser_slot
                if browser_slot.acquire(timeout=5):
                    try:
                        discovery = discover_exact_syllabus(course_code, term_id, section)
                    finally:
                        browser_slot.release()
                else:
                    discovery = {"status": "source_queue_timeout", "logical_navigations": 0}
                mapping = discovery.get("mapping")
            if current_acquisition_cancelled():
                status = "prefetch_preempted"
                result = {
                    "status": status, "record": None,
                    "duration_ms": int(discovery.get("duration_ms") or 0),
                    "cleanup": "completed" if discovery.get("logical_navigations") else "not_started",
                    "request_count": int(discovery.get("request_count", discovery.get("logical_navigations")) or 0),
                }
            elif mapping is None:
                status = str(discovery.get("status") or "no_exact_approved_mapping")
                if status == "disabled":
                    status = "no_exact_approved_mapping"
                result = {
                    "status": status,
                    "record": None,
                    "duration_ms": int(discovery.get("duration_ms") or 0),
                    "cleanup": "completed" if discovery.get("logical_navigations") else "not_started",
                    "request_count": int(discovery.get("request_count", discovery.get("logical_navigations")) or 0),
                    "source_discovery": {key: value for key, value in discovery.items() if key != "mapping"},
                }
            else:
                result = _run_mapping(mapping)
                discovery_requests = int(discovery.get("request_count", discovery.get("logical_navigations")) or 0)
                result["request_count"] = int(result.get("request_count") or 0) + discovery_requests
                result["source_discovery"] = {key: value for key, value in discovery.items() if key != "mapping"}
            result["application_acquisition_attempts"] = int(int(result.get("request_count") or 0) > 0)
            if budget["enforced"]:
                result["test_budget"] = budget
        future.set_result(result)
        return result
    except BaseException as exc:
        safe = {"status": "runtime_error", "record": None, "error_type": type(exc).__name__, "duration_ms": 0, "cleanup": "attempted"}
        if isinstance(exc, BrowserExecutableConfigurationError):
            safe["diagnostic"] = exc.code
        future.set_result(safe)
        return safe
    finally:
        with _inflight_lock:
            _inflight.pop(inflight_key, None)


def _run_mapping(mapping: dict[str, Any]) -> dict[str, Any]:
    parallel = parallel_syllabus_fetch_enabled()
    browser_slot = _parallel_browser_slots if parallel else _browser_slot
    browser_worker = _parallel_browser_workers if parallel else _browser_worker
    timeout_seconds = max(1.0, float(os.getenv("ACQUISITION_TIMEOUT_SECONDS", "20")))
    maximum_html_bytes = max(1024, int(os.getenv("ACQUISITION_MAX_RENDERED_HTML_BYTES", str(2 * 1024 * 1024))))
    readiness_text = os.getenv("ACQUISITION_READINESS_TEXT", mapping.get("readiness_text", "Course Evaluation Method"))
    started = time.monotonic()
    progress("source_queue")
    if not browser_slot.acquire(timeout=5):
        return {
            "status": "source_queue_timeout", "record": None, "request_count": 0,
            "duration_ms": round((time.monotonic() - started) * 1000), "cleanup": "not_started",
        }
    try:
        if os.getenv("ACQUISITION_REUSE_BROWSER", "").strip().casefold() == "true":
            return browser_worker.submit(
                copy_context().run, _read_mapping, mapping, timeout_seconds, maximum_html_bytes, readiness_text, started,
                reuse_browser=True,
            ).result()
        return _read_mapping(mapping, timeout_seconds, maximum_html_bytes, readiness_text, started)
    finally:
        browser_slot.release()


def _read_mapping(mapping, timeout_seconds, maximum_html_bytes, readiness_text, started, *, reuse_browser=False):
    progress("syllabus_fetch")
    session = PlaywrightSession(
        document_id=str(mapping["source_document_id"]),
        readiness_text=readiness_text,
        visible=acquisition_browser_mode() != "headless",
        deadline_seconds=timeout_seconds,
        **({"reuse_browser": True} if reuse_browser else {}),
    )
    probe = probe_browser_session(
        session,
        mapping["view_url"],
        limits=BrowserProbeLimits(max_rendered_html_bytes=maximum_html_bytes),
    )
    probe_status = str(probe.get("status", "incomplete_extraction"))
    observations = {
        **{key: value for key, value in probe.items() if key != "status"},
        "probe_status": probe_status,
        "cleanup": "completed",
    }
    if current_acquisition_cancelled():
        return {**observations, "status": "prefetch_preempted", "record": None, "request_count": probe["logical_navigations"], "duration_ms": round((time.monotonic() - started) * 1000)}
    if probe_status != "anonymous_full_document":
        return {**observations, "status": probe_status, "record": None, "request_count": probe["logical_navigations"], "duration_ms": round((time.monotonic() - started) * 1000)}
    progress("source_validation")
    final_url = session.final_url
    if not mapping["source_document_id"]:
        target = urlsplit(final_url)
        document = re.fullmatch(r"/(?:en-US/)?doc/([A-Za-z0-9_-]+)(?:/[^/]+)?", target.path)
        if target.scheme != "https" or target.netloc != "fau.simplesyllabus.com" or not document:
            return {**observations, "status": "banner_redirect_rejected", "record": None,
                    "request_count": probe["logical_navigations"],
                    "duration_ms": round((time.monotonic() - started) * 1000)}
        mapping = {**mapping, "source_document_id": document.group(1)}
        final_url = f"https://fau.simplesyllabus.com{target.path}?mode=view"
    candidate_status, record = _parse_and_validate_candidate(session.last_html, mapping, final_url)
    if candidate_status != "acquired":
        return {**observations, "status": candidate_status, "record": None, "request_count": probe["logical_navigations"], "duration_ms": round((time.monotonic() - started) * 1000)}
    return {**observations, "status": "acquired", "record": attach_provenance(record), "request_count": probe["logical_navigations"], "duration_ms": round((time.monotonic() - started) * 1000)}


def _parse_and_validate_candidate(html: str, mapping: dict[str, Any], source_url: str) -> tuple[str, dict[str, Any] | None]:
    """Shared parser/validator boundary for live and local synthetic acquisition."""
    try:
        record = parse_rendered_syllabus(
            html, course_code=mapping["course_code"], term_id=mapping["term_id"], term_name=mapping["term_name"],
            section=mapping["section"], source_document_id=mapping["source_document_id"], source_url=source_url,
            fetched_at=utc_now(), raw_evidence_ref="session-memory:rendered-html", instructor=mapping.get("instructor"), render_complete=True,
        )
    except SyllabusParseError as exc:
        return exc.code, None
    if validate_record(record):
        return "candidate_rejected", None
    return "acquired", record


def synthetic_smoke(url: str) -> dict[str, Any]:
    """Run a complete offline acquisition through the production runtime path."""
    if os.getenv("RENDER_STARTUP_BROWSER_SMOKE", "false").casefold() != "true":
        return {"status": "disabled"}
    allowed = {"http://127.0.0.1:8765/synthetic.html", "http://localhost:8765/synthetic.html"}
    if url not in allowed:
        return {"status": "rejected_url"}
    mapping = {
        "course_code": "COP4331",
        "term_id": "202608",
        "term_name": "Fall 2026 1 Full Term",
        "section": "002",
        "instructor": "Synthetic Test Instructor",
        "source_document_id": "offline-runtime-smoke",
        "view_url": url,
    }
    timeout_seconds = max(1.0, float(os.getenv("ACQUISITION_TIMEOUT_SECONDS", "20")))
    maximum_html_bytes = max(1024, int(os.getenv("ACQUISITION_MAX_RENDERED_HTML_BYTES", str(2 * 1024 * 1024))))
    with _browser_slot:
        session = PlaywrightSession(
            document_id=str(mapping["source_document_id"]),
            readiness_text="Course Evaluation Method",
            visible=True,
            deadline_seconds=timeout_seconds,
        )
        probe = probe_browser_session(
            session,
            url,
            limits=BrowserProbeLimits(max_rendered_html_bytes=maximum_html_bytes),
        )
    candidate_status, record = _parse_and_validate_candidate(
        session.last_html,
        mapping,
        "https://fau.simplesyllabus.com/doc/offline-runtime-smoke/local-synthetic-document?mode=view",
    )
    record = record or {}
    source = record.get("source") if isinstance(record.get("source"), dict) else {}
    passed = (
        probe.get("status") == "anonymous_full_document"
        and candidate_status == "acquired"
        and record.get("course_code") == "COP4331"
        and (record.get("term_scope") or {}).get("term_id") == "202608"
        and (record.get("section_scope") or {}).get("section") == "002"
        and source.get("source_id") == "offline-runtime-smoke"
    )
    return {
        "status": "passed" if passed else "failed",
        "acquisition_status": candidate_status,
        "probe_status": probe.get("status"),
        "logical_navigations": probe.get("logical_navigations"),
        "actual_observed_responses": probe.get("actual_observed_responses"),
        "identity_validated": passed,
        "cleanup": "completed",
        "diagnostic": None,
    }
