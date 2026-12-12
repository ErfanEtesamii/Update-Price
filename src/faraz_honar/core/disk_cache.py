"""A tiny JSON key->value cache on disk with a time-to-live.

Used for DigiKala lookups that are slow (one rate-limited request each) but change rarely:
variant ids (stable for days) and allowed price ranges (stable for a couple of hours, until a
ticket is filed for that variant). Never raises: a broken cache file just means a cache miss."""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)


class DiskCache:
    def __init__(self, path: Path, ttl_seconds: float):
        self._path = Path(path)
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._data: dict[str, list] = {}  # key -> [saved_at, value]
        self._dirty = 0
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._data = {k: v for k, v in raw.items() if isinstance(v, list) and len(v) == 2}
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            logger.warning("Ignoring unreadable cache file %s", self._path)

    def get(self, key: str):
        with self._lock:
            entry = self._data.get(str(key))
            if entry is None or time.time() - float(entry[0]) > self._ttl:
                return None
            return entry[1]

    def set(self, key: str, value, *, flush_every: int = 25) -> None:
        with self._lock:
            self._data[str(key)] = [time.time(), value]
            self._dirty += 1
            should_flush = self._dirty >= flush_every
        if should_flush:
            self.save()

    def invalidate(self, keys) -> None:
        with self._lock:
            for key in keys:
                self._data.pop(str(key), None)
            self._dirty += 1
        self.save()

    def save(self) -> None:
        with self._lock:
            now = time.time()
            self._data = {k: v for k, v in self._data.items() if now - float(v[0]) <= self._ttl}
            payload = json.dumps(self._data, ensure_ascii=False)
            self._dirty = 0
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(self._path)
        except OSError:
            logger.warning("Could not write cache file %s", self._path)
