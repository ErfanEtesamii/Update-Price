import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from faraz_honar.core.exceptions import PanelLoginError, PanelLoginRequired
from faraz_honar.platforms.digikala.panel_session import PanelBrowserSession


class _Page:
    def __init__(self, script):
        self._script = script  # list of (status, text) replies, last one repeats
        self.gotos: list[str] = []
        self.evals: list[list] = []
        self.closed = False

    def goto(self, url, **kw):
        self.gotos.append(url)

    def evaluate(self, js, args):
        self.evals.append(args)
        reply = self._script.pop(0) if len(self._script) > 1 else self._script[0]
        return {"status": reply[0], "text": reply[1]}

    def is_closed(self):
        return self.closed


class _Context:
    def __init__(self, page):
        self.pages = [page]
        self.closed = False

    def close(self):
        self.closed = True


class _Chromium:
    def __init__(self, page, launches):
        self._page, self._launches = page, launches

    def launch_persistent_context(self, profile, **kw):
        self._launches.append((profile, kw))
        return _Context(self._page)


class _PW:
    def __init__(self, page, launches):
        self.chromium = _Chromium(page, launches)
        self.stopped = False

    def stop(self):
        self.stopped = True


def _session(tmp_path: Path, script, *, channel="chrome", **kw):
    page = _Page(script)
    launches: list = []

    class _Factory:
        def start(self):
            return _PW(page, launches)

    s = PanelBrowserSession(
        profile_dir=tmp_path / "prof",
        channel=channel,
        playwright_factory=lambda: _Factory(),
        sleep=lambda _s: None,
        **kw,
    )
    return s, page, launches


def test_request_runs_headless_fetch_in_the_panel_page(tmp_path):
    s, page, launches = _session(tmp_path, [(200, json.dumps({"ok": 1}))])
    r = s.request("POST", "/tickets/requests", {"a": 1})
    assert r.status == 200 and r.json() == {"ok": 1}
    assert page.evals[-1] == ["POST", "/tickets/requests", {"a": 1}]
    profile, kw = launches[0]
    assert profile.endswith("prof") and kw["headless"] is True and kw["channel"] == "chrome"
    assert page.gotos == ["https://seller.digikala.com/pwa/"]  # panel loaded once, session reused
    s.request("GET", "/x")
    assert len(launches) == 1
    s.close()


def test_expired_token_is_refreshed_by_reloading_the_panel(tmp_path):
    s, page, _ = _session(tmp_path, [(401, "{}"), (200, "{}")])
    assert s.request("GET", "/profile?mini=true").status == 200
    assert len(page.gotos) == 2  # initial load + the reload that lets the panel refresh itself
    s.close()


def test_dead_session_raises_login_required(tmp_path):
    s, _, _ = _session(tmp_path, [(401, "{}")])
    with pytest.raises(PanelLoginRequired):
        s.request("GET", "/x")
    assert s.is_logged_in() is False
    s.close()


def test_is_logged_in(tmp_path):
    s, _, _ = _session(tmp_path, [(200, "{}")])
    assert s.is_logged_in() is True
    s.close()


def test_login_window_succeeds_when_the_panel_accepts_the_session(tmp_path):
    s, page, launches = _session(tmp_path, [(401, "{}"), (401, "{}"), (200, "{}")])
    assert s.run_login_window(timeout_seconds=1000, poll_seconds=1) is True
    assert launches[0][1]["headless"] is False  # visible window
    assert s._context is None  # closed afterwards (profile released)


def test_login_window_closed_by_the_person(tmp_path):
    s, page, _ = _session(tmp_path, [(401, "{}")])
    page.closed = True
    assert s.run_login_window(timeout_seconds=1000, poll_seconds=1) is False


def test_login_window_times_out(tmp_path):
    t = {"now": 0.0}
    s, _, _ = _session(
        tmp_path,
        [(401, "{}")],
        monotonic=lambda: t.__setitem__("now", t["now"] + 400) or t["now"],
    )
    assert s.run_login_window(timeout_seconds=900, poll_seconds=1) is False


def test_empty_channel_uses_bundled_chromium(tmp_path):
    s, _, launches = _session(tmp_path, [(200, "{}")], channel="")
    s.request("GET", "/x")
    assert "channel" not in launches[0][1]
    s.close()


# -- automated phone + SMS-code login ------------------------------------------------------


class _El:
    def __init__(self, page, kind, maxlength=None):
        self.page, self.kind, self.maxlength, self.value = page, kind, maxlength, ""

    def is_visible(self):
        return True

    def input_value(self):
        return self.value

    def fill(self, v):
        self.value = v
        self.page.filled.append((self.kind, v))

    def click(self):
        pass

    def press(self, key):
        self.page.pressed.append((self.kind, key))
        if key == "Enter":
            self.page.advance(self.kind)

    def get_attribute(self, name):
        return self.maxlength if name == "maxlength" else None

    def count(self):
        return 1

    @property
    def first(self):
        return self

    def is_enabled(self):
        return True


class _Loc:
    def __init__(self, items):
        self.items = items

    def count(self):
        return len(self.items)

    def nth(self, i):
        return self.items[i]


class _NoButton:
    first = SimpleNamespace(count=lambda: 0)


class _KB:
    def __init__(self, page):
        self.page = page

    def type(self, text, delay=0):
        self.page.typed.append(text)
        self.page.advance("digits")


