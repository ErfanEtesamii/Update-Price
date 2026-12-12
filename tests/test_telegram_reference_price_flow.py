import asyncio
import tempfile
from pathlib import Path
import functools
import inspect
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from faraz_honar.core.exceptions import PanelLoginError
from faraz_honar.platforms.digikala.reference_price_tickets import PanelResponse
from faraz_honar.telegram_bot import handlers
from faraz_honar.telegram_bot import reference_price_messages as msgs
from faraz_honar.telegram_bot.keyboards import (
    BTN_CANCEL,
    BTN_CONTINUE,
    BTN_REFERENCE_PRICE,
    platform_button_label,
)


def _async_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    wrapper.__signature__ = inspect.signature(fn)  # type: ignore[attr-defined]
    return wrapper


class _Session:
    """Stands in for PanelBrowserSession (it is also the ticket transport)."""

    def __init__(self, *, logged_in=True, login_error: PanelLoginError | None = None):
        self.logged_in, self.login_error = logged_in, login_error
        self.closed, self.calls, self.login_args = 0, [], None

    def is_logged_in(self):
        return self.logged_in

    def login_with_otp(self, phone, get_code, on_step=None):
        self.login_args = phone
        on_step and on_step("page")
        if self.login_error and self.login_error.stage in {"page", "phone"}:
            raise self.login_error
        on_step and on_step("code_requested")
        code = get_code()  # blocks until the "operator" answers
        assert code == "123456"
        on_step and on_step("code_entered")
        self.logged_in = True
        on_step and on_step("done")
        return True

    def capture_diagnostics(self):
        return b"png", "https://seller.digikala.com/\ninput type=tel"

    def close(self):
        self.closed += 1

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "POST":
            return PanelResponse(200, json.dumps({"data": {"request": {"id": 42}}}))
        return PanelResponse(200, json.dumps({"data": {"items": [{
            "status": "in_range", "product": {"id": 1234},
            "current_reference_price": 90, "suggested_reference_price": 100, "rejection_reason": None}]}}))


def _service():
    product = SimpleNamespace(
        internal_id="p1", name="Vase", platform_ref=lambda p: "https://www.digikala.com/product/dkp-1234/x"
    )
    state = SimpleNamespace(product_id="p1", product_name="Vase", variant_id="v9", target_price=500)
    return SimpleNamespace(
        available_platforms=["digikala", "snappshop_tehran"],
        state_repository=SimpleNamespace(list_capped_products=lambda platform: [state]),
        product_source=SimpleNamespace(fetch_products=lambda: [product]),
        platform_client=lambda name: SimpleNamespace(
            get_price_boundary=lambda v: (90, 110), resolve_variant_id=lambda p: "v9"
        ),
    )


def _bot():
    bot = MagicMock()
    sent = MagicMock()
    sent.edit_text = AsyncMock()
    bot.send_message = AsyncMock(return_value=sent)
    bot.send_photo = AsyncMock()
    return bot


def _ctx(session, *, dry_run=False, phone="09123456789", bot_data=None, user_data=None):
    data = bot_data if bot_data is not None else {}
    data.update(
        service=_service(),
        settings=SimpleNamespace(
            dry_run=dry_run, digikala_panel_phone=lambda p: phone,
            digikala_panel_profile_dir=lambda p: "x", digikala_panel_browser_channel="chrome",
            data_dir=Path(tempfile.mkdtemp()),
        ),
        panel_session_factory=lambda platform: session,
        job_manager=MagicMock(),
    )
    return SimpleNamespace(
        user_data=user_data if user_data is not None else {},
        application=SimpleNamespace(bot_data=data),
        bot=_bot(),
    )


def _update(text="x", user_id=5, chat_id=7):
    message = SimpleNamespace(text=text, chat=SimpleNamespace(id=chat_id), reply_text=AsyncMock())
    return SimpleNamespace(message=message, effective_user=SimpleNamespace(id=user_id))


def _texts(update):
    return "\n".join(str(c.args[0]) for c in update.message.reply_text.await_args_list)


