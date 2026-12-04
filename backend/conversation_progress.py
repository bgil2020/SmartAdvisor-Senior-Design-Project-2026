"""Allowlisted progress events shared by the conversation and source adapters."""

from contextvars import ContextVar
from time import monotonic

progress_sink = ContextVar("conversation_progress_sink", default=None)


def progress(stage: str, outcome: str = "started") -> None:
    sink = progress_sink.get()
    if sink is not None:
        sink(stage, outcome, monotonic())