class _LoginPage:
    """state 0: phone form, 1: code form, 2: logged in. Selector keys mirror the real lists."""

    def __init__(self, *, boxes=False, accept_code="123456", phone_form=True):
        self.state = 0 if phone_form else 9
        self.filled, self.pressed, self.typed, self.gotos = [], [], [], []
        self.boxes, self.accept_code = boxes, accept_code
        self.phone_el = _El(self, "phone")
        self.code_el = _El(self, "code")
        self.digit_els = [_El(self, "digit", "1") for _ in range(6)]
        self.keyboard = _KB(self)

    def advance(self, kind):
        if kind == "phone" and self.state == 0:
            self.state = 1
        elif kind == "code" and self.state == 1:
            self.state = 2 if self.code_el.value == self.accept_code else 1
        elif kind == "digits" and self.state == 1:
            self.state = 2 if self.typed[-1] == self.accept_code else 1

    def goto(self, url, **kw):
        self.gotos.append(url)

    def locator(self, selector):
        if self.state == 0 and selector == 'input[type="tel"]':
            return _Loc([self.phone_el])
        if self.state == 1:
            if self.boxes and selector == 'input[maxlength="1"]':
                return _Loc(self.digit_els)
            if self.boxes and selector == 'input[autocomplete="one-time-code"]':
                return _Loc(self.digit_els[:1])  # real page: only the first box has it
            if not self.boxes and selector == 'input[autocomplete="one-time-code"]':
                return _Loc([self.code_el])
        return _Loc([])

    def get_by_role(self, role, name=None):
        return _NoButton()

    def evaluate(self, js, args=None):
        if args is None:
            return "https://seller.digikala.com/\ninput type=tel\nBUTTONS: ورود"
        return {"status": 200 if self.state == 2 else 401, "text": "{}"}

    def screenshot(self, **kw):
        return b"PNG"

    def is_closed(self):
        return False


def _login_session(tmp_path, page):
    launches: list = []

    class _Factory:
        def start(self):
            return SimpleNamespace(
                chromium=SimpleNamespace(
                    launch_persistent_context=lambda profile, **kw: launches.append(kw)
                    or SimpleNamespace(pages=[page], close=lambda: None)
                ),
                stop=lambda: None,
            )

    clock = {"t": 0.0}

    def tick(_s=0.0):
        clock["t"] += 1.0

    s = PanelBrowserSession(
        profile_dir=tmp_path / "prof",
        playwright_factory=lambda: _Factory(),
        sleep=tick,
        monotonic=lambda: clock["t"],
    )
    return s, launches


def test_login_with_otp_types_phone_then_code_and_reports_steps(tmp_path):
    page = _LoginPage()
    s, launches = _login_session(tmp_path, page)
    steps: list[str] = []
    assert s.login_with_otp("09121234567", lambda: "123456", steps.append) is True
    assert ("phone", "09121234567") in page.filled and ("code", "123456") in page.filled
    assert steps == ["page", "code_requested", "code_entered", "done"]
    assert page.gotos == ["https://seller.digikala.com/"]  # starts from the site root
    assert launches[0]["headless"] is True  # server-side: no window


def test_login_with_one_box_per_digit(tmp_path):
    page = _LoginPage(boxes=True)
    s, _ = _login_session(tmp_path, page)
    assert s.login_with_otp("0912", lambda: "123456") is True
    assert page.typed == ["123456"]


def test_login_wrong_code_fails_with_code_stage(tmp_path):
    page = _LoginPage(accept_code="999999")
    s, _ = _login_session(tmp_path, page)
    with pytest.raises(PanelLoginError) as err:
        s.login_with_otp("0912", lambda: "123456", session_wait_seconds=3)
    assert err.value.stage == "code"
    png, outline = s.capture_diagnostics()  # browser stays open for diagnostics
    assert png == b"PNG" and "input type=tel" in outline


def test_login_without_a_recognizable_phone_field(tmp_path):
    page = _LoginPage(phone_form=False)
    s, _ = _login_session(tmp_path, page)
    with pytest.raises(PanelLoginError) as err:
        s.login_with_otp("0912", lambda: "1")
    assert err.value.stage == "phone"


def test_login_noop_when_already_logged_in(tmp_path):
    page = _LoginPage()
    page.state = 2
    s, _ = _login_session(tmp_path, page)
    assert s.login_with_otp("0912", lambda: pytest.fail("no code needed")) is False


def test_code_callback_can_abort_the_login(tmp_path):
    page = _LoginPage()
    s, _ = _login_session(tmp_path, page)

    def cancelled():
        raise PanelLoginError("cancelled", stage="code")

    with pytest.raises(PanelLoginError):
        s.login_with_otp("0912", cancelled)
    assert ("code", "123456") not in page.filled


def test_panel_page_load_retries_once_and_does_not_wait_for_network_idle_forever():
    from faraz_honar.platforms.digikala.panel_session import PanelBrowserSession

    class Page:
        def __init__(self):
            self.gotos = []
            self.idle_calls = 0

        def goto(self, url, **kw):
            self.gotos.append((url, kw["wait_until"]))
            if len(self.gotos) == 1:
                raise TimeoutError("slow")

        def wait_for_load_state(self, state, **kw):
            self.idle_calls += 1
            raise TimeoutError("never idle")  # a busy panel must not fail the load

    session = object.__new__(PanelBrowserSession)
    session._page = Page()
    session._page_timeout_ms = 1000
    session._goto("https://seller.digikala.com/pwa/")
    assert session._page.gotos == [("https://seller.digikala.com/pwa/", "domcontentloaded")] * 2
    assert session._page.idle_calls == 1
