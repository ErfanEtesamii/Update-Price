import time

from faraz_honar.update import reference_plan_store as store
from faraz_honar.update.reference_price_flow import Candidate, Plan, PlannedChange


def _plan():
    c = Candidate("p1", "Vase", "11", 1234, 1000)
    return Plan(
        needs_ticket=[PlannedChange(c, 1000, 400, 900)],
        direct_ok=[Candidate("p2", "Cup", "22", 5678, 500)],
        unplannable=[(Candidate("p3", "Bowl", "33", 9, 700), "boom")],
    )


def test_saved_plan_round_trips(tmp_path):
    store.save(tmp_path, "digikala", _plan(), [("p9", "no ref")], 3, 5, {"p1": "Vase"})
    plan, skipped, n_candidates, n_capped, names, saved_at = store.load(tmp_path, "digikala")
    assert plan.needs_ticket[0].candidate.dkp_product_id == 1234
    assert plan.needs_ticket[0].max_allowed == 900
    assert plan.direct_ok[0].name == "Cup" and plan.unplannable[0][1] == "boom"
    assert skipped == [("p9", "no ref")] and (n_candidates, n_capped, names) == (3, 5, {"p1": "Vase"})
    assert time.time() - saved_at < 5


def test_old_or_cleared_or_broken_plans_are_ignored(tmp_path):
    store.save(tmp_path, "digikala", _plan(), [], 1, 1, {})
    assert store.load(tmp_path, "digikala", max_age_seconds=-1) is None  # too old
    store.clear(tmp_path, "digikala")
    assert store.load(tmp_path, "digikala") is None
    path = tmp_path / "reference_plans" / "digikala.json"
    path.write_text("{not json", encoding="utf-8")
    assert store.load(tmp_path, "digikala") is None
