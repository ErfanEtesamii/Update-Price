from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from faraz_honar.core.exceptions import PlatformAPIError, PlatformAuthError
from faraz_honar.platforms.digikala.auth import TokenManager
from faraz_honar.platforms.digikala.client import DigikalaClient
from faraz_honar.platforms.digikala.reference_price_tickets import (
    MAX_ITEMS_PER_TICKET,
    BearerTransport,
    PanelResponse,
    ReferencePriceRequest,
    ReferencePriceTicketClient,
    dkp_code_to_product_id,
    needs_reference_ticket,
)

_REQ = "faraz_honar.platforms.digikala.reference_price_tickets.requests.request"


def _tm(tmp_path: Path) -> TokenManager:
    return TokenManager(
        base_url="https://seller.digikala.com",
        tokens_file=tmp_path / "t.json",
        bootstrap_access_token="acc",
        bootstrap_refresh_token="ref",
        enable_refresh=False,
    )


def _client(
    tmp_path: Path, *, dry_run: bool = False, panel_cookie: str | None = None, **kw
) -> ReferencePriceTicketClient:
    transport = BearerTransport(
        base_url="https://seller.digikala.com", token_manager=_tm(tmp_path), panel_cookie=panel_cookie
    )
    return ReferencePriceTicketClient(transport=transport, dry_run=dry_run, **kw)


class _FakeTransport:
    """Records calls and replays scripted responses (no HTTP at all)."""

    def __init__(self, *responses: PanelResponse):
        self.calls: list[tuple] = []
        self._responses = list(responses)

    def request(self, method, path, json_body=None):
        self.calls.append((method, path, json_body))
        return self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]


def _resp(status: int = 200, body: dict | None = None) -> MagicMock:
    import json

    return MagicMock(status_code=status, json=lambda: body or {}, text=json.dumps(body or {}))


def _item(pid: int, status: str, cur: int, sug: int) -> dict:
    return {
        "status": status,
        "product": {"id": pid},
        "current_reference_price": cur,
        "suggested_reference_price": sug,
        "rejection_reason": {"description": "msg"},
    }


def test_dkp_code_to_product_id():
    assert dkp_code_to_product_id("DKP-17323458") == 17323458
    assert dkp_code_to_product_id("17323458") == 17323458
    with pytest.raises(ValueError):
        dkp_code_to_product_id("abc")


def test_needs_reference_ticket():
    assert not needs_reference_ticket(100, 90, 110)
    assert needs_reference_ticket(120, 90, 110)
    assert needs_reference_ticket(80, 90, 110)


def test_create_ticket_sends_the_exact_body_observed_on_the_panel(tmp_path):
    with patch(_REQ, return_value=_resp(200, {"status": "ok", "data": {"request": {"id": 6884436}}})) as m:
        ticket = _client(tmp_path).create_ticket(
            [ReferencePriceRequest(17323458, 67_000_000), ReferencePriceRequest(21624247, 48_000_000)]
        )
    assert ticket == 6884436
    args, kwargs = m.call_args
    assert args == ("POST", "https://seller.digikala.com/api/v2/tickets/requests")
    assert kwargs["json"] == {
        "sub_category_id": "113",
        "form": {
            "ticketing_input_233": ["opt_0"],
            "ticketing_input_234": [
                {"product_id": 17323458, "is_registered_in_124": None, "new_reference_price": 67000000, "link": None},
                {"product_id": 21624247, "is_registered_in_124": None, "new_reference_price": 48000000, "link": None},
            ],
        },
    }
    assert kwargs["headers"]["Authorization"] == "Bearer acc"


def test_dry_run_sends_nothing(tmp_path):
    with patch(_REQ) as m:
        assert _client(tmp_path, dry_run=True).create_ticket([ReferencePriceRequest(1, 100)]) is None
    m.assert_not_called()


def test_create_ticket_validation(tmp_path):
    c = _client(tmp_path)
    with pytest.raises(ValueError):
        c.create_ticket([])
    with pytest.raises(ValueError):
        c.create_ticket([ReferencePriceRequest(1, 100), ReferencePriceRequest(1, 200)])
    with pytest.raises(ValueError):
        c.create_ticket([ReferencePriceRequest(1, 0)])
    with pytest.raises(ValueError):
        c.create_ticket([ReferencePriceRequest(i, 100) for i in range(1, MAX_ITEMS_PER_TICKET + 2)])


