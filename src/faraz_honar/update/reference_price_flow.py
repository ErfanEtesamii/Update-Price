"""Orchestrates a DigiKala reference-price change for products stuck at CAPPED_12PCT.

Pure orchestration over two injected collaborators, so it is unit-testable without
HTTP or a browser:
  - a DigikalaClient-like object with `get_price_boundary(variant_id)` (Open API, read-only)
  - a ReferencePriceTicketClient (panel API, via the logged-in browser session)

Steps (all of them read-only until step 3):
  1. `build_candidates`: the capped products of one DigiKala account, with their DKP
     product id, variant id and target price.
  2. `plan`: ask DigiKala for each variant's allowed selling-price boundary. A target
     INSIDE the boundary needs no ticket (a plain price update works); only products
     whose target is OUTSIDE it need a reference-price change.
  3. `execute`: file the tickets (<=100 products each), wait for DigiKala's automatic
     evaluation and return what happened per product.
The caller then re-runs the normal price update for the products listed in
`FlowResult.retry_product_ids`.

REQUESTED REFERENCE PRICE. The new reference price asked for a product is its target
price (the sheet price): once DigiKala's reference equals the target, the target is
inside the reference bracket. Override with `reference_for_target` if the business rule
turns out different.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Protocol

from faraz_honar.core.exceptions import PlatformAPIError, VariantResolutionError
from faraz_honar.platforms.digikala.links import extract_dkp_code
from faraz_honar.platforms.digikala.reference_price_tickets import (
    MAX_ITEMS_PER_TICKET,
    ReferencePriceRequest,
    ReferencePriceTicketClient,
    TicketItemResult,
    dkp_code_to_product_id,
    needs_reference_ticket,
)

logger = logging.getLogger(__name__)


class _BoundaryClient(Protocol):
    def get_price_boundary(self, variant_id: str) -> tuple[int, int]: ...


@dataclass(frozen=True)
class Candidate:
    internal_id: str
    name: str
    variant_id: str
    dkp_product_id: int
    target_price: int


@dataclass(frozen=True)
class PlannedChange:
    candidate: Candidate
    requested_reference_price: int
    min_allowed: int
    max_allowed: int


@dataclass
class Plan:
    needs_ticket: list[PlannedChange] = field(default_factory=list)
    direct_ok: list[Candidate] = field(default_factory=list)  # target already allowed
    unplannable: list[tuple[Candidate, str]] = field(default_factory=list)  # boundary lookup failed


@dataclass
class FlowResult:
    ticket_ids: list[int] = field(default_factory=list)
    items: list[TicketItemResult] = field(default_factory=list)
    finished: bool = True  # False: some ticket was still being evaluated at the timeout
    retry_product_ids: list[str] = field(default_factory=list)  # internal ids worth re-pricing now
    pending: list[Candidate] = field(default_factory=list)  # evaluated neither way yet
    rejected: list[tuple[Candidate, str]] = field(default_factory=list)  # (product, DigiKala's reason)
    errors: list[str] = field(default_factory=list)
    dry_run: bool = False


def build_candidates(
    capped_states: list,  # list[ProductStateRow]
    products_by_id: dict[str, object],  # internal_id -> Product
    platform: str,
    resolve_variant_id: Callable[[object], str] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> tuple[list[Candidate], list[tuple[str, str]]]:
    """Returns (candidates, skipped[(internal_id, reason)]).

    `resolve_variant_id(product)` (DigiKala read call) fills in a variant id the state DB
    does not have - e.g. a capped state recorded by a price check, which never stores it."""
    candidates: list[Candidate] = []
    skipped: list[tuple[str, str]] = []
    for index, state in enumerate(capped_states, start=1):
        if on_progress is not None:
            on_progress(index, len(capped_states))
        product = products_by_id.get(state.product_id)
        if product is None:
            skipped.append((state.product_id, "not in the current sheet"))
            continue
        raw_ref = product.platform_ref(platform)
        if not raw_ref:
            skipped.append((state.product_id, "no DigiKala reference in the sheet"))
            continue
        variant_id = state.variant_id
        if not variant_id and resolve_variant_id is not None:
            try:
                variant_id = resolve_variant_id(product)
            except Exception as exc:  # noqa: BLE001 - one bad product must not hide the rest
                skipped.append((state.product_id, f"variant id could not be fetched from DigiKala: {exc}"))
                continue
        if not variant_id:
            skipped.append((state.product_id, "variant id unknown"))
            continue
        if not state.target_price or state.target_price <= 0:
            skipped.append((state.product_id, "no target price"))
            continue
        try:
            dkp = dkp_code_to_product_id(extract_dkp_code(raw_ref))
        except (VariantResolutionError, ValueError) as exc:
            skipped.append((state.product_id, str(exc)))
            continue
        candidates.append(
            Candidate(
                internal_id=state.product_id,
                name=state.product_name or product.name,
                variant_id=str(variant_id),
                dkp_product_id=dkp,
                target_price=int(state.target_price),
            )
        )
    return candidates, skipped


def plan(
    candidates: list[Candidate],
    boundary_client: _BoundaryClient,
    *,
    reference_for_target: Callable[[int], int] = lambda target: target,
    on_progress: Callable[[int, int], None] | None = None,
) -> Plan:
    result = Plan()
    for index, candidate in enumerate(candidates, start=1):
        if on_progress is not None:
            on_progress(index, len(candidates))
        try:
            low, high = boundary_client.get_price_boundary(candidate.variant_id)
        except PlatformAPIError as exc:
            result.unplannable.append((candidate, str(exc)))
            continue
        if needs_reference_ticket(candidate.target_price, low, high):
            result.needs_ticket.append(
                PlannedChange(candidate, reference_for_target(candidate.target_price), low, high)
            )
        else:
            result.direct_ok.append(candidate)
    return result


def _as_int(value: object) -> int:
    try:
        return int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return 0


def plan_reference_raise(items: list[dict]) -> tuple[list[PlannedChange], list[tuple[str, str]]]:
    """Whole-account scan: products whose DigiKala reference price (`price_list`) is
    LOWER than their current selling price (`price_sale`) get a request to raise the
    reference to the selling price.

    Returns (changes, skipped[(label, reason)]). A change carries the current reference
    in `min_allowed` and the requested one in `max_allowed` / `requested_reference_price`.
    Only variants that are sellable on DigiKala count. A ticket is per PRODUCT, so a
    product whose variants differ in price is skipped (never guessed): raising one
    reference could be wrong for its siblings.
    """
    from faraz_honar.platforms.digikala.client import _is_sellable

    by_product: dict[int, list[dict]] = {}
    for item in items:
        if not _is_sellable(item):
            continue
        product_id = _as_int(item.get("product_id"))
        if product_id:
            by_product.setdefault(product_id, []).append(item)

    changes: list[PlannedChange] = []
    skipped: list[tuple[str, str]] = []
    for product_id, variants in by_product.items():
        prices = {(_as_int(v.get("price_list")), _as_int(v.get("price_sale"))) for v in variants}
        if not any(0 < reference < sale for reference, sale in prices):
            continue  # nothing to raise (already at or above the selling price)
        first = variants[0]
        name = str(first.get("product_title") or first.get("title") or f"DKP-{product_id}")
        if len(prices) != 1:
            skipped.append((f"{name} (DKP-{product_id})", "variants have different prices"))
            continue
        ((reference, sale),) = prices
        candidate = Candidate(
            internal_id=f"dkp-{product_id}",
            name=name,
            variant_id=str(first.get("id", "")),
            dkp_product_id=product_id,
            target_price=sale,
        )
        changes.append(PlannedChange(candidate, sale, reference, sale))
    changes.sort(key=lambda c: (c.max_allowed - c.min_allowed) / c.min_allowed, reverse=True)
    return changes, skipped


def execute(
    changes: list[PlannedChange],
    ticket_client: ReferencePriceTicketClient,
    *,
    wait_timeout_seconds: float = 240.0,
    poll_interval_seconds: float = 15.0,
    dry_run: bool = False,
    on_ticket_created: Callable[[int], None] | None = None,
) -> FlowResult:
    """Files the tickets and collects DigiKala's verdict. Never raises for a single bad
    ticket: errors are collected so one failed chunk does not hide the others."""
    result = FlowResult(dry_run=dry_run)
    by_dkp = {c.candidate.dkp_product_id: c.candidate for c in changes}

    # Phase 1: file every ticket (DigiKala evaluates them in parallel); phase 2: collect the
    # verdicts. Waiting per ticket one after another would cost ~2 minutes EACH.
    for start in range(0, len(changes), MAX_ITEMS_PER_TICKET):
        chunk = changes[start : start + MAX_ITEMS_PER_TICKET]
        requests_ = [
            ReferencePriceRequest(c.candidate.dkp_product_id, c.requested_reference_price)
            for c in chunk
        ]
        try:
            ticket_id = ticket_client.create_ticket(requests_)
        except PlatformAPIError as exc:
            # Includes auth failures: the caller decides to ask for a new login.
            result.errors.append(str(exc))
            raise
        if ticket_id is not None:  # None = DRY_RUN: nothing was sent
            result.ticket_ids.append(ticket_id)
            if on_ticket_created is not None:
                # Lets the caller remember the ticket NOW: a crash or restart during the
                # wait below must not lose it (it would be filed a second time).
                try:
                    on_ticket_created(ticket_id)
                except Exception:  # noqa: BLE001 - remembering is best effort
                    logger.warning("Could not remember ticket %s", ticket_id, exc_info=True)

    for ticket_id in result.ticket_ids:
        try:
            items, finished = ticket_client.wait_for_result(
                ticket_id,
                timeout_seconds=wait_timeout_seconds,
                poll_interval_seconds=poll_interval_seconds,
            )
        except PlatformAPIError as exc:
            result.errors.append(str(exc))
            raise
        result.items.extend(items)
        result.finished = result.finished and finished

    classify(result, by_dkp, missing_as_pending=True)
    return result


def classify(result: FlowResult, by_dkp: dict, *, missing_as_pending: bool = False) -> None:
    """Sorts result.items into retry_product_ids (accepted), rejected (with reason) and pending."""
    from faraz_honar.platforms.digikala.reference_price_tickets import SUCCESS_STATUSES

    result.retry_product_ids.clear()
    result.pending.clear()
    result.rejected.clear()
    final_by_dkp = {i.product_id: i for i in result.items}
    for dkp, entry in by_dkp.items():
        # One DigiKala product can be linked from several sheet rows: every row is handled.
        candidates = entry if isinstance(entry, list) else [entry]
        item = final_by_dkp.get(dkp)
        for candidate in candidates:
            if item is None:
                if missing_as_pending:
                    result.pending.append(candidate)
                continue  # otherwise: not part of these tickets
            if item.status in SUCCESS_STATUSES or item.applied:
                if candidate.internal_id not in result.retry_product_ids:
                    result.retry_product_ids.append(candidate.internal_id)
            elif item.status == "rejected":
                result.rejected.append((candidate, item.message or "—"))
            else:
                result.pending.append(candidate)


def check_tickets(ticket_ids: list[int], ticket_client, by_dkp: dict) -> FlowResult:
    """Reads the CURRENT verdict of already-filed tickets (no waiting, nothing filed)."""
    result = FlowResult(ticket_ids=list(ticket_ids))
    for ticket_id in ticket_ids:
        result.items.extend(ticket_client.get_ticket_items(ticket_id))
    result.finished = not any(
        i.status not in {"in_range", "approved", "rejected"} and not i.applied for i in result.items
    )
    classify(result, by_dkp)
    return result
