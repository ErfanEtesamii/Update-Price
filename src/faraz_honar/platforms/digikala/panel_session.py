"""A logged-in DigiKala seller-panel browser session, for the panel-internal API.

WHY A BROWSER. The ticketing API behind "ثبت درخواست پشتیبانی" (reference-price
changes) rejects the Open API bearer token (verified 2026-11-21) and only accepts
the panel's own login session. Logging in needs reCAPTCHA + an SMS OTP, which no
service can do - so a human logs in ONCE, in a real browser window, and this
module reuses that browser's profile afterwards.

HOW IT WORKS.
  - A dedicated Chrome user-data directory (`profile_dir`) holds the login.
  - `run_login_window()` opens that profile VISIBLY (a person logs in). It must run in
    an interactive desktop session - NOT inside a Windows service (session 0 cannot show
    windows). Use `python -m faraz_honar.platforms.digikala.panel_login`.
  - `request()` opens the same profile HEADLESS, loads the panel, and issues the API
    call with `fetch()` from inside the panel page. The panel's own JavaScript then
    refreshes the access token (its `refresh-token` flow) on its own, so none of that
    undocumented flow is reimplemented here.
  - A Chrome profile can be opened by one process at a time, so the browser is opened
    per job and `close()`d afterwards - never kept open in the background - which also
    lets the login helper run between jobs.

If the session is dead, `request()` raises PanelLoginRequired. The Telegram flow then calls
`login_with_otp()`: this server-side browser types the account's phone number into the panel
login page, DigiKala sends an SMS code, a person sends that code to the bot in Telegram, and
the browser types it in. Nobody needs access to this machine, and it works from any phone
or laptop. (No captcha challenge is handled or bypassed: if the login page ever shows one,
login fails with a diagnostic screenshot and a human must use the manual helper,
`panel_login.py`, on this machine.)

All Playwright calls run on ONE dedicated worker thread (Playwright's sync API is
bound to the thread that created it and cannot run inside asyncio's loop thread), so
every public method here is a plain blocking call; async code uses asyncio.to_thread.
Playwright is imported lazily: nothing else in the app needs it installed.
"""
from __future__ import annotations

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Sequence

from faraz_honar.core.exceptions import (
    ConfigurationError,
    PanelLoginError,
    PanelLoginRequired,
    PlatformAPIError,
)
from faraz_honar.platforms.digikala.reference_price_tickets import PanelResponse

logger = logging.getLogger(__name__)

PANEL_HOME_URL = "https://seller.digikala.com/pwa/"
# Unauthenticated visitors are sent to the login screen from the site root.
PANEL_ROOT_URL = "https://seller.digikala.com/"

# Login page element candidates, tried in order (first VISIBLE match wins). The real login
# page could not be inspected while logged in, so these are deliberately generic; if a
# future page change breaks them the failure carries a screenshot + element outline.
PHONE_INPUT_SELECTORS: tuple[str, ...] = (
    'form#dk-form-login input#username',  # verified: auth.digikala.com (Keycloak dk-seller realm)
    'input[type="tel"]',
    'input[inputmode="tel"]',
    'input[name*="mobile" i]',
    'input[name*="phone" i]',
    'input[name*="username" i]',
    'input[autocomplete="username"]',
    'input[inputmode="numeric"]',
    'input[type="text"]',
)
CODE_INPUT_SELECTORS: tuple[str, ...] = (
    'input[autocomplete="one-time-code"]',
    'input[name*="otp" i]',
    'input[name*="code" i]',
    'input[maxlength="1"]',
    'input[maxlength="4"]',
    'input[maxlength="5"]',
    'input[maxlength="6"]',
    'input[inputmode="numeric"]',
    'input[type="tel"]',
    'input[type="text"]',
)
# Button captions meaning "send / confirm" (Persian), used when Enter does not submit.
# Anchored on purpose: the code page also has "دریافت کد از طریق تماس تلفنی" (voice-call OTP),
# which must never be clicked by accident.
SUBMIT_BUTTON_PATTERN = re.compile(r"^\s*(ارسال کد|دریافت کد|ارسال|ورود|تایید|تأیید|تائید|ادامه)\s*$")
_PROFILE_CHECK_PATH = "/profile?mini=true"

