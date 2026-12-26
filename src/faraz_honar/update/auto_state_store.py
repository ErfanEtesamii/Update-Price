"""Remembers an unfinished automatic process (🤖) across a bot restart.

One small JSON file in the data directory holds the platform being processed, which
stages are finished, what was found so far and the platforms still waiting behind it.
It is written after every stage, removed when the whole sequence ends (or the person
pressed ⏹), and read once at startup so the process continues where it was cut off.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)
FILE_NAME = "auto_process_state.json"


def _path(data_dir: Path, channel: str) -> Path:
    # One file per bot: Telegram and Bale share the data directory, and each
    # must continue only its own process. Telegram keeps the original name.
    name = FILE_NAME if channel == "telegram" else f"auto_process_state_{channel}.json"
    return Path(data_dir) / name


def save(data_dir: Path, state: dict, channel: str = "telegram") -> None:
    path = _path(data_dir, channel)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)  # atomic: a crash never leaves half a file
    except OSError:
        logger.warning("Could not save the automatic-process state", exc_info=True)


def load(data_dir: Path, channel: str = "telegram") -> dict | None:
    try:
        raw = json.loads(_path(data_dir, channel).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("Ignoring an unreadable automatic-process state file")
        return None
    return raw if isinstance(raw, dict) and raw.get("platform") else None


def clear(data_dir: Path, channel: str = "telegram") -> None:
    try:
        _path(data_dir, channel).unlink(missing_ok=True)
    except OSError:
        logger.warning("Could not remove the automatic-process state file", exc_info=True)
