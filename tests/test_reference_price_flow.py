import json
from types import SimpleNamespace

import pytest

from faraz_honar.core.exceptions import PlatformAPIError, PlatformAuthError
from faraz_honar.platforms.digikala.reference_price_tickets import (
    PanelResponse,
    ReferencePriceTicketClient,
)
from faraz_honar.update import reference_price_flow as flow


def _state(pid, *, variant="v1", target=1_000_000, name="n"):
    return SimpleNamespace(product_id=pid, variant_id=variant, target_price=target, product_name=name)


def _product(pid, ref):
    return SimpleNamespace(
        name=f"name-{pid}", platform_ref=lambda p, ref=ref: ref if p == "digikala" else None
    )


def test_build_candidates_maps_and_reports_skips():
    states = [_state("a"), _state("b"), _state("c", variant=None), _state("d", target=0), _state("zzz")]
    products = {
        "a": _product("a", "https://www.digikala.com/product/dkp-1234/x"),
        "b": _product("b", "abc"),  # not a valid ref -> skipped
        "c": _product("c", "555"),
        "d": _product("d", "555"),
    }
    cands, skipped = flow.build_candidates(states, products, "digikala")
    assert [(c.internal_id, c.dkp_product_id, c.variant_id) for c in cands] == [("a", 1234, "v1")]
    assert {pid for pid, _ in skipped} == {"b", "c", "d", "zzz"}


class _Boundary:
    def __init__(self, mapping):
        self._m = mapping

    def get_price_boundary(self, variant_id):
        v = self._m[variant_id]
        if isinstance(v, Exception):
            raise v
        return v


def _cand(pid, dkp, variant, target):
    return flow.Candidate(pid, pid, variant, dkp, target)


def test_plan_splits_by_boundary():
    cands = [_cand("in", 1, "v1", 100), _cand("out", 2, "v2", 500), _cand("bad", 3, "v3", 100)]
    plan = flow.plan(
        cands,
        _Boundary({"v1": (90, 110), "v2": (90, 110), "v3": PlatformAPIError("x")}),
    )
    assert [c.internal_id for c in plan.direct_ok] == ["in"]
    assert [p.candidate.internal_id for p in plan.needs_ticket] == ["out"]
    assert plan.needs_ticket[0].requested_reference_price == 500  # default: ask the target
    assert [c.internal_id for c, _ in plan.unplannable] == ["bad"]


class _FakeTransport:
    def __init__(self, ticket_id, items):
        self.items, self.ticket_id, self.calls = items, ticket_id, []

    def request(self, method, path, json_body=None):
        self.calls.append((method, path, json_body))
        if method == "POST":
            return PanelResponse(200, json.dumps({"data": {"request": {"id": self.ticket_id}}}))
        return PanelResponse(200, json.dumps({"data": {"items": self.items}}))


def _item(pid, status, cur, sug):
    return {"status": status, "product": {"id": pid}, "current_reference_price": cur,
            "suggested_reference_price": sug, "rejection_reason": None}


def _change(pid, dkp, target):
    return flow.PlannedChange(_cand(pid, dkp, "v", target), target, 0, 1)


def _client(transport, **kw):
    return ReferencePriceTicketClient(transport=transport, dry_run=kw.pop("dry_run", False),
                                      sleep=lambda s: None, **kw)


def test_execute_retries_only_products_whose_ticket_resolved():
    t = _FakeTransport(77, [_item(1, "in_range", 90, 100), _item(2, "mystery", 90, 500)])
    res = flow.execute([_change("a", 1, 100), _change("b", 2, 500)], _client(t),
                       wait_timeout_seconds=0, poll_interval_seconds=1)
    assert res.ticket_ids == [77]
    assert res.retry_product_ids == ["a"]
    assert [c.internal_id for c in res.pending] == ["b"]
    assert res.finished is False  # "mystery" never became final


def test_execute_dry_run_sends_nothing():
    t = _FakeTransport(1, [])
    res = flow.execute([_change("a", 1, 100)], _client(t, dry_run=True), dry_run=True)
    assert t.calls == [] and res.ticket_ids == [] and res.dry_run


def test_execute_splits_into_tickets_of_100():
    items = [_item(i, "in_range", 1, 1) for i in range(1, 151)]
    t = _FakeTransport(5, items)
    changes = [_change(f"p{i}", i, 10) for i in range(1, 151)]
    res = flow.execute(changes, _client(t), wait_timeout_seconds=10, poll_interval_seconds=1)
    posts = [c for c in t.calls if c[0] == "POST"]
    assert [len(p[2]["form"]["ticketing_input_234"]) for p in posts] == [100, 50]
    assert len(res.retry_product_ids) == 150


def test_auth_error_propagates_for_the_login_prompt():
    class _Dead:
        def request(self, *a, **k):
            return PanelResponse(401, "{}")

    with pytest.raises(PlatformAuthError):
        flow.execute([_change("a", 1, 100)], _client(_Dead()))


def test_missing_variant_id_is_resolved_from_digikala():
    from types import SimpleNamespace

    from faraz_honar.update import reference_price_flow as flow

    state = SimpleNamespace(product_id="p1", product_name="Vase", variant_id=None, target_price=500)
    product = SimpleNamespace(name="Vase", platform_ref=lambda p: "https://www.digikala.com/product/dkp-1234/x")
    cands, skipped = flow.build_candidates([state], {"p1": product}, "digikala2", resolve_variant_id=lambda p: "v77")
    assert skipped == [] and cands[0].variant_id == "v77"

    def boom(p):
        raise RuntimeError("404")

    cands, skipped = flow.build_candidates([state], {"p1": product}, "digikala2", resolve_variant_id=boom)
    assert cands == [] and "could not be fetched" in skipped[0][1]


