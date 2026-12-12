from types import SimpleNamespace
from unittest.mock import MagicMock

from faraz_honar.platforms.digikala.client import DigikalaClient


def test_update_hooks_reuse_the_catalog_preload_and_release_it():
    client = DigikalaClient.__new__(DigikalaClient)
    client.prepare_price_check = MagicMock()
    client.finish_price_check = MagicMock()
    client.prepare_price_update(500)
    client.finish_price_update()
    client.prepare_price_check.assert_called_once()
    client.finish_price_check.assert_called_once()


def test_base_client_update_hooks_do_nothing():
    from faraz_honar.platforms.base import PlatformClient

    assert PlatformClient.prepare_price_update(None) is None
    assert PlatformClient.finish_price_update(None) is None


def test_small_update_runs_do_not_list_the_whole_catalog():
    client = DigikalaClient.__new__(DigikalaClient)
    client.prepare_price_check = MagicMock()
    client._catalog_by_dkp = {"stale": []}
    client.prepare_price_update(3)  # e.g. the products re-priced after a reference-price ticket
    client.prepare_price_check.assert_not_called()
    assert client._catalog_by_dkp is None


def test_catalog_page_retries_a_transient_failure_before_giving_up(monkeypatch):
    import faraz_honar.platforms.digikala.client as mod
    from faraz_honar.core.exceptions import PlatformAPIError

    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    client = object.__new__(mod.DigikalaClient)
    client.name = "digikala"
    calls = {"n": 0}

    class _Resp:
        status_code = 200

        def json(self):
            return {"data": {"items": [], "pager": {"total_pages": 1}}}

    def fake_request(*a, **k):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PlatformAPIError("Read timed out", retryable=True)
        return _Resp()

    client._request = fake_request
    client._raise_for_error_status = lambda r, context="": None
    assert client._get_catalog_page(1) == {"items": [], "pager": {"total_pages": 1}}
    assert calls["n"] == 3
