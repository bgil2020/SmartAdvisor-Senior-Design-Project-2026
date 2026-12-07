"""Short-lived in-process cache for validated public evidence."""

import os
from collections import OrderedDict
from concurrent.futures import Future, TimeoutError
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event, Lock
from time import monotonic

from .conversation_progress import progress
from .session_evidence import validate_session_records

_lock = Lock()
_cache = OrderedDict()
_inflight = {}
_foreground_count = 0
_active_prefetch: tuple[str, Event, tuple[str, str, str, str | None] | None] | None = None
_preempted_prefetch: tuple[str, str, str, str | None] | None = None
_prefetch_cancel_event: ContextVar[Event | None] = ContextVar("prefetch_cancel_event", default=None)
prefetch_slot = Lock()
foreground_syllabus_slot = Lock()


class AcquisitionCancelled(RuntimeError):
    """Raised internally when a background prefetch is preempted by a foreground query."""


def prefetch_enabled():
    return os.getenv("SOURCE_PREFETCH_ENABLED", "false").strip().lower() == "true"


def parallel_syllabus_fetch_enabled():
    return os.getenv("ACQUISITION_PARALLEL_SYLLABUS_FETCH", "").strip().casefold() == "true"


@contextmanager
def background_prefetch_scope(
    course_code: str,
    *,
    term: str | None = None,
    section: str | None = None,
    crn: str | None = None,
):
    """Track the currently prefetching course so foreground queries for another course can preempt it."""
    global _active_prefetch
    cancel_event = Event()
    norm_course = str(course_code).replace(" ", "").upper()
    target = (norm_course, str(term), str(section), crn) if term and section else None
    token = (norm_course, cancel_event, target)
    context_token = _prefetch_cancel_event.set(cancel_event)
    with _lock:
        _active_prefetch = token
    try:
        yield cancel_event
    finally:
        _prefetch_cancel_event.reset(context_token)
        with _lock:
            if _active_prefetch is token:
                _active_prefetch = None


def current_acquisition_cancelled() -> bool:
    cancel_event = _prefetch_cancel_event.get()
    return bool(cancel_event is not None and cancel_event.is_set())


def preempt_unrelated_prefetch(requested_courses: set[str] | list[str] | tuple[str, ...]) -> bool:
    """Cancel an in-progress background prefetch if it is not for any requested course."""
    global _preempted_prefetch
    normalized = {str(course).replace(" ", "").upper() for course in requested_courses if course}
    if not normalized:
        return False
    with _lock:
        if _active_prefetch is None:
            return False
        active_course, cancel_event, target = _active_prefetch
        if active_course in normalized:
            return False
        if target is not None:
            _preempted_prefetch = target
        cancel_event.set()
        return True


def pop_preempted_prefetch() -> tuple[str, str, str, str | None] | None:
    """Pop the most recently preempted prefetch target once no foreground request is active."""
    global _preempted_prefetch
    with _lock:
        if _foreground_count > 0 or _preempted_prefetch is None:
            return None
        target = _preempted_prefetch
        _preempted_prefetch = None
        return target


def has_cached_source(key) -> bool:
    with _lock:
        entry = _cache.get(key)
        return bool(entry and entry[0] > monotonic())


@contextmanager
def foreground_source_priority():
    global _foreground_count
    with _lock:
        _foreground_count += 1
    try:
        yield
    finally:
        with _lock:
            _foreground_count -= 1


def foreground_active():
    with _lock:
        return _foreground_count > 0


def cached_source(key, acquire, *, wait_seconds=50):
    if not prefetch_enabled():
        return acquire()

    progress("source_cache")
    with _lock:
        entry = _cache.get(key)
        if entry and entry[0] > monotonic():
            records, _ = validate_session_records([entry[1]])
            if records:
                _cache.move_to_end(key)
                progress("saved_source", "cache_hit")
                return {"status": "acquired", "record": records[0], "request_count": 0, "cache_hit": True}
        _cache.pop(key, None)
        future = _inflight.get(key)
        if future is None:
            future = _inflight[key] = Future()
            owner = True
        else:
            owner = False
    if not owner:
        progress("source_queue", "joined")
        try:
            result = future.result(timeout=wait_seconds)
        except TimeoutError:
            return {"status": "source_queue_timeout", "request_count": 0}
        if result.get("record"):
            progress("saved_source", "joined")
        return {**result, "request_count": 0, "application_acquisition_attempts": 0, "coalesced": True}

    try:
        result = acquire()
        record = result.get("record")
        if result.get("status") == "acquired" and record and result.get("source_discovery", {}).get("status") != "reference_source_selected":
            records, _ = validate_session_records([record])
            if records:
                with _lock:
                    _cache[key] = (monotonic() + 300, records[0])
                    if len(_cache) > 8:
                        _cache.popitem(last=False)
        future.set_result(result)
        return result
    except BaseException as exc:
        future.set_exception(exc)
        raise
    finally:
        with _lock:
            _inflight.pop(key, None)