# -- whole-account "raise the reference price" scan ---------------------------------------


def _variant(product_id, variant_id, reference, sale, **extra):
    return {
        "id": variant_id, "product_id": product_id, "product_title": f"P{product_id}",
        "price_list": reference, "price_sale": sale, "active": True,
        "variant_selling_chanel": {"active_digikala": True}, **extra,
    }


def test_raise_plan_picks_only_products_with_reference_below_selling_price():
    from faraz_honar.update import reference_price_flow as flow

    items = [
        _variant(1, 11, 900, 1000),    # reference below the selling price -> raise to 1000
        _variant(2, 21, 1000, 1000),   # equal -> nothing
        _variant(3, 31, 1200, 1000),   # reference above the selling price -> nothing
        _variant(4, 41, 0, 1000),      # unreadable reference -> never guessed
        _variant(5, 51, 500, 1000, active=False),  # inactive variant -> ignored
    ]
    changes, skipped = flow.plan_reference_raise(items)
    assert [(c.candidate.dkp_product_id, c.min_allowed, c.requested_reference_price) for c in changes] == [(1, 900, 1000)]
    assert skipped == []


def test_raise_plan_skips_products_whose_variants_have_different_prices():
    from faraz_honar.update import reference_price_flow as flow

    items = [_variant(7, 71, 900, 1000), _variant(7, 72, 900, 1500), _variant(8, 81, 800, 1000), _variant(8, 82, 800, 1000)]
    changes, skipped = flow.plan_reference_raise(items)
    assert [c.candidate.dkp_product_id for c in changes] == [8]  # same-priced variants are fine
    assert len(skipped) == 1 and "DKP-7" in skipped[0][0]


def test_raise_plan_lists_the_biggest_gap_first():
    from faraz_honar.update import reference_price_flow as flow

    changes, _ = flow.plan_reference_raise([_variant(1, 11, 990, 1000), _variant(2, 21, 500, 1000)])
    assert [c.candidate.dkp_product_id for c in changes] == [2, 1]


def test_execute_files_all_tickets_before_waiting_for_any():
    from unittest.mock import MagicMock

    from faraz_honar.update import reference_price_flow as flow

    order: list[str] = []
    client = MagicMock()
    client.create_ticket.side_effect = lambda reqs: order.append("create") or len(order)
    client.wait_for_result.side_effect = lambda tid, **kw: order.append("wait") or ([], True)
    changes = [
        flow.PlannedChange(flow.Candidate(f"p{i}", f"P{i}", "v", 1000 + i, 500), 500, 100, 200) for i in range(120)
    ]
    flow.execute(changes, client)
    assert order == ["create", "create", "wait", "wait"]  # 120 items = 2 tickets, both filed first


# -- verdict handling: approved / pending / rejected ---------------------------------------


def _verdict(dkp, status, current=None, suggested=None, message=None):
    from faraz_honar.platforms.digikala.reference_price_tickets import TicketItemResult

    return TicketItemResult(dkp, status, current, suggested, message)


def test_classify_treats_approved_as_success_and_keeps_rejection_reasons():
    from faraz_honar.update import reference_price_flow as flow

    by_dkp = {i: flow.Candidate(f"p{i}", f"P{i}", "v", i, 1) for i in (1, 2, 3, 4, 5)}
    result = flow.FlowResult(
        items=[
            _verdict(1, "approved"),
            _verdict(2, "in_range"),
            _verdict(3, "pending"),
            _verdict(4, "rejected", message="too high"),
            _verdict(5, "weird", current=10, suggested=10),  # reference already equals the request
        ]
    )
    flow.classify(result, by_dkp)
    assert sorted(result.retry_product_ids) == ["p1", "p2", "p5"]
    assert [c.internal_id for c in result.pending] == ["p3"]
    assert [(c.internal_id, why) for c, why in result.rejected] == [("p4", "too high")]


def test_check_tickets_reads_verdicts_without_filing_anything():
    from unittest.mock import MagicMock

    from faraz_honar.update import reference_price_flow as flow

    client = MagicMock()
    client.get_ticket_items.side_effect = lambda tid: [_verdict(1, "approved")] if tid == 10 else [_verdict(2, "pending")]
    by_dkp = {1: flow.Candidate("p1", "P1", "", 1, 0), 2: flow.Candidate("p2", "P2", "", 2, 0)}
    result = flow.check_tickets([10, 11], client, by_dkp)
    assert result.retry_product_ids == ["p1"] and [c.internal_id for c in result.pending] == ["p2"]
    assert result.finished is False
    client.create_ticket.assert_not_called()


def test_ticket_store_remembers_adds_and_forgets(tmp_path):
    from faraz_honar.update import reference_ticket_store as store

    store.add(tmp_path, "digikala", [3, 1])
    store.add(tmp_path, "digikala", [1, 2])
    assert store.load(tmp_path, "digikala") == [1, 2, 3]
    store.save(tmp_path, "digikala", [])
    assert store.load(tmp_path, "digikala") == []