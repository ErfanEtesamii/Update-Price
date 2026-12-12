import pytest
import requests

from faraz_honar.sheets.google_sheets import with_retries


def _flaky(failures, exc):
    calls = {"n": 0}

    def action():
        calls["n"] += 1
        if calls["n"] <= failures:
            raise exc
        return "ok"

    return action, calls


def test_recovers_from_a_short_dns_outage():
    action, calls = _flaky(2, requests.exceptions.ConnectionError("getaddrinfo failed"))
    waits: list[float] = []
    assert with_retries(action, what="x", sleep=waits.append) == "ok"
    assert calls["n"] == 3 and waits == [3.0, 8.0]


def test_gives_up_after_the_last_wait_and_reraises():
    action, calls = _flaky(99, requests.exceptions.ConnectionError("down"))
    with pytest.raises(requests.exceptions.ConnectionError):
        with_retries(action, what="x", sleep=lambda s: None)
    assert calls["n"] == 4


def test_config_errors_are_not_retried():
    action, calls = _flaky(99, ValueError("bad gid"))
    with pytest.raises(ValueError):
        with_retries(action, what="x", sleep=lambda s: None)
    assert calls["n"] == 1


def test_http_429_and_5xx_are_retried_but_403_is_not():
    class Api(Exception):
        def __init__(self, code):
            self.response = type("R", (), {"status_code": code})()

    for code, expected_calls in ((429, 2), (503, 2), (403, 1)):
        action, calls = _flaky(1, Api(code))
        try:
            with_retries(action, what="x", sleep=lambda s: None)
        except Api:
            pass
        assert calls["n"] == expected_calls, code
