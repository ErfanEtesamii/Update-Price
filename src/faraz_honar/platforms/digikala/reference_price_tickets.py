"""Reference-price change requests via the DigiKala seller panel's ticketing API.

DigiKala's documented Open API (`/open-api/v1`) can READ a variant's reference
price (`price_list`) but has no endpoint to change it. The seller panel does it
with a support ticket: category "قیمت‌گذاری" (13), subject "فرم درخواست ثبت قیمت
مرجع – قیمت پیشنهادی" (sub-category 113). DigiKala evaluates that ticket
automatically (the panel says it takes about two minutes).

THIS IS AN UNDOCUMENTED, PANEL-INTERNAL API (`{base_url}/api/v2/...`), captured
from the live panel on 2026-11-21. It can change without notice. What was
observed against the real panel:

  POST /api/v2/tickets/requests
       {"sub_category_id": "113",
        "form": {"ticketing_input_233": ["opt_0"],            # "pick products from panel"
                 "ticketing_input_234": [{"product_id": 17323458,
                                          "is_registered_in_124": null,
                                          "new_reference_price": 67000000,
                                          "link": null}, ...]}}
       -> 200 {"status": "ok", "data": {"request": {"id": 6884436}}}

  GET  /api/v2/pricing/ticketing/requests/{id}/items
       -> data.items[]: {id, status, product{id,title}, current_reference_price,
                         suggested_reference_price, last_reference_price_updated_at,
                         rejection_reason{title, description}}
          Only status "in_range" has been observed so far (target price was already
          inside the current reference bracket, so nothing needed to change).
          Other status values are NOT known yet; see `wait_for_result`.

AUTH. Verified 2026-11-21: the Open API bearer token is REJECTED here (HTTP 401,
even with the required "DigikalaTrustedBot/SelfToken/<code>" User-Agent), while the
same token works on /open-api/v1. These calls need the panel's login session. The
client therefore talks through a `PanelTransport`:
  - BrowserTransport (production): requests are issued from inside a logged-in
    browser page (panel_session.PanelBrowserSession); the panel's own JS keeps the
    session fresh. Logging in needs reCAPTCHA + SMS OTP, i.e. a human.
  - BearerTransport: plain HTTP with a bearer token and/or Cookie header, kept for
    tests and for the day DigiKala accepts it.
A rejected session raises PanelLoginRequired/PlatformAuthError so callers can ask a
human to log in again instead of treating it as bad data.

DRY_RUN: `create_ticket` never sends anything when dry_run is true (it is a
write that changes real prices); the read-only calls are always allowed.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Protocol

import requests

from faraz_honar.core.exceptions import PlatformAPIError, PlatformAuthError
from faraz_honar.platforms.digikala.auth import TokenManager

logger = logging.getLogger(__name__)

REFERENCE_PRICE_SUB_CATEGORY_ID = "113"
_FORM_MODE_FIELD = "ticketing_input_233"  # "how to pick products"
_FORM_MODE_FROM_PANEL = "opt_0"  # "انتخاب کالا از پنل" (opt_1 = Excel upload)
_FORM_PRODUCTS_FIELD = "ticketing_input_234"
MAX_ITEMS_PER_TICKET = 100  # panel's limit for the "pick from panel" mode

# Statuses that mean "DigiKala has finished evaluating this item". Seen in real tickets:
# in_range (target already allowed), approved (the new reference was accepted), rejected
# (with a reason) and pending (still being reviewed - NOT final).
DEFAULT_FINAL_STATUSES = frozenset({"in_range", "approved", "rejected"})
SUCCESS_STATUSES = frozenset({"in_range", "approved"})


@dataclass(frozen=True)
class ReferencePriceRequest:
    """One product whose reference price should change. `product_id` is the
    numeric DKP code (the "17323458" of "DKP-17323458"), NOT the variant id."""

    product_id: int
    new_reference_price: int  # Rial


@dataclass(frozen=True)
class TicketItemResult:
    product_id: int
    status: str
    current_reference_price: int | None
    suggested_reference_price: int | None
    message: str | None

    @property
    def applied(self) -> bool:
        """The reference price now equals what was asked for."""
        return (
            self.current_reference_price is not None
            and self.current_reference_price == self.suggested_reference_price
        )


def dkp_code_to_product_id(dkp_code: str) -> int:
    """'DKP-17323458', 'dkp-17323458' or '17323458' -> 17323458."""
    digits = dkp_code.strip().lower().removeprefix("dkp-")
    if not digits.isdigit():
        raise ValueError(f"Not a DKP code: {dkp_code!r}")
    return int(digits)


def needs_reference_ticket(target_price: int, min_allowed: int, max_allowed: int) -> bool:
    """True when `target_price` is outside the variant's allowed selling-price
    boundary, i.e. only a reference-price change can make it acceptable. Inside
    the boundary a plain selling_price update is enough and no ticket is needed.
    """
    return not (min_allowed <= target_price <= max_allowed)


@dataclass(frozen=True)
class PanelResponse:
    status: int
    text: str

    def json(self) -> Any:
        import json

        return json.loads(self.text)


class PanelTransport(Protocol):
    def request(self, method: str, path: str, json_body: dict | None = None) -> PanelResponse:
        """`path` is relative to /api/v2 (e.g. "/tickets/requests")."""


class BearerTransport:
    """Plain HTTP with a bearer token and/or Cookie header."""

    def __init__(
        self,
        *,
        base_url: str,
        token_manager: TokenManager | None,
        panel_cookie: str | None = None,
        timeout_seconds: float = 30.0,
        user_agent: str | None = None,
    ):
        if token_manager is None and not panel_cookie:
            raise ValueError("Need a token_manager and/or a panel_cookie to authenticate.")
        self._api = base_url.rstrip("/") + "/api/v2"
        self._token_manager = token_manager
        self._cookie = panel_cookie
        self._timeout = timeout_seconds
        self._user_agent = user_agent

    def request(self, method: str, path: str, json_body: dict | None = None) -> PanelResponse:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if self._token_manager is not None:
            headers["Authorization"] = f"Bearer {self._token_manager.current_tokens().access_token}"
        if self._cookie:
            headers["Cookie"] = self._cookie
        if self._user_agent:
            headers["User-Agent"] = self._user_agent
        try:
            response = requests.request(
                method, self._api + path, headers=headers, json=json_body, timeout=self._timeout
            )
        except requests.RequestException as exc:
            raise PlatformAPIError(
                f"DigiKala panel request failed ({method} {path}): {exc}", retryable=True
            ) from exc
        return PanelResponse(status=response.status_code, text=response.text)


class ReferencePriceTicketClient:
    def __init__(
        self,
        *,
        transport: PanelTransport,
        dry_run: bool,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self._transport = transport
        self._dry_run = dry_run
        self._sleep = sleep
        self._monotonic = monotonic

    # -- public API -------------------------------------------------------------
    def create_ticket(self, requests_: list[ReferencePriceRequest]) -> int | None:
        """Files the ticket and returns its id; None under DRY_RUN (nothing sent)."""
        if not requests_:
            raise ValueError("No products to request a reference-price change for.")
        if len(requests_) > MAX_ITEMS_PER_TICKET:
            raise ValueError(
                f"A ticket holds at most {MAX_ITEMS_PER_TICKET} products "
                f"(got {len(requests_)}); split it into several tickets."
            )
        ids = [r.product_id for r in requests_]
        if len(set(ids)) != len(ids):
            raise ValueError("The same product appears twice in one ticket.")
        for r in requests_:
            if r.new_reference_price <= 0:
                raise ValueError(f"Invalid price for DKP-{r.product_id}: {r.new_reference_price}")

        body = {
            "sub_category_id": REFERENCE_PRICE_SUB_CATEGORY_ID,
            "form": {
                _FORM_MODE_FIELD: [_FORM_MODE_FROM_PANEL],
                _FORM_PRODUCTS_FIELD: [
                    {
                        "product_id": r.product_id,
                        "is_registered_in_124": None,
                        "new_reference_price": int(r.new_reference_price),
                        "link": None,
                    }
                    for r in requests_
                ],
            },
        }
        if self._dry_run:
            logger.info(
                "[DRY RUN] Would file a reference-price ticket for %d product(s): %s",
                len(requests_),
                {r.product_id: r.new_reference_price for r in requests_},
            )
            return None

        data = self._request("POST", "/tickets/requests", json_body=body)
        try:
            ticket_id = int(data["data"]["request"]["id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise PlatformAPIError(
                f"Reference-price ticket response had no request id: {data!r}", retryable=False
            ) from exc
        logger.info("DigiKala reference-price ticket %s filed for %d product(s).", ticket_id, len(ids))
        return ticket_id

    def get_ticket_items(self, ticket_id: int) -> list[TicketItemResult]:
        """Reads every page of the ticket's items (the panel returns 50 per page)."""
        results: list[TicketItemResult] = []
        page, total_pages = 1, 1
        while page <= total_pages and page <= 40:
            data = self._request("GET", f"/pricing/ticketing/requests/{ticket_id}/items?page={page}")
            body = data.get("data") or {}
            pager = body.get("pager") or {}
            try:
                total_pages = max(1, int(pager.get("total_pages") or 1))
            except (TypeError, ValueError):
                total_pages = 1
            items = body.get("items", [])
            logger.info(
                "DigiKala ticket %s page %d/%d: %d items (total_rows=%s)",
                ticket_id, page, total_pages, len(items), pager.get("total_rows"),
            )
            for item in items:
                reason = item.get("rejection_reason") or {}
                results.append(
                    TicketItemResult(
                        product_id=int(item["product"]["id"]),
                        status=str(item.get("status")),
                        current_reference_price=_int_or_none(item.get("current_reference_price")),
                        suggested_reference_price=_int_or_none(item.get("suggested_reference_price")),
                        message=reason.get("description") or reason.get("title"),
                    )
                )
            if not items:
                break
            page += 1
        return results

    def wait_for_result(
        self,
        ticket_id: int,
        *,
        timeout_seconds: float = 240.0,
        poll_interval_seconds: float = 15.0,
        final_statuses: frozenset[str] = DEFAULT_FINAL_STATUSES,
    ) -> tuple[list[TicketItemResult], bool]:
        """Polls until every item is final or the timeout passes. Returns
        (latest items, finished). An item is final when its status is in
        `final_statuses` or its reference price already equals the request.
        `finished=False` means "still being evaluated (or an unknown status)" -
        report the statuses instead of assuming success or failure."""
        deadline = self._monotonic() + timeout_seconds
        items: list[TicketItemResult] = []
        while True:
            items = self.get_ticket_items(ticket_id)
            if items and all(i.status in final_statuses or i.applied for i in items):
                return items, True
            if self._monotonic() + poll_interval_seconds > deadline:
                return items, False
            self._sleep(poll_interval_seconds)

    # -- plumbing -----------------------------------------------------------------
    def _request(self, method: str, path: str, *, json_body: dict | None = None) -> dict:
        response = self._transport.request(method, path, json_body)
        if response.status in (401, 403):
            raise PlatformAuthError(
                f"DigiKala panel API rejected the session ({method} {path}, HTTP {response.status}). "
                f"A panel login is required.",
                status_code=response.status,
                retryable=False,
            )
        if response.status == 429:
            raise PlatformAPIError(
                f"DigiKala panel API rate limited ({method} {path}).", status_code=429, retryable=False
            )
        if response.status not in (200, 201):
            raise PlatformAPIError(
                f"DigiKala panel API error ({method} {path}, HTTP {response.status}): "
                f"{response.text[:500]}",
                status_code=response.status,
                retryable=response.status >= 500,
            )
        try:
            return response.json()
        except ValueError as exc:
            raise PlatformAPIError(
                f"DigiKala panel API returned non-JSON ({method} {path}): {response.text[:200]}",
                status_code=response.status,
                retryable=False,
            ) from exc


def _int_or_none(value: object) -> int | None:
    try:
        return None if value is None else int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