def _bot_texts(ctx):
    return "\n".join(str(c.kwargs.get("text", "")) for c in ctx.bot.send_message.await_args_list)


async def _drain(ctx):
    tasks = ctx.application.bot_data.get("_background_tasks", set())
    await asyncio.gather(*list(tasks))


async def _start_job(ctx):
    upd = _update()
    await handlers._start_reference_flow(upd, ctx, "digikala")
    await handlers._route_reference_flow_message(_update(BTN_CONTINUE), ctx, BTN_CONTINUE)


async def _wait_for_code_prompt(ctx):
    for _ in range(200):
        if any(j.get("stage") == "awaiting_code" for j in handlers._reference_jobs(ctx).values()):
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the bot never asked for the SMS code")


# -- messages ---------------------------------------------------------------------------


def test_normalize_code_accepts_persian_digits_and_rejects_text():
    assert msgs.normalize_code("۱۲۳۴۵۶") == "123456"
    assert msgs.normalize_code(" 123 456 ") == "123456"
    assert msgs.normalize_code("سلام") is None
    assert msgs.normalize_code("12") is None


def test_mask_phone():
    assert msgs.mask_phone("09123456789") == "0912***6789"
    assert msgs.mask_phone("۰۹۱۲۳۴۵۶۷۸۹") == "0912***6789"


# -- flow -------------------------------------------------------------------------------


@_async_test
async def test_plan_message_lists_products_and_waits_for_continue():
    ctx, upd = _ctx(_Session()), _update()
    await handlers._start_reference_flow(upd, ctx, "digikala")
    shown = _texts(upd)
    assert "DKP-1234" in shown and "500" in shown and "کد پیامک" in shown
    assert handlers._REFERENCE_FLOW_KEY in ctx.user_data


@_async_test
async def test_already_logged_in_files_ticket_and_reprices(monkeypatch):
    session = _Session(logged_in=True)
    ctx = _ctx(session)
    run = AsyncMock()
    monkeypatch.setattr(handlers, "_execute_run", run)
    monkeypatch.setattr(handlers, "broadcast_message_with_retry", AsyncMock())
    ctx.application.bot_data["job_manager"].try_start.return_value = object()

    await _start_job(ctx)
    await _drain(ctx)

    posts = [c for c in session.calls if c[0] == "POST"]
    assert posts[0][1] == "/tickets/requests"
    assert posts[0][2]["form"]["ticketing_input_234"][0]["product_id"] == 1234
    assert run.await_args.kwargs["retry_product_ids"] == ["p1"]
    assert session.login_args is None  # no SMS login needed
    assert session.closed >= 1 and not handlers._reference_jobs(ctx)


@_async_test
async def test_sms_login_then_tickets_with_code_sent_by_another_chat(monkeypatch):
    session = _Session(logged_in=False)
    ctx = _ctx(session)
    monkeypatch.setattr(handlers, "_execute_run", AsyncMock())
    monkeypatch.setattr(handlers, "broadcast_message_with_retry", AsyncMock())
    ctx.application.bot_data["job_manager"].try_start.return_value = object()

    await _start_job(ctx)
    await _wait_for_code_prompt(ctx)
    assert "0912***6789" in _bot_texts(ctx)  # masked phone shown, never the full number

    # A DIFFERENT operator (own user_data/chat) - e.g. the owner of the SIM - sends the code.
    other = _ctx(session, bot_data=ctx.application.bot_data)
    typo = _update("سلام", user_id=9, chat_id=99)
    assert await handlers._route_reference_flow_message(typo, other, "سلام") is True
    assert "عدد" in _texts(typo)  # friendly hint, still waiting
    code_update = _update("۱۲۳۴۵۶", user_id=9, chat_id=99)
    assert await handlers._route_reference_flow_message(code_update, other, "۱۲۳۴۵۶") is True

    await _drain(ctx)
    assert session.login_args == "09123456789"
    assert [c for c in session.calls if c[0] == "POST"]
    card_texts = [c.args[0] for c in ctx.bot.send_message.return_value.edit_text.await_args_list]
    assert any("ورود به پنل انجام شد" in t for t in card_texts)  # progress card advanced


