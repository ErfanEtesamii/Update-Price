"""Tiny thread-safe "what is the bot doing right now" board.

Long jobs (catalog scans, reference-price planning/tickets) report a one-line status here;
the 📡 live-status button reads it. Purely informational: nothing depends on it, and every
function is safe to call from any thread."""

from __future__ import annotations

import threading
import time

_lock = threading.Lock()
_items: dict[str, tuple[str, float, float]] = {}  # key -> (text, started, updated)


def set_activity(key: str, text: str) -> None:
    now = time.time()
    with _lock:
        started = _items[key][1] if key in _items else now
        _items[key] = (text, started, now)


def clear_activity(key: str) -> None:
    with _lock:
        _items.pop(key, None)


def snapshot() -> list[tuple[str, str, float, float]]:
    """[(key, text, seconds_running, seconds_since_last_update)] oldest first."""
    now = time.time()
    with _lock:
        rows = [(k, t, now - s, now - u) for k, (t, s, u) in _items.items()]
    return sorted(rows, key=lambda r: -r[2])
