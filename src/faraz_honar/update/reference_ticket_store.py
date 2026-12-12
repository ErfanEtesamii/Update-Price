"""Remembers which reference-price tickets were filed, so the "🎫 نتیجه‌ی تیکت‌ها" button can
read their verdicts later (DigiKala may take hours) without filing anything again."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

logger = logging.getLogger(__name__)
_MAX_AGE_SECONDS = 3 * 24 * 3600


def _path(data_dir: Path, platform: str) -> Path:
    return Path(data_dir) / "reference_tickets" / f"{platform}.json"


def load(data_dir: Path, platform: str) -> list[int]:
    try:
        raw = json.loads(_path(data_dir, platform).read_text(encoding="utf-8"))
        now = time.time()
        return [int(t["id"]) for t in raw if now - float(t["saved_at"]) <= _MAX_AGE_SECONDS]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("Ignoring unreadable ticket list for %s", platform)
        return []


def save(data_dir: Path, platform: str, ticket_ids: list[int]) -> None:
    """Replaces the remembered tickets with `ticket_ids` (empty list = forget them all)."""
    path = _path(data_dir, platform)
    try:
        if not ticket_ids:
            path.unlink(missing_ok=True)
            return
        old = {}
        try:
            old = {int(t["id"]): float(t["saved_at"]) for t in json.loads(path.read_text(encoding="utf-8"))}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        now = time.time()
        payload = [{"id": int(t), "saved_at": old.get(int(t), now)} for t in ticket_ids]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
    except OSError:
        logger.warning("Could not save the ticket list for %s", platform)


def add(data_dir: Path, platform: str, ticket_ids: list[int]) -> None:
    save(data_dir, platform, sorted(set(load(data_dir, platform)) | {int(t) for t in ticket_ids}))