_FETCH_JS = """
async ([method, path, body]) => {
  const response = await fetch('/api/v2' + path, {
    method,
    credentials: 'include',
    headers: {'Accept': 'application/json', 'Content-Type': 'application/json'},
    body: body === null ? undefined : JSON.stringify(body),
  });
  return {status: response.status, text: await response.text()};
}
"""


def _default_playwright_factory() -> Any:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise ConfigurationError(
            "Playwright is not installed. Run: pip install playwright (Chrome itself must be "
            "installed on this machine; or run `playwright install chromium` and set "
            "DIGIKALA_PANEL_BROWSER_CHANNEL to an empty value)."
        ) from exc
    return sync_playwright()


class PanelBrowserSession:
    def __init__(
        self,
        *,
        profile_dir: Path,
        channel: str | None = "chrome",
        home_url: str = PANEL_HOME_URL,
        page_timeout_ms: int = 60_000,
        playwright_factory: Callable[[], Any] = _default_playwright_factory,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self._profile_dir = Path(profile_dir)
        self._channel = channel or None
        self._home_url = home_url
        self._page_timeout_ms = page_timeout_ms
        self._playwright_factory = playwright_factory
        self._sleep = sleep
        self._monotonic = monotonic
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="panel-browser")
        self._pw: Any = None
        self._context: Any = None
        self._page: Any = None

    # -- public, blocking API ------------------------------------------------------
    def request(self, method: str, path: str, json_body: dict | None = None) -> PanelResponse:
        """One panel API call (`path` relative to /api/v2). Raises PanelLoginRequired
        when the session is not logged in."""
        return self._executor.submit(self._request, method, path, json_body).result()

    def is_logged_in(self) -> bool:
        try:
            self.request("GET", _PROFILE_CHECK_PATH)
            return True
        except PanelLoginRequired:
            return False

    def login_with_otp(
        self,
        phone: str,
        get_code: Callable[[], str],
        on_step: Callable[[str], None] | None = None,
        *,
        code_prompt_wait_seconds: float = 3.0,
        session_wait_seconds: float = 40.0,
    ) -> bool:
        """Logs in with the account's phone number + the SMS code `get_code()` returns
        (blocking until a person supplies it; it must raise PanelLoginError(stage="code")
        on cancel/timeout). Returns True on success, False if the session was already
        logged in (nothing done). Raises PanelLoginError otherwise, leaving the browser
        OPEN so `capture_diagnostics()` can show what the page looked like; always call
        `close()` afterwards. `on_step` receives "page", "phone", "code_requested",
        "code_entered", "done" as the login progresses."""
        return self._executor.submit(
            self._login_with_otp, phone, get_code, on_step, code_prompt_wait_seconds, session_wait_seconds
        ).result()

    def capture_diagnostics(self) -> tuple[bytes | None, str]:
        """(PNG screenshot, text outline of visible inputs/buttons) of the current page,
        for debugging a login the page layout of which was not recognized."""
        return self._executor.submit(self._capture_diagnostics).result()

    def close(self) -> None:
        """Releases the browser (and the profile lock). Safe to call repeatedly."""
        self._executor.submit(self._close).result()

    def run_login_window(self, *, timeout_seconds: float = 900.0, poll_seconds: float = 3.0) -> bool:
        """VISIBLE browser for a person to log in. Returns True once the panel reports a
        logged-in session (the window is then closed by us), False if the person closed
        the window or the timeout passed first. Needs an interactive desktop."""
        return self._executor.submit(self._run_login_window, timeout_seconds, poll_seconds).result()

    # -- worker-thread internals ------------------------------------------------------
    def _start(self, *, headless: bool, url: str | None = None) -> None:
        if self._context is not None:
            return
        self._profile_dir.mkdir(parents=True, exist_ok=True)
        self._pw = self._playwright_factory().start()
        kwargs: dict[str, Any] = {"headless": headless}
        if self._channel:
            kwargs["channel"] = self._channel
        if not headless:
            kwargs["no_viewport"] = True
        self._context = self._pw.chromium.launch_persistent_context(str(self._profile_dir), **kwargs)
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
        self._goto(url or self._home_url)

    def _goto(self, url: str) -> None:
        """Open a panel page. The seller panel keeps background connections open, so waiting
        for "networkidle" can time out on a perfectly working page (that happened on the server).
        Wait for the DOM, retry once on a timeout, then give the page a short chance to settle."""
        for attempt in (1, 2):
            try:
                self._page.goto(url, wait_until="domcontentloaded", timeout=self._page_timeout_ms)
                break
            except Exception:  # noqa: BLE001 - Playwright TimeoutError / network error
                if attempt == 2:
                    raise
                logger.warning("Panel page %s did not load in time; retrying once.", url)
        try:
            self._page.wait_for_load_state("networkidle", timeout=15_000)
        except Exception:  # noqa: BLE001 - settling is best-effort
            logger.debug("Panel page did not become network-idle; continuing.", exc_info=True)

    def _close(self) -> None:
        for closer in (
            lambda: self._context and self._context.close(),
            lambda: self._pw and self._pw.stop(),
        ):
            try:
                closer()
            except Exception:  # noqa: BLE001 - closing must never raise
                logger.debug("Ignoring error while closing the panel browser", exc_info=True)
        self._context = self._pw = self._page = None

    def _fetch(self, method: str, path: str, json_body: dict | None) -> PanelResponse:
        try:
            raw = self._page.evaluate(_FETCH_JS, [method, path, json_body])
        except Exception as exc:  # noqa: BLE001
            raise PlatformAPIError(
                f"DigiKala panel browser call failed ({method} {path}): {exc}", retryable=True
            ) from exc
        return PanelResponse(status=int(raw["status"]), text=str(raw["text"]))

    def _request(self, method: str, path: str, json_body: dict | None) -> PanelResponse:
        self._start(headless=True)
        response = self._fetch(method, path, json_body)
        if response.status in (401, 403):
            # The access token may simply have expired: loading the panel makes its own
            # code refresh the session. Only if that fails is a human login needed.
            self._goto(self._home_url)
            response = self._fetch(method, path, json_body)
            if response.status in (401, 403):
                raise PanelLoginRequired()
        return response

    # -- automated phone + SMS-code login --------------------------------------------
    def _visible_inputs(self, selectors: Sequence[str], *, exclude_value: str | None = None) -> list[Any]:
        found: list[Any] = []
        for selector in selectors:
            locator = self._page.locator(selector)
            try:
                count = locator.count()
            except Exception:  # noqa: BLE001 - page mid-navigation
                continue
            for index in range(count):
                item = locator.nth(index)
                try:
                    if not item.is_visible():
                        continue
                    if exclude_value is not None and item.input_value() == exclude_value:
                        continue
                except Exception:  # noqa: BLE001
                    continue
                found.append(item)
            if found:
                return found
        return found

    def _wait_for_inputs(
        self, selectors: Sequence[str], seconds: float, *, exclude_value: str | None = None
    ) -> list[Any]:
        deadline = self._monotonic() + seconds
        while True:
            found = self._visible_inputs(selectors, exclude_value=exclude_value)
            if found or self._monotonic() >= deadline:
                return found
            self._sleep(0.5)

    def _submit_current_step(self, field: Any) -> None:
        """Enter first (most login forms submit on it); a matching button as backup."""
        try:
            field.press("Enter")
        except Exception:  # noqa: BLE001
            pass
        self._sleep(1.0)
        try:
            button = self._page.get_by_role("button", name=SUBMIT_BUTTON_PATTERN).first
            if button.count() and button.is_visible() and button.is_enabled() and field.is_visible():
                button.click()
        except Exception:  # noqa: BLE001 - Enter already did the job (field gone) or no button
            pass

    def _click_confirm_button(self) -> None:
        """Press «تایید» if the page did not auto-submit after the last digit."""
        try:
            button = self._page.get_by_role("button", name=SUBMIT_BUTTON_PATTERN).first
            if button.count() and button.is_visible() and button.is_enabled():
                button.click()
        except Exception:  # noqa: BLE001 - the page already moved on
            pass

    def _has_session(self) -> bool:
        try:
            return self._fetch("GET", _PROFILE_CHECK_PATH, None).status == 200
        except PlatformAPIError:
            return False

    def _login_with_otp(
        self,
        phone: str,
        get_code: Callable[[], str],
        on_step: Callable[[str], None] | None,
        code_prompt_wait: float,
        session_wait: float,
    ) -> bool:
        def step(name: str) -> None:
            if on_step is not None:
                on_step(name)

        self._close()
        try:
            self._start(headless=True, url=PANEL_ROOT_URL)
        except Exception as exc:  # noqa: BLE001
            raise PanelLoginError(f"Could not open the DigiKala panel: {exc}", stage="page") from exc
        step("page")
        if self._has_session():
            return False

        phone_inputs = self._wait_for_inputs(PHONE_INPUT_SELECTORS, 20.0)
        if not phone_inputs:
            raise PanelLoginError("The phone-number field was not found on the login page.", stage="phone")
        phone_field = phone_inputs[0]
        try:
            phone_field.click()
            phone_field.fill(phone)
        except Exception as exc:  # noqa: BLE001
            raise PanelLoginError(f"Could not type the phone number: {exc}", stage="phone") from exc
        self._submit_current_step(phone_field)

        code_inputs = self._wait_for_inputs(CODE_INPUT_SELECTORS, 25.0, exclude_value=phone)
        if not code_inputs:
            raise PanelLoginError("The SMS-code field did not appear after sending the phone number.", stage="phone")
        step("code_requested")
        self._sleep(code_prompt_wait)

        code = get_code()  # blocks until a person sends the SMS code (raises on cancel/timeout)
        try:
            code_inputs = self._visible_inputs(CODE_INPUT_SELECTORS, exclude_value=phone) or code_inputs
            # Verified on auth.digikala.com: six single-digit boxes (only the first carries
            # autocomplete=one-time-code), so look for ALL maxlength=1 boxes, not just the match.
            single_digit_boxes = self._visible_inputs(('input[maxlength="1"]',))
            if len(single_digit_boxes) >= 2:  # one box per digit
                single_digit_boxes[0].click()
                self._page.keyboard.type(code, delay=80)
                self._sleep(1.0)
                self._click_confirm_button()
            else:
                code_inputs[0].click()
                code_inputs[0].fill(code)
                self._submit_current_step(code_inputs[0])
        except Exception as exc:  # noqa: BLE001
            raise PanelLoginError(f"Could not type the SMS code: {exc}", stage="code") from exc
        step("code_entered")

        deadline = self._monotonic() + session_wait
        while self._monotonic() < deadline:
            if self._has_session():
                step("done")
                return True
            self._sleep(1.0)
        raise PanelLoginError(
            "The panel did not accept the SMS code (wrong or expired code, or an unexpected page).",
            stage="code" if self._visible_inputs(CODE_INPUT_SELECTORS, exclude_value=phone) else "session",
        )

    _OUTLINE_JS = """
    () => {
      const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
      const inputs = [...document.querySelectorAll('input,textarea')].filter(vis).map(e =>
        `input type=${e.type} name=${e.name} placeholder=${e.placeholder} maxlength=${e.maxLength} ` +
        `inputmode=${e.inputMode} autocomplete=${e.autocomplete}`);
      const buttons = [...document.querySelectorAll('button,[role=button],a')].filter(vis)
        .map(e => (e.innerText || '').trim().slice(0, 40)).filter(Boolean).slice(0, 15);
      return location.href + '\n' + inputs.join('\n') + '\nBUTTONS: ' + buttons.join(' | ');
    }
    """

    def _capture_diagnostics(self) -> tuple[bytes | None, str]:
        if self._page is None:
            return None, "(browser not open)"
        try:
            png = self._page.screenshot(full_page=False)
        except Exception:  # noqa: BLE001
            png = None
        try:
            outline = str(self._page.evaluate(self._OUTLINE_JS))
        except Exception as exc:  # noqa: BLE001
            outline = f"(could not read the page: {exc})"
        return png, outline

    def _run_login_window(self, timeout_seconds: float, poll_seconds: float) -> bool:
        self._close()  # the profile may be open from a headless job
        self._start(headless=False)
        deadline = self._monotonic() + timeout_seconds
        try:
            while self._monotonic() < deadline:
                if self._page.is_closed():
                    return False
                try:
                    if self._fetch("GET", _PROFILE_CHECK_PATH, None).status == 200:
                        return True
                except PlatformAPIError:
                    pass  # mid-navigation (login redirects); try again
                self._sleep(poll_seconds)
            return False
        finally:
            self._close()