@_async_test
async def test_cancel_while_waiting_for_code_stops_everything(monkeypatch):
    session = _Session(logged_in=False)
    ctx = _ctx(session)
    monkeypatch.setattr(handlers, "broadcast_message_with_retry", AsyncMock())
    await _start_job(ctx)
    await _wait_for_code_prompt(ctx)

    cancel = _update(BTN_CANCEL)
    assert await handlers._route_reference_flow_message(cancel, ctx, BTN_CANCEL) is True
    await _drain(ctx)
    assert [c for c in session.calls if c[0] == "POST"] == []  # nothing filed
    assert "ناموفق" in _bot_texts(ctx)
    assert not handlers._reference_jobs(ctx)


@_async_test
async def test_login_page_not_recognized_sends_diagnostics():
    err = PanelLoginError("phone field not found", stage="phone")
    session = _Session(logged_in=False, login_error=err)
    ctx = _ctx(session)
    await _start_job(ctx)
    await _drain(ctx)
    ctx.bot.send_photo.assert_awaited()  # screenshot for fixing the selectors
    assert "input type=tel" in ctx.bot.send_photo.await_args.kwargs["caption"]
    assert [c for c in session.calls if c[0] == "POST"] == []


@_async_test
async def test_missing_phone_setting_is_explained():
    session = _Session(logged_in=False)
    ctx = _ctx(session, phone=None)
    await _start_job(ctx)
    await _drain(ctx)
    assert "DIGIKALA_ASLI_PANEL_PHONE" in _bot_texts(ctx)
    assert session.login_args is None


@_async_test
async def test_dry_run_files_nothing(monkeypatch):
    session = _Session(logged_in=True)
    ctx = _ctx(session, dry_run=True)
    monkeypatch.setattr(handlers, "broadcast_message_with_retry", AsyncMock())
    await _start_job(ctx)
    await _drain(ctx)
    assert [c for c in session.calls if c[0] == "POST"] == []


@_async_test
async def test_menu_routing_for_the_new_button_and_cancel(monkeypatch):
    ctx = _ctx(_Session())
    ctx.application.bot_data["settings"] = SimpleNamespace(
        dry_run=False, digikala_panel_phone=lambda p: None, telegram_chat_ids=[],
        data_dir=Path(tempfile.mkdtemp()),
    )
    monkeypatch.setattr(handlers, "_is_authorized", lambda update, settings: True)

    upd = _update(BTN_REFERENCE_PRICE)
    await handlers.menu_message_handler(upd, ctx)
    assert ctx.user_data[handlers._AWAITING_PLATFORM_FOR_KEY] == handlers._MODE_REFERENCE
    labels = {b.text for row in upd.message.reply_text.await_args.kwargs["reply_markup"].keyboard for b in row}
    assert platform_button_label("digikala") in labels
    assert platform_button_label("snappshop_tehran") not in labels  # only DigiKala accounts

    ctx.user_data[handlers._REFERENCE_FLOW_KEY] = {"platform": "digikala", "changes": []}
    await handlers.menu_message_handler(_update(BTN_CANCEL), ctx)
    assert handlers._REFERENCE_FLOW_KEY not in ctx.user_data


@_async_test
async def test_nothing_to_do_explains_why_a_capped_product_was_skipped():
    ctx, upd = _ctx(_Session()), _update()
    # the capped product has a sheet reference that is not a DKP link
    ctx.application.bot_data["service"].product_source = SimpleNamespace(
        fetch_products=lambda: [
            SimpleNamespace(internal_id="p1", name="Vase", platform_ref=lambda p: "some text")
        ]
    )
    await handlers._start_reference_flow(upd, ctx, "digikala")
    shown = _texts(upd)
    assert "Vase" in shown and "DKP" in shown  # product named, concrete reason shown
    assert handlers._REFERENCE_FLOW_KEY not in ctx.user_data