def test_auth_failure_is_distinguished(tmp_path):
    with patch(_REQ, return_value=_resp(401, {})):
        with pytest.raises(PlatformAuthError):
            _client(tmp_path).create_ticket([ReferencePriceRequest(1, 100)])


def test_missing_request_id_is_an_error(tmp_path):
    with patch(_REQ, return_value=_resp(200, {"status": "ok", "data": {}})):
        with pytest.raises(PlatformAPIError):
            _client(tmp_path).create_ticket([ReferencePriceRequest(1, 100)])


def test_cookie_is_sent_when_given(tmp_path):
    with patch(_REQ, return_value=_resp(200, {"data": {"items": []}})) as m:
        _client(tmp_path, panel_cookie="a=b").get_ticket_items(5)
    assert m.call_args.kwargs["headers"]["Cookie"] == "a=b"


def test_get_ticket_items_parses_real_shape(tmp_path):
    body = {"data": {"items": [_item(17323458, "in_range", 65396700, 67000000)]}}
    with patch(_REQ, return_value=_resp(200, body)):
        (item,) = _client(tmp_path).get_ticket_items(6884436)
    assert (item.product_id, item.status, item.message) == (17323458, "in_range", "msg")
    assert not item.applied


def test_wait_for_result_finishes_on_final_status(tmp_path):
    pending = {"data": {"items": [_item(1, "new", 100, 120)]}}
    done = {"data": {"items": [_item(1, "in_range", 100, 120)]}}
    clock = {"t": 0.0}
    c = _client(
        tmp_path,
        sleep=lambda s: clock.__setitem__("t", clock["t"] + s),
        monotonic=lambda: clock["t"],
    )
    with patch(_REQ, side_effect=[_resp(200, pending), _resp(200, done)]):
        items, finished = c.wait_for_result(7, poll_interval_seconds=15)
    assert finished and items[0].status == "in_range"


def test_wait_for_result_times_out_without_guessing(tmp_path):
    pending = {"data": {"items": [_item(1, "weird_unknown", 100, 120)]}}
    clock = {"t": 0.0}
    c = _client(
        tmp_path,
        sleep=lambda s: clock.__setitem__("t", clock["t"] + s),
        monotonic=lambda: clock["t"],
    )
    with patch(_REQ, return_value=_resp(200, pending)):
        items, finished = c.wait_for_result(7, timeout_seconds=40, poll_interval_seconds=15)
    assert not finished and items[0].status == "weird_unknown"


def test_applied_counts_as_final(tmp_path):
    done = {"data": {"items": [_item(1, "something_new", 120, 120)]}}
    with patch(_REQ, return_value=_resp(200, done)):
        items, finished = _client(tmp_path).wait_for_result(7)
    assert finished and items[0].applied


def test_get_price_boundary(tmp_path):
    client = DigikalaClient(
        base_url="https://seller.digikala.com",
        token_manager=_tm(tmp_path),
        dry_run=True,
        read_delay_seconds=0,
        write_delay_seconds=0,
    )
    body = {"status": "ok", "data": {"default_price_boundary": {"min_allowed_price": 10000, "max_allowed_price": 20000}}}
    with patch("faraz_honar.platforms.digikala.client.requests.request", return_value=_resp(200, body)) as m:
        assert client.get_price_boundary("42") == (10000, 20000)
    assert m.call_args.args[1].endswith("/open-api/v1/pricing/price-stats/42/boundary")


def test_works_over_any_transport_without_http():
    import json

    fake = _FakeTransport(PanelResponse(200, json.dumps({"data": {"request": {"id": 9}}})))
    c = ReferencePriceTicketClient(transport=fake, dry_run=False)
    assert c.create_ticket([ReferencePriceRequest(5, 1000)]) == 9
    assert fake.calls[0][:2] == ("POST", "/tickets/requests")


def test_panel_login_required_surfaces_as_auth_error():
    fake = _FakeTransport(PanelResponse(401, "{}"))
    c = ReferencePriceTicketClient(transport=fake, dry_run=False)
    with pytest.raises(PlatformAuthError):
        c.get_ticket_items(1)
