"""Keeps the last reference-price PLAN on disk.

Computing it takes ~an hour for a few hundred products (one allowed-range read each), so a
restart, a login hiccup or an accidental tap must not throw it away. It is deleted as soon as
tickets start being filed (after that the allowed ranges have moved and must be re-read) and
ignored once older than `max_age_seconds`."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict
from pathlib import Path

from faraz_honar.update.reference_price_flow import Candidate, Plan, PlannedChange

logger = logging.getLogger(__name__)

DEFAULT_MAX_AGE_SECONDS = 3 * 3600


def _path(data_dir: Path, platform: str) -> Path:
    return Path(data_dir) / "reference_plans" / f"{platform}.json"


def save(data_dir: Path, platform: str, plan: Plan, skipped: list, n_candidates: int, n_capped: int, names: dict) -> None:
    payload = {
        "saved_at": time.time(),
        "n_candidates": n_candidates,
        "n_capped": n_capped,
        "names": names,
        "skipped": [list(s) for s in skipped],
        "needs_ticket": [asdict(c) for c in plan.needs_ticket],
        "direct_ok": [asdict(c) for c in plan.direct_ok],
        "unplannable": [[asdict(c), reason] for c, reason in plan.unplannable],
    }
    path = _path(data_dir, platform)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        logger.exception("Could not save the reference-price plan for %s", platform)


def load(data_dir: Path, platform: str, max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS):
    """(plan, skipped, n_candidates, n_capped, names, saved_at) or None."""
    path = _path(data_dir, platform)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        saved_at = float(payload["saved_at"])
        if time.time() - saved_at > max_age_seconds:
            return None
        plan = Plan(
            needs_ticket=[
                PlannedChange(Candidate(**c["candidate"]), c["requested_reference_price"], c["min_allowed"], c["max_allowed"])
                for c in payload["needs_ticket"]
            ],
            direct_ok=[Candidate(**c) for c in payload["direct_ok"]],
            unplannable=[(Candidate(**c), reason) for c, reason in payload["unplannable"]],
        )
        skipped = [tuple(s) for s in payload["skipped"]]
        return plan, skipped, payload["n_candidates"], payload["n_capped"], payload["names"], saved_at
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        logger.exception("Ignoring an unreadable saved reference-price plan for %s", platform)
        return None


def clear(data_dir: Path, platform: str) -> None:
    try:
        _path(data_dir, platform).unlink(missing_ok=True)
    except OSError:
        logger.debug("Could not delete the saved plan", exc_info=True)