@_async_test
async def test_nothing_to_do_when_no_capped_rows_in_db():
    ctx, upd = _ctx(_Session()), _update()
    ctx.application.bot_data["service"].state_repository = SimpleNamespace(list_capped_products=lambda p: [])
    await handlers._start_reference_flow(upd, ctx, "digikala")
    assert "ثبت نشده" in _texts(upd)


def test_many_missing_variant_ids_preload_the_catalog_once_and_release_it():
    calls = []

    def state(i):
        return SimpleNamespace(product_id=f"p{i}", product_name=f"P{i}", variant_id=None, target_price=500)

    products = [
        SimpleNamespace(internal_id=f"p{i}", name=f"P{i}", platform_ref=lambda p, i=i: f"https://www.digikala.com/product/dkp-{1000 + i}/x")
        for i in range(40)
    ]
    client = SimpleNamespace(
        prepare_price_update=lambda n: calls.append(("prepare", n)),
        finish_price_update=lambda: calls.append(("finish",)),
        resolve_variant_id=lambda p: "v1",
        get_price_boundary=lambda v: (90, 110),
    )
    service = SimpleNamespace(
        state_repository=SimpleNamespace(list_capped_products=lambda platform: [state(i) for i in range(40)]),
        product_source=SimpleNamespace(fetch_products=lambda: products),
        platform_client=lambda name: client,
    )
    candidates, skipped, plan, n_capped, names = handlers._prepare_reference_plan(service, "digikala")
    assert calls == [("prepare", 40), ("finish",)]
    assert len(candidates) == 40 and not skipped and len(plan.needs_ticket) == 40


@_async_test
async def test_raise_button_scans_the_account_and_previews_before_anything_is_filed(monkeypatch):
    from faraz_honar.telegram_bot.keyboards import BTN_RAISE_REFERENCE

    items = [
        {"id": 11, "product_id": 1234, "product_title": "Vase", "price_list": 900, "price_sale": 1000,
         "active": True, "variant_selling_chanel": {"active_digikala": True}},
    ]
    session = _Session()
    ctx = _ctx(session)
    ctx.application.bot_data["service"].platform_client = lambda name: SimpleNamespace(list_variant_items=lambda: items)
    ctx.application.bot_data["settings"] = SimpleNamespace(dry_run=False, telegram_chat_ids=[])
    monkeypatch.setattr(handlers, "_is_authorized", lambda update, settings: True)

    await handlers.menu_message_handler(_update(BTN_RAISE_REFERENCE), ctx)
    assert ctx.user_data[handlers._AWAITING_PLATFORM_FOR_KEY] == handlers._MODE_RAISE

    upd = _update(platform_button_label("digikala"))
    await handlers.menu_message_handler(upd, ctx)
    await _drain(ctx)  # the scan runs in the background so other buttons stay usable
    shown = _texts(upd)
    assert "Vase" in shown and "900" in shown and "1,000" in shown
    assert ctx.user_data[handlers._REFERENCE_FLOW_KEY]["mode"] == "raise"
    assert session.calls == []  # preview only: no ticket yet


@_async_test
async def test_raise_job_files_tickets_but_never_reprices(monkeypatch):
    from faraz_honar.update import reference_price_flow as flow

    session = _Session(logged_in=True)
    ctx = _ctx(session)
    run = AsyncMock()
    monkeypatch.setattr(handlers, "_execute_run", run)
    broadcast = AsyncMock()
    monkeypatch.setattr(handlers, "broadcast_message_with_retry", broadcast)
    change = flow.PlannedChange(flow.Candidate("dkp-1234", "Vase", "11", 1234, 1000), 1000, 900, 1000)
    ctx.user_data[handlers._REFERENCE_FLOW_KEY] = {"platform": "digikala", "changes": [change], "mode": "raise", "user_id": 5}

    await handlers._route_reference_flow_message(_update(BTN_CONTINUE), ctx, BTN_CONTINUE)
    await _drain(ctx)

    assert [c for c in session.calls if c[0] == "POST"][0][2]["form"]["ticketing_input_234"][0]["new_reference_price"] == 1000
    run.assert_not_awaited()  # the selling price is already right
    assert "هم‌سطح‌سازی" in broadcast.await_args.kwargs["text"]
