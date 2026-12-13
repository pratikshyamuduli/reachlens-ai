"""Request-scoped generation accounting. Never retain prompts or transport details."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from time import perf_counter

_events = ContextVar("reachlens_events", default=None)


@contextmanager
def capture():
    start = perf_counter()
    events = []
    token = _events.set(events)
    runtime = {"started_at": datetime.now(timezone.utc).isoformat(), "model_calls": events}
    try:
        yield runtime
    finally:
        runtime["elapsed_ms"] = round((perf_counter() - start) * 1000, 3)
        _events.reset(token)


def generation(model, status, usage=None):
    events = _events.get()
    if events is None:
        return
    entry = {"provider": "Google", "model": model, "status": status, "usage": None}
    if usage:
        entry["usage"] = {k: usage[k] for k in ("prompt_tokens", "output_tokens", "thought_tokens",
                          "cached_input_tokens", "total_tokens", "pricing") if k in usage}
    events.append(entry)
