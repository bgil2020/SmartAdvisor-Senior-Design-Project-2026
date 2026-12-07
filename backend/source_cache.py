"""Short-lived in-process cache for validated public evidence."""

import os
from collections import OrderedDict
from concurrent.futures import Future, TimeoutError
from contextlib import contextmanager
from threading import Lock
from time import monotonic

from .conversation_progress import progress
from .session_evidence import validate_session_records

_lock = Lock()
_cache = OrderedDict()
_inflight = {}
_foreground_count = 0
prefetch_slot = Lock()


def prefetch_enabled():
    return os.getenv("SOURCE_PREFETCH_ENABLED", "false").strip().lower() == "true"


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
