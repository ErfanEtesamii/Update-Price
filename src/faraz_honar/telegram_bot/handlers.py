"""Telegram command/message handlers — the persistent control-panel UI.

Handlers pull the PriceUpdateService, Settings, and PlatformJobManager out of
`context.application.bot_data` (set up in telegram_bot.bot.build_application)
rather than closing over globals, which keeps this module independently
testable and avoids any hidden state.

This module is UI plumbing only: it never computes a price, decides a retry,
or talks to DigiKala directly. All of that stays in update.service /
core.pricing / platforms.digikala — handlers only call PriceUpdateService.run()
(with observer hooks for live reporting) and format the results via
telegram_bot.reporting.
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from datetime import UTC, datetime
from pathlib import Path

from telegram import Update
from telegram.ext import ContextTypes

from faraz_honar.config import Settings
from faraz_honar.core import activity
from faraz_honar.core.models import Product, RunSummary, UpdateResult
from faraz_honar.platform_names import PLATFORM_DISPLAY_NAMES
from faraz_honar.reporting.status_matrix import build_status_matrix
from faraz_honar.reporting.xlsx_export import export_status_matrix_xlsx
from faraz_honar.telegram_bot import auto_process
from faraz_honar.telegram_bot.auth import build_allowed_ids, is_allowed
from faraz_honar.telegram_bot.keyboards import (
    BTN_ALL_PLATFORMS,
    BTN_AUTO_STATUS,
    BTN_BACK,
    BTN_CHECK_PRICES,
    BTN_CANCEL,
    BTN_CLEAR_DATABASE,
    BTN_CONFIRM_NO,
    BTN_CONFIRM_YES,
    BTN_CONTINUE,
    BTN_LAST_STATUS,
    BTN_RAISE_REFERENCE,
    BTN_REFERENCE_PRICE,
    BTN_SELECT_PLATFORM,
    BTN_NETWORK_STATUS,
    BTN_SECTION_AUTO,
    BTN_SECTION_MANUAL,
    BTN_SECTION_PRICE,
    BTN_TICKET_STATUS,
    BTN_SECTION_REFERENCE,
    BTN_SECTION_TOOLS,
    BTN_REFERENCE_STATUS,
    BTN_STATUS,
    BTN_STOP,
    build_auto_keyboard,
    build_confirm_keyboard,
    build_manual_section_keyboard,
    build_cancel_only_keyboard,
    build_continue_keyboard,
    build_continue_keyboard_cancel_only,
    build_main_menu_keyboard,
    build_price_section_keyboard,
    build_reference_section_keyboard,
    build_tools_section_keyboard,
    build_platform_submenu_keyboard,
    platform_button_label,
    platform_display_name,
    platform_from_button_label,
)
from faraz_honar.telegram_bot.reporting import (
    format_all_platforms_already_running_message,
    format_apply_checked_busy_message,
    format_apply_checked_confirmation,
    format_apply_checked_declined_message,
    format_apply_checked_scope_note,
    format_all_platforms_busy_message,
    format_all_platforms_finished_message,
    format_all_platforms_started_message,
    format_all_platforms_stopped_message,
    format_change_notice,
    format_clear_database_blocked_message,
    format_clear_database_cancelled_message,
    format_clear_database_confirmation,
    format_clear_database_result_message,
    format_dry_run_banner,
    format_final_digikala_report,
    format_hourly_recheck_report,
    format_no_active_run_message,
    format_price_check_all_busy_message,
    format_price_check_already_running_message,
    format_price_check_nothing_to_check_message,
    format_price_check_report,
    format_price_check_started_message,
    format_parallel_run_confirmation,
    format_parallel_run_declined_message,
    format_retry_failed_confirmation,
    format_retry_failed_scope_note,
    format_retry_nothing_left_message,
    format_status_message,
    format_stop_cancelled_message,
    format_stop_confirmation,
    format_stop_requested_message,
    format_stopped_message,
    to_jalali_date,
)
from faraz_honar.telegram_bot.sending import (
    broadcast_long_message_with_retry,
    broadcast_message_with_retry,
)
from faraz_honar.telegram_bot.state import AllPlatformsBatch, JobProgress, PlatformJobManager
from faraz_honar.update.price_check import CheckSelection, CheckStatus, PlatformCheckResult, PriceCheckEntry
from faraz_honar.update.service import (
    PlatformBacklog,
    PriceUpdateService,
    ResumeInfo,
    compute_platform_backlog,
)

logger = logging.getLogger(__name__)

_UNAUTHORIZED_TEXT = "You are not authorized to use this bot."
_MAIN_MENU_TEXT = "🤖 Faraz Honar"

# "📦 انتخاب پلتفرم" (start a run) leads to a platform-name submenu, so we
# need to remember that a person is in the middle of picking a platform to
# run before they tap a platform name. Stored per-chat in context.user_data
# and popped as soon as the platform choice arrives. "📊 آخرین وضعیت" (show
# last status) no longer goes through this submenu at all -- the price-status
# Excel report always covers every platform at once, so there's nothing left
# to pick (see _handle_last_status).
_AWAITING_PLATFORM_FOR_KEY = "awaiting_platform_for"
_MODE_RUN = "run"
_MODE_REFERENCE = "reference_price"
_MODE_RAISE = "raise_reference"
_MODE_TICKETS = "ticket_status"
_MODE_CHECK = "check_prices"
_MODE_AUTO = "auto_process"

# DigiKala reference-price flow state (per chat, in context.user_data): set when the
# person picked an account and saw the plan, cleared on continue/cancel/anything else.
_REFERENCE_FLOW_KEY = "reference_price_flow"

# A بله/خیر confirmation currently awaiting the person's reply, stored per-chat
# in context.user_data so the plain-text "✅ بله"/"❌ خیر" buttons (shared by
# both warnings below) know which question they're answering. Popped as soon
# as an answer (or anything else) arrives — see menu_message_handler.
_PENDING_CONFIRMATION_KEY = "pending_confirmation"
_CONFIRM_PARALLEL_RUN = "parallel_run"
_CONFIRM_STOP = "stop"
_CONFIRM_RETRY_FAILED = "retry_failed_only"
_CONFIRM_CLEAR_DATABASE = "clear_database"
# Asked right after a price-check report that lists unchanged products: "should
# I apply the price change on these?" The (platform -> product ids) the check
# found unchanged are kept in the pending dict itself -- unlike the retry
# question they cannot be recomputed later, they are exactly what THIS check saw.
_CONFIRM_APPLY_CHECKED = "apply_checked"

# The retry question covers two groups, computed from the CURRENT sheet plus
# the latest recorded state of every product (not from any single past run —
# a partial/retry run would otherwise hide everything it didn't touch):
#   - "ناموفق": latest outcome is any FAILED_* status or CAPPED_12PCT (a capped
#     product's applied price is still short of the target; the hourly recheck
#     also picks it up, but the operator can retry it immediately from here).
#   - "بررسی‌نشده": eligible on this platform but has no recorded outcome yet.
# See update.service.compute_platform_backlog.


def _load_platform_backlog(service: PriceUpdateService, platform: str) -> PlatformBacklog:
    """Blocking (may hit the Google Sheets API) — call via asyncio.to_thread."""
    products = service.product_source.fetch_products()
    states = service.state_repository.list_all_product_states()
    return compute_platform_backlog(products, states, platform)


def _service(context: ContextTypes.DEFAULT_TYPE) -> PriceUpdateService:
    return context.application.bot_data["service"]


def _settings(context: ContextTypes.DEFAULT_TYPE) -> Settings:
    return context.application.bot_data["settings"]


def _job_manager(context: ContextTypes.DEFAULT_TYPE) -> PlatformJobManager:
    return context.application.bot_data["job_manager"]


def _report_recipients(settings: Settings, *, fallback_chat_id: int) -> list[int]:
    """Who a report-type message (start banner, DRY_RUN banner, final
    report, stopped-by-user message) goes to — regardless of which team
    member's chat triggered the run. Precedence: TELEGRAM_CHAT_IDS, else the
    numbered TELEGRAM_CHAT_ID_N slots, else `fallback_chat_id` (the
    triggering chat) — TELEGRAM_ALLOWED_USER_IDS is an authorization list,
    not a report-recipient list, so it plays no part here; with neither of
    the first two configured, a manual run reports back only to whoever
    triggered it, exactly as before either setting existed.

    The unexpected-error notice is the one exception: it goes to
    ADMIN_CHAT_ID alone when one is configured (see _execute_run), and only
    falls back to this list when ADMIN_CHAT_ID is blank.
    """
    configured = settings.telegram_chat_ids_set or settings.numbered_chat_ids_set
    return list(configured) if configured else [fallback_chat_id]


def _change_notice_recipients(settings: Settings, *, chat_id: int, user_id: int | None) -> list[int]:
    """Who gets the "who started what" heads-up: the usual report recipients
    plus every numbered chat (TELEGRAM_CHAT_ID_1..10), minus the requester
    themself. Empty when no numbered chats are configured, so with none set
    no extra message is ever sent (behavior identical to before).
    """
    numbered = settings.numbered_chat_ids_set
    if not numbered:
        return []
    recipients = set(_report_recipients(settings, fallback_chat_id=chat_id)) | numbered
    recipients.discard(chat_id)
    if user_id is not None:
        recipients.discard(user_id)
    return sorted(recipients)


def _is_authorized(update: Update, settings: Settings) -> bool:
    user = update.effective_user
    user_id = user.id if user else None
    allowed = build_allowed_ids(
        settings.telegram_allowed_user_ids_set, settings.numbered_chat_ids_set
    )
    return is_allowed(user_id, allowed)


# -- Entry points --------------------------------------------------------------


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None:
        return

    settings = _settings(context)
    if not _is_authorized(update, settings):
        await message.reply_text(_UNAUTHORIZED_TEXT)
        logger.warning("Unauthorized /start attempt from user_id=%s", update.effective_user)
        return

    await message.reply_text(_MAIN_MENU_TEXT, reply_markup=build_main_menu_keyboard())


async def menu_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Routes every plain-text message (the persistent reply-keyboard button
    presses) — this is what lets the bot work as a standing control panel
    instead of a one-shot /start command (spec section 1 and 11).
    """
    message = update.message
    if message is None or message.text is None:
        return

    settings = _settings(context)
    if not _is_authorized(update, settings):
        await message.reply_text(_UNAUTHORIZED_TEXT)
        logger.warning("Unauthorized message from user_id=%s", update.effective_user)
        return

    text = message.text.strip()
    service = _service(context)

    if await _route_reference_flow_message(update, context, text):
        return

    if _PENDING_CONFIRMATION_KEY in context.user_data:
        if text == BTN_CONFIRM_YES:
            await _resolve_pending_confirmation(update, context, confirmed=True)
            return
        if text == BTN_CONFIRM_NO:
            await _resolve_pending_confirmation(update, context, confirmed=False)
            return
        # Any other message abandons the pending confirmation instead of
        # leaving the person stuck unable to use the rest of the menu.
        context.user_data.pop(_PENDING_CONFIRMATION_KEY, None)

    if text == BTN_SECTION_AUTO:
        context.user_data[_AWAITING_PLATFORM_FOR_KEY] = _MODE_AUTO
        await message.reply_text(
            "🤖 فرایند اتوماتیک\n"
            "یک پلتفرم را بزنید؛ ربات خودش این مراحل را انجام می‌دهد:\n"
            "۱) چک قیمت شیت با پلتفرم  ۲) تغییر قیمت مغایرها\n"
            "۳) ثبت تیکت (دیجی‌کالا) و انتظار ۱۰ دقیقه‌ای  ۴) چک نهایی و گزارش",
            reply_markup=build_auto_keyboard(_ordered_platforms(service.available_platforms)),
        )
        return

    if text == BTN_AUTO_STATUS:
        await message.reply_text(
            auto_process.format_status(context),
            reply_markup=build_auto_keyboard(_ordered_platforms(service.available_platforms)),
        )
        return

    sections = {
        BTN_SECTION_MANUAL: ("🖐 فرایند دستی", build_manual_section_keyboard),
        BTN_SECTION_PRICE: ("💰 تغییر قیمت", build_price_section_keyboard),
        BTN_SECTION_REFERENCE: ("📝 قیمت مرجع", build_reference_section_keyboard),
        BTN_SECTION_TOOLS: ("🛠 گزارش و ابزارها", build_tools_section_keyboard),
    }
    if text in sections:
        context.user_data.pop(_AWAITING_PLATFORM_FOR_KEY, None)
        title, build = sections[text]
        await message.reply_text(title, reply_markup=build())
        return

    if text == BTN_SELECT_PLATFORM:
        context.user_data[_AWAITING_PLATFORM_FOR_KEY] = _MODE_RUN
        await message.reply_text(
            "🛒 یک پلتفرم را انتخاب کنید:",
            reply_markup=build_platform_submenu_keyboard(service.available_platforms),
        )
        return

    if text == BTN_REFERENCE_PRICE:
        digikala_platforms = [p for p in service.available_platforms if p.startswith("digikala")]
        if not digikala_platforms:
            await message.reply_text("حساب دیجی‌کالا تعریف نشده است.", reply_markup=build_main_menu_keyboard())
            return
        context.user_data[_AWAITING_PLATFORM_FOR_KEY] = _MODE_REFERENCE
        await message.reply_text(
            "🔴 کدام حساب دیجی‌کالا؟",
            reply_markup=build_platform_submenu_keyboard(digikala_platforms),
        )
        return

    if text == BTN_TICKET_STATUS:
        digikala_platforms = [p for p in service.available_platforms if p.startswith("digikala")]
        if not digikala_platforms:
            await message.reply_text("حساب دیجی‌کالا تعریف نشده است.", reply_markup=build_main_menu_keyboard())
            return
        context.user_data[_AWAITING_PLATFORM_FOR_KEY] = _MODE_TICKETS
        await message.reply_text(
            "🎫 نتیجه‌ی تیکت‌های کدام حساب دیجی‌کالا؟",
            reply_markup=build_platform_submenu_keyboard(digikala_platforms),
        )
        return

    if text == BTN_RAISE_REFERENCE:
        digikala_platforms = [p for p in service.available_platforms if p.startswith("digikala")]
        if not digikala_platforms:
            await message.reply_text("حساب دیجی‌کالا تعریف نشده است.", reply_markup=build_main_menu_keyboard())
            return
        context.user_data[_AWAITING_PLATFORM_FOR_KEY] = _MODE_RAISE
        await message.reply_text(
            "🔴 کدام حساب دیجی‌کالا؟",
            reply_markup=build_platform_submenu_keyboard(digikala_platforms),
        )
        return

    if text == BTN_LAST_STATUS:
        await _handle_last_status(update, context)
        return

    if text == BTN_CHECK_PRICES:
        context.user_data[_AWAITING_PLATFORM_FOR_KEY] = _MODE_CHECK
        await message.reply_text(
            "🔍 چک قیمت کدام پلتفرم؟",
            reply_markup=build_platform_submenu_keyboard(service.available_platforms),
        )
        return

    if text == BTN_BACK:
        context.user_data.pop(_AWAITING_PLATFORM_FOR_KEY, None)
        await message.reply_text(_MAIN_MENU_TEXT, reply_markup=build_main_menu_keyboard())
        return

    if text == BTN_STATUS:
        await _handle_status(update, context)
        return

    if text == BTN_REFERENCE_STATUS:
        _spawn(context, _live_card(update, context, _render_reference_status, build_reference_section_keyboard()))
        return

    if text == BTN_NETWORK_STATUS:
        _spawn(context, _live_card(update, context, _render_network_status, build_tools_section_keyboard()))
        return

    if text == BTN_STOP:
        await _handle_stop(update, context)
        return

    if text == BTN_CLEAR_DATABASE:
        await _handle_clear_database(update, context)
        return

    if text == BTN_ALL_PLATFORMS:
        awaiting_mode = context.user_data.get(_AWAITING_PLATFORM_FOR_KEY)
        if awaiting_mode == _MODE_AUTO:
            await _start_auto_process(update, context, _ordered_platforms(service.available_platforms))
            return
        context.user_data.pop(_AWAITING_PLATFORM_FOR_KEY, None)
        if awaiting_mode == _MODE_CHECK:
            await _handle_check_prices(update, context)
            return
        user = update.effective_user
        await _start_all_platforms_run(update, context, user_id=user.id if user else None)
        return

    platform = platform_from_button_label(text)
    if platform is not None and context.user_data.get(_AWAITING_PLATFORM_FOR_KEY) == _MODE_AUTO:
        if platform in service.available_platforms:
            await _start_auto_process(update, context, [platform])
        else:
            await message.reply_text(_MAIN_MENU_TEXT, reply_markup=build_main_menu_keyboard())
        return

    if platform is not None and context.user_data.get(_AWAITING_PLATFORM_FOR_KEY) == _MODE_CHECK:
        context.user_data.pop(_AWAITING_PLATFORM_FOR_KEY, None)
        if platform in service.available_platforms:
            await _handle_check_prices(update, context, only_platform=platform)
        else:
            await message.reply_text(_MAIN_MENU_TEXT, reply_markup=build_main_menu_keyboard())
        return

    if platform is not None and context.user_data.get(_AWAITING_PLATFORM_FOR_KEY) == _MODE_REFERENCE:
        context.user_data.pop(_AWAITING_PLATFORM_FOR_KEY, None)
        if platform in service.available_platforms and platform.startswith("digikala"):
            _spawn(context, _start_reference_flow(update, context, platform))
        else:
            await message.reply_text(_MAIN_MENU_TEXT, reply_markup=build_main_menu_keyboard())
        return

    if platform is not None and context.user_data.get(_AWAITING_PLATFORM_FOR_KEY) == _MODE_TICKETS:
        context.user_data.pop(_AWAITING_PLATFORM_FOR_KEY, None)
        if platform in service.available_platforms and platform.startswith("digikala"):
            _spawn(context, _start_ticket_check(update, context, platform))
        else:
            await message.reply_text(_MAIN_MENU_TEXT, reply_markup=build_main_menu_keyboard())
        return

    if platform is not None and context.user_data.get(_AWAITING_PLATFORM_FOR_KEY) == _MODE_RAISE:
        context.user_data.pop(_AWAITING_PLATFORM_FOR_KEY, None)
        if platform in service.available_platforms and platform.startswith("digikala"):
            _spawn(context, _start_raise_flow(update, context, platform))
        else:
            await message.reply_text(_MAIN_MENU_TEXT, reply_markup=build_main_menu_keyboard())
        return

    if platform is not None:
        context.user_data.pop(_AWAITING_PLATFORM_FOR_KEY, None)
        user = update.effective_user
        await _start_platform_run(update, context, platform, user_id=user.id if user else None)
        return

    # Unrecognized text: never dead-end the user — just show the persistent
    # menu again instead of requiring /start.
    await message.reply_text(_MAIN_MENU_TEXT, reply_markup=build_main_menu_keyboard())


async def _start_auto_process(
    update: Update, context: ContextTypes.DEFAULT_TYPE, platforms: list[str]
) -> None:
    message = update.message
    if message is None or not platforms:
        return
    user = update.effective_user
    refused = await auto_process.start_auto(
        context, message.chat.id, platforms, user.id if user else None
    )
    if refused:
        names = "، ".join(platform_button_label(p) for p in refused)
        await message.reply_text(
            f"⏳ فرایند اتوماتیک این پلتفرم همین الان در حال اجراست: {names}\n"
            "برای دیدن وضعیت «🔄 بررسی وضعیت» را بزنید."
        )
    if len(refused) < len(platforms):
        await message.reply_text("▶️ فرایند اتوماتیک شروع شد؛ پیشرفت را در کارت زیر می‌بینید.")


async def hourly_recheck_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Spec section 8: re-attempt 12%-capped products every hour and report
    via Telegram again if anything changed. Unchanged report format/content
    from before this control-panel feature — only addition is per-platform
    locking (via PlatformJobManager) so this can never run at the same time
    as a manual Telegram-triggered run of the same platform.
    """
    service: PriceUpdateService = context.application.bot_data["service"]
    settings: Settings = context.application.bot_data["settings"]
    job_manager: PlatformJobManager = context.application.bot_data["job_manager"]

    summaries: dict[str, RunSummary] = {}
    for platform_name in service.available_platforms:
        progress = job_manager.try_start(platform_name, triggered_by="scheduler:hourly")
        if progress is None:
            logger.info(
                "Skipping hourly recheck for '%s': a run is already in progress.", platform_name
            )
            continue
        try:
            platform_summaries = await asyncio.to_thread(
                service.recheck_capped_products,
                [platform_name],
                triggered_by="scheduler:hourly",
                should_cancel=lambda p=progress: p.cancel_requested,
            )
            summaries.update(platform_summaries)
        finally:
            job_manager.finish(platform_name, progress)

    report = format_hourly_recheck_report(summaries)
    if report is None:
        return  # nothing was capped; no need to notify anyone

    # TELEGRAM_CHAT_IDS, when configured, is the broadcast list — every
    # chat id listed there receives the report. Left unconfigured, behavior
    # is unchanged from before this setting existed: TELEGRAM_ALLOWED_
    # USER_IDS is used instead.
    recipients = settings.telegram_chat_ids_set or settings.telegram_allowed_user_ids_set
    await broadcast_long_message_with_retry(context.bot, chat_ids=recipients, text=report)


# -- Menu actions ----------------------------------------------------------------


async def _handle_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None:
        return
    service = _service(context)
    job_manager = _job_manager(context)

    # Only runs a person started are shown here. The scheduled hourly recheck
    # (triggered_by "scheduler:...") never feeds progress counters, so listing
    # it would show a phantom "running, 0 / 0" entry for that platform. When
    # a parallel run was confirmed, every concurrent job for a platform is
    # listed separately (current_all), not just one of them.
    active = [
        format_status_message(job, platform_label=platform_button_label(p))
        for p in service.available_platforms
        for job in job_manager.current_all(p)
        if not job.triggered_by.startswith("scheduler:")
    ]
    text = "\n\n".join(active) if active else format_no_active_run_message()
    await message.reply_text(text, reply_markup=build_main_menu_keyboard())


_LIVE_STATUS_SECONDS = 180
_LIVE_STATUS_INTERVAL = 3.0
_NETWORK_HOSTS = (
    ("Google Sheets", "sheets.googleapis.com"),
    ("دیجی‌کالا (API)", "seller.digikala.com"),
    ("دیجی‌کالا (ورود پنل)", "auth.digikala.com"),
    ("تلگرام", "api.telegram.org"),
    ("اسنپ‌شاپ", "apix.snappshop.ir"),
)


def _probe_host(host: str) -> str:
    """DNS + TCP-connect check of one host (blocking, a few seconds at most)."""
    import socket
    import time

    started = time.monotonic()
    try:
        socket.create_connection((host, 443), timeout=4).close()
    except socket.gaierror:
        return "❌ DNS: آدرس پیدا نشد"
    except OSError as exc:
        return f"❌ اتصال برقرار نشد ({type(exc).__name__})"
    return f"✅ {int((time.monotonic() - started) * 1000)} ms"


def _live_footer() -> list[str]:
    return ["", f"🕒 {datetime.now().strftime('%H:%M:%S')} · هر {int(_LIVE_STATUS_INTERVAL)} ثانیه خودکار به‌روز می‌شود"]


async def _render_reference_status(context: ContextTypes.DEFAULT_TYPE) -> str:
    lines = ["🔎 وضعیت قیمت مرجع", "━━━━━━━━━━━━━━"]
    rows = activity.snapshot()
    ref = [r for r in rows if r[0].startswith(("reference:", "scan:"))]  # scan = catalog read
    for _key, text, running, idle in ref:
        lines.append(f"▫️ {text}")
        lines.append(f"   ⏱ {int(running)} ثانیه از شروع · آخرین تغییر {int(idle)} ثانیه پیش")
    if not ref:
        lines.append("⚪ الان کار قیمت مرجعی در حال اجرا نیست.")
    return "\n".join(lines + _live_footer())


async def _render_network_status(context: ContextTypes.DEFAULT_TYPE) -> str:
    lines = ["🌐 وضعیت شبکه", "━━━━━━━━━━━━━━"]
    results = await asyncio.gather(*(asyncio.to_thread(_probe_host, host) for _name, host in _NETWORK_HOSTS))
    for (name, _host), result in zip(_NETWORK_HOSTS, results, strict=True):
        lines.append(f"▫️ {name}: {result}")
    issues = [r for r in activity.snapshot() if r[0].startswith("net:")]
    if issues:
        lines += ["", "⚠️ خطاهای در حال تلاش مجدد:"]
        lines += [f"▫️ {text}" for _k, text, _r, _i in issues]
    return "\n".join(lines + _live_footer())


def _spawn(context: ContextTypes.DEFAULT_TYPE, coro) -> None:
    """Run a slow handler body in the background. python-telegram-bot handles one update at
    a time, so awaiting a minutes-long scan (or a self-refreshing status card) inside the
    handler would freeze every other button — Back and the status views included."""
    task = asyncio.create_task(coro)
    background_tasks: set = context.application.bot_data.setdefault("_background_tasks", set())
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


async def _live_card(update: Update, context: ContextTypes.DEFAULT_TYPE, render, keyboard=None) -> None:
    """One message that edits itself every few seconds for ~3 minutes."""
    message = update.message
    if message is None:
        return
    card = await message.reply_text(await render(context), reply_markup=keyboard or build_main_menu_keyboard())
    last = None
    for _ in range(int(_LIVE_STATUS_SECONDS / _LIVE_STATUS_INTERVAL)):
        await asyncio.sleep(_LIVE_STATUS_INTERVAL)
        text = await render(context)
        body = text.rsplit("\n", 2)[0]
        if body == last:
            continue
        last = body
        try:
            await card.edit_text(text)
        except Exception:  # noqa: BLE001 - message deleted or rate limited: just stop
            return


async def _handle_last_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """"📊 آخرین وضعیت": sends the product×platform price-status Excel report
    (reporting/status_matrix.py + reporting/xlsx_export.py) built from
    whatever is currently in `product_state` — not from a fresh run — so it
    always reflects the latest attempt on every platform for every product,
    in one file, with no platform to pick first.

    Sent only to the requester's own chat (not broadcast to every configured
    recipient like the end-of-run report) since this is a personal lookup,
    not a "here's what just happened" team notification. Same public/admin
    split as the end-of-run report: the requester gets the sheet without
    failure-reason comments/columns unless their own chat is ADMIN_CHAT_ID,
    in which case `include_reasons=True` adds them.
    """
    message = update.message
    if message is None:
        return
    service = _service(context)
    settings = _settings(context)

    products = service.product_source.fetch_products()
    states = service.state_repository.list_all_product_states()
    matrix = build_status_matrix(products, states, platforms=service.available_platforms)

    is_admin = settings.admin_chat_id is not None and message.chat.id == settings.admin_chat_id
    output_path = export_status_matrix_xlsx(
        matrix,
        _exports_dir(settings) / f"price_status_{_jalali_date_now()}_{_hhmm_now()}.xlsx",
        include_reasons=is_admin,
    )
    with output_path.open("rb") as report_file:
        await context.bot.send_document(
            chat_id=message.chat.id,
            document=report_file,
            caption="📊 آخرین وضعیت قیمت‌ها",
            reply_markup=build_main_menu_keyboard(),
        )


def _exports_dir(settings: Settings) -> Path:
    """Where price-status Excel reports (📊 آخرین وضعیت) are written, inside
    the same data directory everything else in the app already uses
    (Settings.data_dir, default ./data) rather than a hardcoded path.
    """
    path = settings.data_dir / "exports"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _jalali_date_now() -> str:
    """Today's date (Tehran-local, per to_jalali_date's own UTC->Tehran
    conversion) for the exported report's filename.

    to_jalali_date() returns a slash-separated string (e.g. "1405/07/05"),
    which is fine for display but not safe to embed in a filename: on
    every OS "/" is a path separator, so "price_status_1405/07/05_HHMM.xlsx"
    silently turns into nested directories exports/1405/07/05_HHMM.xlsx
    instead of a flat file. Replace the slashes with "-" here, at the
    filename call site, rather than in to_jalali_date() itself, since other
    callers (e.g. the retry-date message) rely on the slash format for
    display.
    """
    return to_jalali_date(datetime.now(UTC).isoformat()).replace("/", "-")


def _hhmm_now() -> str:
    """Current UTC time as HHMM for the exported report's filename — just a
    tie-breaker between reports generated on the same Jalali day, so exact
    timezone doesn't matter here the way it does for the date itself.
    """
    return datetime.now(UTC).strftime("%H%M")


# -- Price check ("🔍 چک و بررسی قیمت‌ها") --------------------------------------------
#
# Read-only: reads every platform's live price (all platforms at the same
# time, see PriceUpdateService.check_prices) and lists the products whose price
# is not the sheet's price. It registers a JobProgress(kind="check") per
# platform, so the per-platform lock (no overlap with an update run or the
# hourly recheck), the "📊 وضعیت اجرا" view and the Stop button all work for it
# without any extra wiring. Nothing is written to the platforms or the state DB.


def _active_price_check(job_manager: PlatformJobManager, platforms: list[str]) -> JobProgress | None:
    for p in platforms:
        for job in job_manager.current_all(p):
            if job.kind == "check":
                return job
    return None


async def _handle_check_prices(
    update: Update, context: ContextTypes.DEFAULT_TYPE, only_platform: str | None = None
) -> None:
    """Starts the read-only price check -- for `only_platform` when one was
    chosen in the submenu, otherwise for every platform."""
    message = update.message
    if message is None:
        return
    service = _service(context)
    job_manager = _job_manager(context)
    settings = _settings(context)
    platforms = (
        [only_platform] if only_platform is not None else _ordered_platforms(service.available_platforms)
    )

    if _active_price_check(job_manager, platforms) is not None:
        await message.reply_text(
            format_price_check_already_running_message(), reply_markup=build_main_menu_keyboard()
        )
        return

    try:
        # Blocking (Google Sheets API) — keep it off the event loop.
        products = await asyncio.to_thread(service.product_source.fetch_products)
    except Exception:  # noqa: BLE001 - reported to the person, details in the log
        logger.exception("Price check: loading the product sheet failed")
        await message.reply_text(
            "❌ خواندن شیت با خطا مواجه شد؛ لطفاً کمی بعد دوباره تلاش کنید.",
            reply_markup=build_main_menu_keyboard(),
        )
        return

    selections = service.plan_price_check(platforms, products)
    if not selections:
        await message.reply_text(
            format_price_check_nothing_to_check_message(), reply_markup=build_main_menu_keyboard()
        )
        return

    user = update.effective_user
    triggered_by = f"telegram:{user.id}" if user else "telegram:unknown"

    # Lock every platform that is free; a platform another run is working on is
    # skipped (and said so) rather than checked in parallel with that run. No
    # await between here and create_task, so nothing can slip in between.
    acquired: dict[str, JobProgress] = {}
    busy: list[str] = []
    for platform in selections:
        progress = job_manager.try_start(platform, triggered_by=triggered_by)
        if progress is None:
            busy.append(platform)
            continue
        progress.kind = "check"
        progress.total = len(selections[platform].products)
        acquired[platform] = progress
    if not acquired:
        await message.reply_text(
            format_price_check_all_busy_message(), reply_markup=build_main_menu_keyboard()
        )
        return

    run_selections = {p: selections[p] for p in acquired}
    is_admin = settings.admin_chat_id is not None and message.chat.id == settings.admin_chat_id
    task = asyncio.create_task(
        _execute_price_check(
            context,
            message.chat.id,
            acquired,
            run_selections,
            busy,
            estimate_seconds=service.estimate_price_check_seconds(run_selections),
            is_admin=is_admin,
            user_id=user.id if user else None,
        )
    )
    background_tasks: set = context.application.bot_data.setdefault("_background_tasks", set())
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


async def _execute_price_check(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    acquired: dict[str, JobProgress],
    selections: dict[str, CheckSelection],
    busy: list[str],
    *,
    estimate_seconds: float,
    is_admin: bool,
    user_id: int | None = None,
) -> None:
    """Runs the check in a worker thread (so the bot stays responsive), then
    sends the report to the requester's own chat only — like "📊 گزارش", this
    is a personal lookup, not a team notification.

    When the check found unchanged products ("تغییر نکرده") and ran to the end,
    the requester is then asked whether to apply the price change on them
    (see _offer_apply_checked / _resolve_apply_checked_confirmation)."""
    job_manager = _job_manager(context)
    settings = _settings(context)
    service = _service(context)

    def on_product_start(platform: str, product: Product) -> None:
        acquired[platform].current_product_name = product.name

    def on_entry(entry: PriceCheckEntry) -> None:
        progress = acquired[entry.platform]
        progress.processed += 1
        if entry.status is CheckStatus.MATCH:
            progress.success += 1
        elif entry.status is CheckStatus.MISMATCH:
            progress.mismatched += 1
        else:
            progress.failed += 1

    def should_cancel(platform: str) -> bool:
        return acquired[platform].cancel_requested

    results: dict[str, PlatformCheckResult] = {}
    try:
        await broadcast_message_with_retry(
            context.bot,
            chat_ids=[chat_id],
            text=format_price_check_started_message(
                platform_counts=[(p, len(sel.products)) for p, sel in selections.items()],
                estimate_seconds=estimate_seconds,
                busy_platforms=busy,
            ),
            reply_markup=build_main_menu_keyboard(),
        )
        results = await asyncio.to_thread(
            service.check_prices,
            selections,
            on_product_start=on_product_start,
            on_entry=on_entry,
            should_cancel=should_cancel,
        )
    except Exception:  # noqa: BLE001 - one product's/platform's error boundary is inside check_platform
        logger.exception("Price check failed unexpectedly")
        error_recipients = [settings.admin_chat_id] if settings.admin_chat_id is not None else [chat_id]
        await broadcast_message_with_retry(
            context.bot,
            chat_ids=error_recipients,
            text="❌ بررسی قیمت‌ها با خطای غیرمنتظره متوقف شد.",
            reply_markup=build_main_menu_keyboard(),
        )
        return
    finally:
        # Always release every platform's lock, even on crash/cancel.
        for platform, progress in acquired.items():
            job_manager.finish(platform, progress)

    interrupted_note = (
        "⏹ بررسی توسط کاربر متوقف شد؛ این گزارش فقط شامل کالاهای بررسی‌شده تا آن لحظه است."
        if any(r.cancelled for r in results.values())
        else None
    )
    try:
        report_text = format_price_check_report(
            results,
            busy_platforms=busy,
            dry_run=settings.dry_run,
            include_reasons=is_admin,
            interrupted_note=interrupted_note,
        )
    except Exception:  # noqa: BLE001 - the report itself must still go out
        logger.exception("Building the price-check report failed")
        report_text = (
            "🔍 گزارش بررسی قیمت‌ها\n\n"
            "⚠️ ساخت جزئیات گزارش با خطا مواجه شد؛ لطفاً لاگ برنامه را بررسی کنید."
        )
    await broadcast_long_message_with_retry(
        context.bot,
        chat_ids=[chat_id],
        text=report_text,
        reply_markup=build_main_menu_keyboard(),
    )

    # A check the person stopped only covers part of the products, so no price
    # change is offered after it -- they can simply run the check again.
    if interrupted_note is None:
        await _offer_apply_checked(context, chat_id, results, user_id=user_id)


async def _offer_apply_checked(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    results: dict[str, PlatformCheckResult],
    *,
    user_id: int | None,
) -> None:
    """Asks the requester (بله/خیر) whether to apply the sheet price to the
    products the check found unchanged. Only MISMATCH entries count -- a product
    whose price could not be read (ERROR) is not known to be unchanged. Nothing
    is asked when every product matched."""
    product_ids: dict[str, list[str]] = {}
    for platform, result in results.items():
        ids = list(dict.fromkeys(entry.product.internal_id for entry in result.mismatched))
        if ids:
            product_ids[platform] = ids
    if not product_ids:
        return

    settings = _settings(context)
    # Per platform: everything the check reported as unsuccessful (unchanged +
    # unreadable), so the final report of the apply run can state the total.
    check_totals = {
        platform: {
            "failed": len(results[platform].mismatched) + len(results[platform].errors),
            "unread": len(results[platform].errors),
        }
        for platform in product_ids
    }
    context.user_data[_PENDING_CONFIRMATION_KEY] = {
        "type": _CONFIRM_APPLY_CHECKED,
        "user_id": user_id,
        "product_ids": product_ids,
        "check_totals": check_totals,
    }
    display_name = settings.display_name(user_id) if user_id is not None else "کاربر"
    await broadcast_message_with_retry(
        context.bot,
        chat_ids=[chat_id],
        text=format_apply_checked_confirmation(
            display_name=display_name,
            platform_counts=[(p, len(ids)) for p, ids in product_ids.items()],
        ),
        reply_markup=build_confirm_keyboard(),
    )


async def _handle_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """"⏹ توقف اجرا": asks for confirmation first, since stopping discards
    the in-progress product history collected so far for whatever run(s)
    are active (format_stop_confirmation). The actual cancellation only
    happens in _resolve_pending_confirmation once the person answers "بله".
    Skips the confirmation entirely when nothing is running, same as
    before this warning existed.
    """
    message = update.message
    if message is None:
        return
    service = _service(context)
    job_manager = _job_manager(context)

    if (
        not any(job_manager.is_active(p) for p in service.available_platforms)
        and _active_batch(context) is None
        and not _reference_jobs(context)
        and not auto_process.active_runs(context)
    ):
        await message.reply_text(format_no_active_run_message(), reply_markup=build_main_menu_keyboard())
        return

    context.user_data[_PENDING_CONFIRMATION_KEY] = {"type": _CONFIRM_STOP}
    await message.reply_text(format_stop_confirmation(), reply_markup=build_confirm_keyboard())


async def _resolve_pending_confirmation(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, confirmed: bool
) -> None:
    """Dispatches a بله/خیر reply to whichever warning is currently pending
    (parallel-run start, or stop) and clears it either way."""
    message = update.message
    if message is None:
        return
    pending = context.user_data.pop(_PENDING_CONFIRMATION_KEY, None)
    if pending is None:
        await message.reply_text(_MAIN_MENU_TEXT, reply_markup=build_main_menu_keyboard())
        return

    kind = pending.get("type")
    if kind == _CONFIRM_PARALLEL_RUN:
        await _resolve_parallel_run_confirmation(update, context, pending, confirmed=confirmed)
    elif kind == _CONFIRM_STOP:
        await _resolve_stop_confirmation(update, context, confirmed=confirmed)
    elif kind == _CONFIRM_RETRY_FAILED:
        await _resolve_retry_failed_confirmation(update, context, pending, confirmed=confirmed)
    elif kind == _CONFIRM_CLEAR_DATABASE:
        await _resolve_clear_database_confirmation(update, context, confirmed=confirmed)
    elif kind == _CONFIRM_APPLY_CHECKED:
        await _resolve_apply_checked_confirmation(update, context, pending, confirmed=confirmed)
    else:
        await message.reply_text(_MAIN_MENU_TEXT, reply_markup=build_main_menu_keyboard())


async def _resolve_parallel_run_confirmation(
    update: Update, context: ContextTypes.DEFAULT_TYPE, pending: dict, *, confirmed: bool
) -> None:
    """"بله" starts the requested platform's run anyway, alongside whatever
    else is currently running (job_manager.start_parallel() if it turns out
    to collide with an active job on this exact platform, otherwise a
    normal try_start() since a different platform being busy never blocks
    this one); "خیر" leaves every existing run untouched and starts
    nothing.
    """
    message = update.message
    if message is None:
        return
    platform = pending.get("platform")

    if not confirmed:
        await message.reply_text(
            format_parallel_run_declined_message(), reply_markup=build_main_menu_keyboard()
        )
        return

    service = _service(context)
    if platform not in service.available_platforms:
        await message.reply_text(
            "🚫 این پلتفرم در دسترس نیست.", reply_markup=build_main_menu_keyboard()
        )
        return

    user_id = pending.get("user_id")
    job_manager = _job_manager(context)
    triggered_by = f"telegram:{user_id}"
    # Most of the time the OTHER running job is on a different, still-free
    # platform, so a plain try_start() for THIS platform succeeds normally.
    # Only fall back to start_parallel() when this exact platform is the one
    # that's actually busy (the classic same-platform case).
    progress = job_manager.try_start(platform, triggered_by=triggered_by)
    if progress is None:
        progress = job_manager.start_parallel(platform, triggered_by=triggered_by)
    await _launch_run(update, context, platform, progress, user_id=user_id)


async def _resolve_stop_confirmation(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, confirmed: bool
) -> None:
    message = update.message
    if message is None:
        return
    if not confirmed:
        await message.reply_text(
            format_stop_cancelled_message(), reply_markup=build_main_menu_keyboard()
        )
        return

    service = _service(context)
    job_manager = _job_manager(context)
    stopped_any = any(job_manager.request_cancel(p) for p in service.available_platforms)
    # Also stop an "all platforms" sequence, so it doesn't just move on to the
    # next platform once the current one is cancelled.
    batch = _active_batch(context)
    if batch is not None:
        batch.cancel_requested = True
        stopped_any = True
    # Reference-price jobs (login / ticket reading / ticket filing) are not in
    # the job manager; stop them too.
    for ref_job in list(_reference_jobs(context).values()):
        ref_job["cancel_requested"] = True
        stopped_any = True
        task = ref_job.get("task")
        if ref_job.get("cancellable") and task is not None:
            task.cancel()
    # The automatic pipeline also checks this flag between its stages.
    if auto_process.request_stop_all(context):
        stopped_any = True
    text = format_stop_requested_message() if stopped_any else format_no_active_run_message()
    await message.reply_text(text, reply_markup=build_main_menu_keyboard())


async def _handle_clear_database(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """"🧹 پاکسازی دیتابیس": permanently wipes product_state, update_runs,
    run_product_results, and the app's rotating log file.

    Blocked outright (no confirmation offered) while ANY platform has an
    active run — the same run is writing to product_state and the log file
    at that exact moment, so clearing mid-run could produce a crash or
    half-written data. Otherwise asks for بله/خیر first, since this is
    irreversible (unlike Stop, which only discards in-progress history for
    the current run).
    """
    message = update.message
    if message is None:
        return
    service = _service(context)
    job_manager = _job_manager(context)

    if (
        any(job_manager.is_active(p) for p in service.available_platforms)
        or _active_batch(context) is not None
    ):
        await message.reply_text(
            format_clear_database_blocked_message(), reply_markup=build_main_menu_keyboard()
        )
        return

    context.user_data[_PENDING_CONFIRMATION_KEY] = {"type": _CONFIRM_CLEAR_DATABASE}
    await message.reply_text(format_clear_database_confirmation(), reply_markup=build_confirm_keyboard())


async def _resolve_clear_database_confirmation(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, confirmed: bool
) -> None:
    message = update.message
    if message is None:
        return
    if not confirmed:
        await message.reply_text(
            format_clear_database_cancelled_message(), reply_markup=build_main_menu_keyboard()
        )
        return

    service = _service(context)
    job_manager = _job_manager(context)

    # Fail-safe re-check: a run may have started between the confirmation
    # prompt and this reply arriving. If so, abort exactly like the initial
    # guard in _handle_clear_database rather than clearing anything.
    if (
        any(job_manager.is_active(p) for p in service.available_platforms)
        or _active_batch(context) is not None
    ):
        await message.reply_text(
            format_clear_database_blocked_message(), reply_markup=build_main_menu_keyboard()
        )
        return

    db_cleared = False
    try:
        service.state_repository.clear_all()
        db_cleared = True
    except Exception:  # noqa: BLE001 - a failed clear must still be reported, not swallowed
        logger.exception("Clearing the database failed")

    await message.reply_text(
        format_clear_database_result_message(db_cleared=db_cleared),
        reply_markup=build_main_menu_keyboard(),
    )


async def _resolve_retry_failed_confirmation(
    update: Update, context: ContextTypes.DEFAULT_TYPE, pending: dict, *, confirmed: bool
) -> None:
    """"بله" processes only the products that are still outstanding on this
    platform — failed (FAILED_* / CAPPED_12PCT) plus never-checked ones;
    "خیر" starts a new full run over every eligible product, exactly as if
    this question had never been asked.

    The product ids are deliberately never stored in `pending` — the backlog
    is recomputed here, once the person actually answers, so the retry always
    targets the freshest state rather than a snapshot taken when the question
    was first shown.
    """
    message = update.message
    if message is None:
        return
    platform = pending.get("platform")
    user_id = pending.get("user_id")
    service = _service(context)
    job_manager = _job_manager(context)

    if platform not in service.available_platforms:
        await message.reply_text(
            "🚫 این پلتفرم در دسترس نیست.", reply_markup=build_main_menu_keyboard()
        )
        return

    triggered_by = f"telegram:{user_id}"
    retry_product_ids: list[str] | None = None
    retry_failed_count: int | None = None
    retry_unchecked_count: int | None = None

    if confirmed:
        backlog = await asyncio.to_thread(_load_platform_backlog, service, platform)
        if backlog.is_empty:
            await message.reply_text(
                format_retry_nothing_left_message(platform_button_label(platform)),
                reply_markup=build_main_menu_keyboard(),
            )
            return
        retry_product_ids = list(backlog.retry_ids)
        retry_failed_count = len(backlog.failed_ids)
        retry_unchecked_count = len(backlog.unchecked_ids)

    progress = job_manager.try_start(platform, triggered_by=triggered_by)
    if progress is None:
        progress = job_manager.start_parallel(platform, triggered_by=triggered_by)
    await _launch_run(
        update,
        context,
        platform,
        progress,
        user_id=user_id,
        retry_product_ids=retry_product_ids,
        retry_failed_count=retry_failed_count,
        retry_unchecked_count=retry_unchecked_count,
    )


async def _resolve_apply_checked_confirmation(
    update: Update, context: ContextTypes.DEFAULT_TYPE, pending: dict, *, confirmed: bool
) -> None:
    """"بله" applies the sheet price to the products the price check found
    unchanged; "خیر" changes nothing. The update itself is a normal price
    update restricted to exactly those products, platform after platform."""
    message = update.message
    if message is None:
        return
    if not confirmed:
        await message.reply_text(
            format_apply_checked_declined_message(), reply_markup=build_main_menu_keyboard()
        )
        return

    service = _service(context)
    product_ids: dict[str, list[str]] = {
        platform: list(ids)
        for platform, ids in (pending.get("product_ids") or {}).items()
        if platform in service.available_platforms and ids
    }
    if not product_ids:
        await message.reply_text(_MAIN_MENU_TEXT, reply_markup=build_main_menu_keyboard())
        return

    user_id = pending.get("user_id")
    triggered_by = f"telegram:{user_id}"
    settings = _settings(context)
    chat_id = message.chat.id
    task = asyncio.create_task(_execute_apply_checked(
            context,
            chat_id,
            product_ids,
            triggered_by,
            check_totals=dict(pending.get("check_totals") or {}),
        )
    )
    background_tasks: set = context.application.bot_data.setdefault("_background_tasks", set())
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)

    notice_recipients = _change_notice_recipients(settings, chat_id=chat_id, user_id=user_id)
    if notice_recipients:
        display_name = settings.display_name(user_id) if user_id is not None else "یک کاربر"
        labels = "، ".join(platform_display_name(p) for p in product_ids)
        notice_task = asyncio.create_task(
            broadcast_message_with_retry(
                context.bot,
                chat_ids=notice_recipients,
                text=format_change_notice(display_name, labels),
            )
        )
        background_tasks.add(notice_task)
        notice_task.add_done_callback(background_tasks.discard)


async def _execute_apply_checked(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    product_ids: dict[str, list[str]],
    triggered_by: str,
    *,
    check_totals: dict[str, dict[str, int]] | None = None,
) -> None:
    """Applies the sheet price to the unchanged products, one platform after
    another (each with its own start banner and final report, exactly like a
    normal platform run). A platform that another run is working on right now
    is skipped and reported, never run in parallel."""
    job_manager = _job_manager(context)
    busy: list[str] = []
    for platform in _ordered_platforms(list(product_ids)):
        progress = job_manager.try_start(platform, triggered_by=triggered_by)
        if progress is None:
            busy.append(platform)
            continue
        context.application.bot_data["last_platform"] = platform
        await _execute_run(
            context,
            chat_id,
            platform,
            progress,
            triggered_by,
            retry_product_ids=product_ids[platform],
            apply_checked=True,
            check_totals=(check_totals or {}).get(platform),
        )
        if progress.cancel_requested:
            break
    if busy:
        await broadcast_message_with_retry(
            context.bot,
            chat_ids=[chat_id],
            text=format_apply_checked_busy_message([platform_button_label(p) for p in busy]),
            reply_markup=build_main_menu_keyboard(),
        )


# -- DigiKala reference-price change ------------------------------------------------
#
# 1. 📝 -> pick the account -> the bot lists the capped products that need a reference
#    price change (target outside DigiKala's allowed boundary).
# 2. ✅ ادامه -> one background job: open the seller panel in a server-side browser; if it is
#    not logged in, type the account's phone number, DigiKala SMSes a code, whoever receives
#    it sends the code to the bot in Telegram, the bot types it in (nobody needs access to
#    this machine); then file the tickets, wait for DigiKala's verdict (~2 min) and re-run
#    the normal price update for exactly the products whose reference price is now OK.
# The browser stays open for the whole job (login + tickets) and is always closed at the end.

_REFERENCE_JOBS_KEY = "reference_jobs"  # bot_data: platform -> running job dict
_CODE_WAIT_SECONDS = 180.0


def _panel_session(context: ContextTypes.DEFAULT_TYPE, platform: str):
    """A PanelBrowserSession for this account. Overridable via
    bot_data["panel_session_factory"] (tests)."""
    factory = context.application.bot_data.get("panel_session_factory")
    if factory is not None:
        return factory(platform)
    from faraz_honar.platforms.digikala.panel_session import PanelBrowserSession

    settings = _settings(context)
    return PanelBrowserSession(
        profile_dir=settings.digikala_panel_profile_dir(platform),
        channel=settings.digikala_panel_browser_channel,
    )


_VARIANT_CACHE_SECONDS = 24 * 3600  # a variant id stays the same for days
_BOUNDARY_CACHE_SECONDS = 2 * 3600  # an allowed range changes slowly (and when a ticket is filed)


def _reference_caches(data_dir, platform: str):
    from faraz_honar.core.disk_cache import DiskCache

    folder = Path(data_dir) / "cache"
    return (
        DiskCache(folder / f"variants_{platform}.json", _VARIANT_CACHE_SECONDS),
        DiskCache(folder / f"boundaries_{platform}.json", _BOUNDARY_CACHE_SECONDS),
    )


class _CachedBoundaries:
    """get_price_boundary() with an on-disk cache in front of the (rate-limited) DigiKala read."""

    def __init__(self, client, cache):
        self._client, self._cache = client, cache

    def get_price_boundary(self, variant_id):
        hit = self._cache.get(variant_id)
        if hit is not None:
            return int(hit[0]), int(hit[1])
        low, high = self._client.get_price_boundary(variant_id)
        self._cache.set(variant_id, [int(low), int(high)])
        return low, high


def _prepare_reference_plan(service: PriceUpdateService, platform: str, data_dir=None):
    """Blocking (sheet + DigiKala Open API reads): candidates, skipped, plan."""
    from faraz_honar.update import reference_price_flow as flow

    key = f"reference:{platform}"
    label = platform_button_label(platform)
    activity.set_activity(key, f"📝 مرجع {label}: خواندن کالاهای محدودشده و شیت گوگل")
    capped = service.state_repository.list_capped_products(platform)
    products = {p.internal_id: p for p in service.product_source.fetch_products()}
    client = service.platform_client(platform)

    def _eta(left: int) -> str:
        minutes = max(1, round(left * 6 / 60))  # ~6s per DigiKala read (throttle + latency)
        return f"حدود {minutes} دقیقه‌ی دیگر"

    def on_resolve(done: int, total: int) -> None:
        activity.set_activity(key, f"📝 مرجع {label}: آماده‌سازی کالاها {done} از {total}")

    def on_boundary(done: int, total: int) -> None:
        activity.set_activity(
            key, f"📝 مرجع {label}: بازه‌ی مجاز قیمت {done} از {total} ({_eta(total - done)})"
        )

    # Capped states recorded by a price check carry no variant id. With many of those,
    # one bulk read of the variant catalog is cheaper than a search per product (the
    # client decides by count; a few products keep the per-product search).
    variant_cache, boundary_cache = _reference_caches(data_dir, platform) if data_dir is not None else (None, None)
    missing = sum(
        1
        for state in capped
        if not state.variant_id
        and state.product_id in products
        and products[state.product_id].platform_ref(platform)
        and (variant_cache is None or variant_cache.get(products[state.product_id].platform_ref(platform)) is None)
    )

    def resolve_variant(product):
        ref = product.platform_ref(platform)
        if variant_cache is not None:
            hit = variant_cache.get(ref)
            if hit:
                return str(hit)
        found = client.resolve_variant_id(product)
        if variant_cache is not None and found:
            variant_cache.set(ref, str(found))
        return found

    prepare = getattr(client, "prepare_price_update", None)
    finish = getattr(client, "finish_price_update", None)
    try:
        if prepare is not None:
            try:
                prepare(missing)
            except Exception:  # noqa: BLE001 - optimisation only
                logger.exception("Could not preload the variant catalog for %s", platform)
        candidates, skipped = flow.build_candidates(
            capped, products, platform, resolve_variant_id=resolve_variant, on_progress=on_resolve
        )
        boundary_source = _CachedBoundaries(client, boundary_cache) if boundary_cache is not None else client
        plan = flow.plan(candidates, boundary_source, on_progress=on_boundary)
    finally:
        for cache in (variant_cache, boundary_cache):
            if cache is not None:
                cache.save()
        if finish is not None:
            try:
                finish()
            except Exception:  # noqa: BLE001
                logger.exception("Could not release the variant catalog for %s", platform)
    return candidates, skipped, plan, len(capped), {p_id: p.name for p_id, p in products.items()}


def _reference_jobs(context: ContextTypes.DEFAULT_TYPE) -> dict:
    return context.application.bot_data.setdefault(_REFERENCE_JOBS_KEY, {})


class _ProgressCard:
    """One Telegram message that is edited in place as the job advances."""

    def __init__(self, bot, chat_id: int):
        self._bot, self._chat_id = bot, chat_id
        self._message = None
        self._last: str | None = None

    async def show(self, text: str) -> None:
        if text == self._last:
            return
        self._last = text
        try:
            if self._message is None:
                self._message = await self._bot.send_message(chat_id=self._chat_id, text=text)
            else:
                await self._message.edit_text(text)
        except Exception:  # noqa: BLE001 - a cosmetic update must never break the job
            logger.debug("Could not update the progress card", exc_info=True)


async def _start_reference_flow(update: Update, context: ContextTypes.DEFAULT_TYPE, platform: str) -> None:
    from faraz_honar.telegram_bot import reference_price_messages as msgs

    message = update.message
    if message is None:
        return
    service = _service(context)
    label = platform_button_label(platform)
    from faraz_honar.update import reference_plan_store as plan_store

    settings = _settings(context)
    saved = plan_store.load(settings.data_dir, platform)
    if saved is not None and saved[0].needs_ticket:
        plan, skipped, _n, _n_capped, _names, saved_at = saved
        context.user_data[_REFERENCE_FLOW_KEY] = {
            "platform": platform,
            "user_id": update.effective_user.id if update.effective_user else None,
            "changes": list(plan.needs_ticket),
        }
        await message.reply_text(
            f"♻️ نتیجه‌ی بررسی ساعت {datetime.fromtimestamp(saved_at).strftime('%H:%M')} (ذخیره‌شده) استفاده شد؛ "
            "بررسی تازه لازم نیست. برای بررسی از نو، «❌ انصراف» و دوباره همین دکمه را بزنید.\n\n"
            + msgs.format_plan_message(label, plan, skipped),
            reply_markup=build_continue_keyboard(),
        )
        return

    await message.reply_text("⏳ در حال بررسی کالاهای محدودشده و بازه‌ی مجاز قیمت…")
    activity.set_activity(f"reference:{platform}", f"📝 مرجع {label}: بررسی کالاهای محدودشده و بازه‌ی مجاز")
    try:
        candidates, skipped, plan, n_capped, names = await asyncio.to_thread(
            _prepare_reference_plan, service, platform, settings.data_dir
        )
        activity.clear_activity(f"reference:{platform}")
    except Exception as exc:  # noqa: BLE001 - report to the person, never crash the handler
        activity.clear_activity(f"reference:{platform}")
        logger.exception("Reference-price planning failed for %s", platform)
        await message.reply_text(f"❌ بررسی ناموفق بود: {exc}", reply_markup=build_main_menu_keyboard())
        return

    if not plan.needs_ticket:
        await message.reply_text(
            msgs.format_nothing_to_do(label, plan, len(candidates), skipped, n_capped, names),
            reply_markup=build_main_menu_keyboard()
        )
        return

    plan_store.save(settings.data_dir, platform, plan, skipped, len(candidates), n_capped, names)
    context.user_data[_REFERENCE_FLOW_KEY] = {
        "platform": platform,
        "user_id": update.effective_user.id if update.effective_user else None,
        "changes": list(plan.needs_ticket),
    }
    await message.reply_text(
        msgs.format_plan_message(label, plan, skipped), reply_markup=build_continue_keyboard()
    )


def _prepare_raise_plan(service: PriceUpdateService, platform: str):
    """Blocking (DigiKala Open API reads): scan every variant of the account."""
    from faraz_honar.update import reference_price_flow as flow

    items = service.platform_client(platform).list_variant_items()
    changes, skipped = flow.plan_reference_raise(items)
    return changes, skipped, len(items)


async def _start_ticket_check(update: Update, context: ContextTypes.DEFAULT_TYPE, platform: str) -> None:
    """🎫 Read the verdicts of the tickets filed earlier (no new tickets), then re-price the
    products DigiKala accepted."""
    from faraz_honar.update import reference_ticket_store as ticket_store

    message = update.message
    if message is None:
        return
    settings = _settings(context)
    ticket_ids = ticket_store.load(settings.data_dir, platform)
    if not ticket_ids:
        await message.reply_text(
            "🎫 تیکتی برای این حساب ذخیره نشده است. بعد از هر ثبت تیکت، شماره‌ها خودکار ذخیره می‌شوند.",
            reply_markup=build_reference_section_keyboard(),
        )
        return
    if platform in _reference_jobs(context):
        await message.reply_text("⏳ این حساب همین الان در حال انجام است.", reply_markup=build_reference_section_keyboard())
        return
    await message.reply_text(
        "🎫 در حال خواندن نتیجه‌ی تیکت‌ها: " + "، ".join(str(t) for t in ticket_ids),
        reply_markup=build_reference_section_keyboard(),
    )
    await _run_reference_job(
        context,
        message.chat.id,
        platform,
        [],
        update.effective_user.id if update.effective_user else None,
        reprice=True,
        check_tickets=True,
    )


def _check_saved_tickets(session, settings: Settings, service, platform: str, ticket_ids: list[int]):
    """Blocking: reads the current verdict of the saved tickets; closes the browser."""
    from faraz_honar.platforms.digikala.links import extract_dkp_code
    from faraz_honar.platforms.digikala.reference_price_tickets import (
        ReferencePriceTicketClient,
        dkp_code_to_product_id,
    )
    from faraz_honar.update import reference_price_flow as flow

    try:
        by_dkp = {}
        logger.info("Reference-price ticket check: reading products from the sheet")
        for product in service.product_source.fetch_products():
            ref = product.platform_ref(platform)
            if not ref:
                continue
            try:
                dkp = dkp_code_to_product_id(extract_dkp_code(ref))
            except Exception:  # noqa: BLE001 - a bad link only means that product is not matched
                continue
            by_dkp.setdefault(dkp, []).append(flow.Candidate(product.internal_id, product.name, "", dkp, 0))
        client = ReferencePriceTicketClient(transport=session, dry_run=settings.dry_run)
        return flow.check_tickets(ticket_ids, client, by_dkp)
    finally:
        session.close()


async def _start_raise_flow(update: Update, context: ContextTypes.DEFAULT_TYPE, platform: str) -> None:
    """🔝 Whole-account check: every product whose reference price is below its current
    selling price gets a ticket asking to raise the reference to that selling price."""
    from faraz_honar.telegram_bot import reference_price_messages as msgs

    message = update.message
    if message is None:
        return
    service = _service(context)
    label = platform_button_label(platform)
    await message.reply_text("⏳ در حال خواندن قیمت مرجع و قیمت فروش همه‌ی کالاها…")
    logger.info("Reference-price raise scan started for %s", platform)
    activity.set_activity(f"reference:{platform}", f"🔝 هم‌سطح‌سازی مرجع {label}: اسکن کاتالوگ")
    try:
        changes, skipped, n_variants = await asyncio.to_thread(_prepare_raise_plan, service, platform)
        logger.info(
            "Reference-price raise scan done for %s: %d variants, %d to raise, %d skipped",
            platform, n_variants, len(changes), len(skipped),
        )
    except Exception as exc:  # noqa: BLE001 - report to the person, never crash the handler
        logger.exception("Reference-price raise scan failed for %s", platform)
        activity.clear_activity(f"reference:{platform}")
        await message.reply_text(f"❌ بررسی ناموفق بود: {exc}", reply_markup=build_main_menu_keyboard())
        return

    activity.clear_activity(f"reference:{platform}")
    if not changes:
        text = f"✅ {label}: از {n_variants} تنوع بررسی‌شده، قیمت مرجع هیچ کالایی از قیمت فروش فعلی پایین‌تر نیست."
        if skipped:
            text += f"\n⏭ {len(skipped)} کالا به‌خاطر قیمت متفاوت تنوع‌ها رد شد (دستی بررسی شود)."
        await message.reply_text(text, reply_markup=build_main_menu_keyboard())
        return

    context.user_data[_REFERENCE_FLOW_KEY] = {
        "platform": platform,
        "user_id": update.effective_user.id if update.effective_user else None,
        "changes": list(changes),
        "mode": "raise",
    }
    await message.reply_text(
        msgs.format_raise_plan_message(label, changes, skipped, n_variants),
        reply_markup=build_continue_keyboard(),
    )


async def _route_reference_flow_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE, text: str
) -> bool:
    """True when the message belonged to the reference-price flow (handled here)."""
    from faraz_honar.telegram_bot import reference_price_messages as msgs

    message = update.message
    if message is None:
        return False

    # An SMS code being awaited is accepted from ANY authorized chat: the SMS goes to the
    # account owner's phone, who may not be the person who started the flow.
    awaiting = next(
        (j for j in _reference_jobs(context).values() if j.get("stage") == "awaiting_code"), None
    )
    if awaiting is not None:
        future = awaiting["future"]
        if text == BTN_CANCEL:
            if not future.done():
                future.set_result(None)
            await message.reply_text("🛑 ورود لغو شد.", reply_markup=build_main_menu_keyboard())
            return True
        code = msgs.normalize_code(text)
        if code is None:
            await message.reply_text(msgs.format_code_hint(), reply_markup=build_continue_keyboard_cancel_only())
            return True
        if not future.done():
            future.set_result(code)
        await message.reply_text(msgs.format_code_received())
        return True

    flow = context.user_data.get(_REFERENCE_FLOW_KEY)
    if flow is None:
        return False
    if text == BTN_CONTINUE:
        await _continue_reference_flow(update, context)
        return True
    # "انصراف" or any other message abandons the flow (never leaves the menu stuck).
    context.user_data.pop(_REFERENCE_FLOW_KEY, None)
    if text == BTN_CANCEL:
        from faraz_honar.update import reference_plan_store as plan_store

        plan_store.clear(_settings(context).data_dir, flow["platform"])
        await message.reply_text(_MAIN_MENU_TEXT, reply_markup=build_main_menu_keyboard())
        return True
    return False


async def _continue_reference_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None:
        return
    pending = context.user_data.pop(_REFERENCE_FLOW_KEY, None)
    if not pending:
        await message.reply_text(_MAIN_MENU_TEXT, reply_markup=build_main_menu_keyboard())
        return
    platform = pending["platform"]
    if platform in _reference_jobs(context):
        await message.reply_text("⏳ این حساب همین الان در حال انجام است.", reply_markup=build_main_menu_keyboard())
        return
    await message.reply_text("▶️ شروع شد؛ پیشرفت را همین‌جا می‌بینید.", reply_markup=build_main_menu_keyboard())
    task = asyncio.create_task(
        _run_reference_job(
            context,
            message.chat.id,
            platform,
            pending["changes"],
            pending.get("user_id"),
            reprice=pending.get("mode") != "raise",
        )
    )
    background_tasks: set = context.application.bot_data.setdefault("_background_tasks", set())
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


def _file_reference_tickets(
    session,
    settings: Settings,
    changes: list,
    wait_seconds: float = 240.0,
    on_ticket_created=None,
):
    """Blocking: files the tickets and waits for DigiKala's verdict. The browser is
    closed afterwards, whatever happens."""
    from faraz_honar.platforms.digikala.reference_price_tickets import ReferencePriceTicketClient
    from faraz_honar.update import reference_price_flow as flow

    try:
        client = ReferencePriceTicketClient(transport=session, dry_run=settings.dry_run)
        return flow.execute(
            changes,
            client,
            wait_timeout_seconds=wait_seconds,
            dry_run=settings.dry_run,
            on_ticket_created=on_ticket_created,
        )
    finally:
        session.close()


async def _ensure_panel_login(context: ContextTypes.DEFAULT_TYPE, chat_id: int, platform: str) -> bool:
    """Makes sure the DigiKala seller panel of this account is logged in, asking for the
    SMS code in the chat when it is not. Used at the START of the automatic process, so
    the person is asked once, up front, and the ticket stage later never stalls on a
    login. The browser profile is persistent, so the login lasts for the later stages.
    True = logged in; False = could not log in (a message says why)."""
    import concurrent.futures

    from faraz_honar.core.exceptions import PanelLoginError
    from faraz_honar.telegram_bot import reference_price_messages as msgs

    jobs = _reference_jobs(context)
    if platform in jobs:  # another panel job is running and handles its own login
        return True
    settings = _settings(context)
    label = platform_button_label(platform)
    loop = asyncio.get_running_loop()
    job: dict = {
        "stage": "running",
        "future": loop.create_future(),
        "chat_id": chat_id,
        "task": asyncio.current_task(),
        "cancellable": True,
        "cancel_requested": False,
    }
    jobs[platform] = job
    session = _panel_session(context, platform)
    phone = settings.digikala_panel_phone(platform)
    masked = msgs.mask_phone(phone) if phone else None

    async def prompt_for_code() -> None:
        job["stage"] = "awaiting_code"
        await context.bot.send_message(
            chat_id=chat_id,
            text=msgs.format_code_prompt(masked or "", int(_CODE_WAIT_SECONDS // 60)),
            reply_markup=build_cancel_only_keyboard(),
        )

    def get_code() -> str:  # called from the browser thread; blocks until a code arrives
        asyncio.run_coroutine_threadsafe(prompt_for_code(), loop).result(30)
        try:
            code = asyncio.run_coroutine_threadsafe(
                asyncio.wait_for(asyncio.shield(job["future"]), _CODE_WAIT_SECONDS), loop
            ).result()
        except (TimeoutError, asyncio.TimeoutError, concurrent.futures.TimeoutError):
            raise PanelLoginError("No SMS code was sent in time.", stage="code") from None
        finally:
            job["stage"] = "running"
        if code is None:
            raise PanelLoginError("Login cancelled.", stage="code")
        return code

    try:
        try:
            logged_in = await asyncio.to_thread(session.is_logged_in)
        except Exception as exc:  # noqa: BLE001 - e.g. the panel page timed out
            logger.exception("Panel login check for %s failed", platform)
            await context.bot.send_message(
                chat_id=chat_id, text=f"❌ باز کردن پنل دیجی‌کالا ({label}) ناموفق بود: {exc}"
            )
            return False
        if logged_in:
            return True
        if not phone:
            env_name = "DIGIKALA_PANEL_PHONE" if platform == "digikala2" else "DIGIKALA_ASLI_PANEL_PHONE"
            await context.bot.send_message(chat_id=chat_id, text=msgs.format_phone_missing(label, env_name))
            return False
        try:
            await asyncio.to_thread(session.login_with_otp, phone, get_code, lambda _name: None)
        except PanelLoginError as exc:
            if exc.stage in {"page", "phone", "session"}:
                await _send_login_diagnostics(context, chat_id, session, str(exc))
            await context.bot.send_message(chat_id=chat_id, text=msgs.format_login_failed(exc.stage, str(exc)))
            return False
        except Exception as exc:  # noqa: BLE001 - e.g. a Playwright page-load timeout
            logger.exception("Panel login for %s crashed", platform)
            await context.bot.send_message(
                chat_id=chat_id, text=f"❌ ورود به پنل دیجی‌کالا با خطا روبه‌رو شد: {exc}"
            )
            return False
        await context.bot.send_message(chat_id=chat_id, text=f"✅ ورود به پنل دیجی‌کالا ({label}) انجام شد.")
        return True
    except asyncio.CancelledError:
        logger.info("Panel login for %s stopped by the user", platform)
        return False
    finally:
        jobs.pop(platform, None)
        try:
            await asyncio.to_thread(session.close)
        except Exception:  # noqa: BLE001
            logger.debug("Closing the panel browser failed", exc_info=True)


async def _send_login_diagnostics(context: ContextTypes.DEFAULT_TYPE, chat_id: int, session, detail: str) -> None:
    """Best effort: screenshot + element outline of the page the login could not handle."""
    try:
        png, outline = await asyncio.to_thread(session.capture_diagnostics)
        caption = f"🛠 {detail}\n{outline}"[:1000]
        if png:
            await context.bot.send_photo(chat_id=chat_id, photo=png, caption=caption)
        else:
            await context.bot.send_message(chat_id=chat_id, text=caption)
    except Exception:  # noqa: BLE001
        logger.debug("Could not send login diagnostics", exc_info=True)


async def _run_reference_job(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    platform: str,
    changes: list,
    user_id: int | None,
    *,
    reprice: bool = True,
    check_tickets: bool = False,
    wait_seconds: float = 240.0,
    result_sink: dict | None = None,
) -> None:
    import concurrent.futures

    from faraz_honar.core.exceptions import PanelLoginError, PlatformAuthError
    from faraz_honar.telegram_bot import reference_price_messages as msgs

    settings = _settings(context)
    label = platform_button_label(platform)
    loop = asyncio.get_running_loop()
    jobs = _reference_jobs(context)
    job: dict = {
        "stage": "running",
        "future": loop.create_future(),
        "chat_id": chat_id,
        "task": asyncio.current_task(),
        # Stop may cancel this job while it only reads (login, ticket check);
        # once tickets are being filed it must run to the end of that step.
        "cancellable": True,
        "cancel_requested": False,
    }
    jobs[platform] = job
    card = _ProgressCard(context.bot, chat_id)
    steps: list[str] = []
    session = _panel_session(context, platform)
    phone = settings.digikala_panel_phone(platform)
    masked = msgs.mask_phone(phone) if phone else None

    async def show(current: str | None = None) -> None:
        await card.show(msgs.format_progress(label, steps, phone_masked=masked, current=current))

    async def note_step(name: str) -> None:
        logger.info("Reference-price job %s: step %s", platform, name)
        activity.set_activity(f"reference:{platform}", f"🎫 تیکت مرجع {label}: مرحله‌ی {name}")
        if name not in steps:
            steps.append(name)
        await show()

    async def prompt_for_code() -> None:
        job["stage"] = "awaiting_code"
        await context.bot.send_message(
            chat_id=chat_id,
            text=msgs.format_code_prompt(masked or "", int(_CODE_WAIT_SECONDS // 60)),
            reply_markup=build_cancel_only_keyboard(),
        )

    def on_step(name: str) -> None:  # called from the browser thread
        asyncio.run_coroutine_threadsafe(note_step(name), loop)

    def get_code() -> str:  # called from the browser thread; blocks until a code arrives
        asyncio.run_coroutine_threadsafe(prompt_for_code(), loop).result(30)
        try:
            code = asyncio.run_coroutine_threadsafe(
                asyncio.wait_for(asyncio.shield(job["future"]), _CODE_WAIT_SECONDS), loop
            ).result()
        except (TimeoutError, asyncio.TimeoutError, concurrent.futures.TimeoutError):
            raise PanelLoginError("No SMS code was sent in time.", stage="code") from None
        finally:
            job["stage"] = "running"
        if code is None:
            raise PanelLoginError("Login cancelled.", stage="code")
        return code

    try:
        await show(current="check")
        try:
            logged_in = await asyncio.to_thread(session.is_logged_in)
        except Exception as exc:  # noqa: BLE001 - e.g. the panel page timed out
            logger.exception("Reference-price job %s: could not open the DigiKala panel", platform)
            await context.bot.send_message(
                chat_id=chat_id,
                text=(
                    f"❌ باز کردن پنل دیجی‌کالا روی سرور ناموفق بود: {exc}\n"
                    "نتیجه‌ی بررسی قیمت‌ها ذخیره است؛ بعد از چند دقیقه دوباره «📝 مرجع کالاهای سقف‌خورده» را بزنید "
                    "تا بدون بررسی مجدد ادامه دهد."
                ),
                reply_markup=build_main_menu_keyboard(),
            )
            return
        if logged_in:
            await note_step("logged_in")
        else:
            if not phone:
                env_name = "DIGIKALA_PANEL_PHONE" if platform == "digikala2" else "DIGIKALA_ASLI_PANEL_PHONE"
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=msgs.format_phone_missing(label, env_name),
                    reply_markup=build_main_menu_keyboard(),
                )
                return
            try:
                await asyncio.to_thread(session.login_with_otp, phone, get_code, on_step)
            except PanelLoginError as exc:
                if exc.stage in {"page", "phone", "session"}:
                    await _send_login_diagnostics(context, chat_id, session, str(exc))
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=msgs.format_login_failed(exc.stage, str(exc)),
                    reply_markup=build_main_menu_keyboard(),
                )
                return
            except Exception as exc:  # noqa: BLE001 - e.g. a Playwright page-load timeout
                logger.exception("Reference-price job %s: panel login crashed", platform)
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"❌ ورود به پنل دیجی‌کالا با خطا روبه‌رو شد: {exc}\nچند دقیقه بعد دوباره امتحان کنید.",
                    reply_markup=build_main_menu_keyboard(),
                )
                return

        if check_tickets:
            from faraz_honar.update import reference_ticket_store as ticket_store

            saved_tickets = ticket_store.load(settings.data_dir, platform)
            steps.append("checking")
            await show(current="checking")
            logger.info("Reference-price ticket check for %s: reading tickets %s", platform, saved_tickets)
            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(
                        _check_saved_tickets, session, settings, _service(context), platform, saved_tickets
                    ),
                    timeout=600,
                )
                logger.info("Reference-price ticket check for %s done", platform)
            except asyncio.TimeoutError:
                logger.error("Reference-price ticket check for %s timed out", platform)
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="❌ خواندن نتیجه‌ی تیکت‌ها بیش از ۱۰ دقیقه طول کشید (احتمالاً خواندن Google Sheets یا پنل گیر کرده). «🌐 وضعیت شبکه» را بزنید و دوباره تلاش کنید.",
                    reply_markup=build_reference_section_keyboard(),
                )
                return
            except Exception as exc:  # noqa: BLE001
                logger.exception("Reference-price ticket check failed for %s", platform)
                await context.bot.send_message(
                    chat_id=chat_id, text=f"❌ خواندن نتیجه‌ی تیکت‌ها ناموفق بود: {exc}",
                    reply_markup=build_reference_section_keyboard(),
                )
                return
            # Keep a ticket only while some of its products are still waiting for a verdict.
            ticket_store.save(settings.data_dir, platform, saved_tickets if result.pending else [])
            if result_sink is not None:
                result_sink["result"] = result
            await broadcast_message_with_retry(
                context.bot,
                chat_ids=[chat_id],
                text=msgs.format_result_message(label, result, len(result.items)),
                reply_markup=build_reference_section_keyboard(),
            )
            if not result.retry_product_ids:
                return
            if job["cancel_requested"]:
                await context.bot.send_message(
                    chat_id=chat_id, text="⏹ متوقف شد؛ قیمت‌گذاری مجدد شروع نشد.",
                    reply_markup=build_main_menu_keyboard(),
                )
                return
            job["cancellable"] = False  # the price run below stops through its own job
            triggered_by = f"telegram:{user_id}"
            progress = _job_manager(context).try_start(platform, triggered_by=triggered_by)
            if progress is None:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="این پلتفرم الان در حال اجراست؛ بعد از پایان آن دوباره «🎫 نتیجه‌ی تیکت‌ها» را بزنید.",
                    reply_markup=build_reference_section_keyboard(),
                )
                return
            context.application.bot_data["last_platform"] = platform
            await _execute_run(
                context, chat_id, platform, progress, triggered_by,
                retry_product_ids=list(result.retry_product_ids),
            )
            return

        job["cancellable"] = False  # filing tickets: never cut it in half
        steps.append("tickets")
        await show(current="waiting")
        if reprice:  # tickets are about to be filed: the saved plan's ranges are spent after this
            from faraz_honar.update import reference_plan_store as plan_store

            plan_store.clear(settings.data_dir, platform)
            # These variants' allowed ranges are about to move: never serve them from the cache.
            _reference_caches(settings.data_dir, platform)[1].invalidate(
                [c.candidate.variant_id for c in changes]
            )
        try:
            remember = None
            if reprice:
                from faraz_honar.update import reference_ticket_store as _tickets

                def remember(ticket_id: int, _platform=platform) -> None:
                    # Saved at once, not after the wait: a restart during the wait must
                    # still find this ticket (and not file it again).
                    _tickets.add(settings.data_dir, _platform, [ticket_id])

            result = await asyncio.to_thread(
                _file_reference_tickets, session, settings, changes, wait_seconds, remember
            )
        except PlatformAuthError:
            await context.bot.send_message(
                chat_id=chat_id,
                text="❌ سشن پنل حین ثبت تیکت منقضی شد. دوباره «📝 مرجع کالاهای سقف‌خورده» را بزنید.",
                reply_markup=build_main_menu_keyboard(),
            )
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("Reference-price ticket flow failed for %s", platform)
            await context.bot.send_message(
                chat_id=chat_id, text=f"❌ ثبت تیکت قیمت مرجع ناموفق بود: {exc}",
                reply_markup=build_main_menu_keyboard(),
            )
            return

        steps.append("waiting")
        if result_sink is not None:
            result_sink["result"] = result
        if reprice and getattr(result, "ticket_ids", None):
            from faraz_honar.update import reference_ticket_store as ticket_store

            ticket_store.add(settings.data_dir, platform, list(result.ticket_ids))
        logger.info(
            "Reference-price job %s finished: tickets=%s applied=%s pending=%s errors=%s",
            platform,
            getattr(result, "ticket_ids", None),
            list(result.retry_product_ids),
            getattr(result, "pending", None),
            getattr(result, "errors", None),
        )
        await show()
        if not reprice:  # 🔝 raise-only: the selling prices are already right
            await broadcast_message_with_retry(
                context.bot,
                chat_ids=[chat_id],
                text=msgs.format_raise_result_message(label, result, len(changes)),
                reply_markup=build_main_menu_keyboard(),
            )
            return
        await broadcast_message_with_retry(
            context.bot,
            chat_ids=[chat_id],
            text=msgs.format_result_message(label, result, len(changes)),
            reply_markup=build_main_menu_keyboard(),
        )
        if not result.retry_product_ids:
            return
        if job["cancel_requested"]:
            await context.bot.send_message(
                chat_id=chat_id, text="⏹ متوقف شد؛ قیمت‌گذاری مجدد شروع نشد.",
                reply_markup=build_main_menu_keyboard(),
            )
            return

        triggered_by = f"telegram:{user_id}"
        progress = _job_manager(context).try_start(platform, triggered_by=triggered_by)
        if progress is None:
            await broadcast_message_with_retry(
                context.bot,
                chat_ids=[chat_id],
                text="این پلتفرم الان در حال اجراست؛ بعد از پایان آن، «🔁 ناموفق‌ها» را بزنید.",
                reply_markup=build_main_menu_keyboard(),
            )
            return
        context.application.bot_data["last_platform"] = platform
        await _execute_run(
            context, chat_id, platform, progress, triggered_by, retry_product_ids=list(result.retry_product_ids)
        )
    except asyncio.CancelledError:
        # Stop (⏹) while the job was only reading. Nothing was changed.
        logger.info("Reference-price job %s stopped by the user", platform)
        await context.bot.send_message(
            chat_id=chat_id, text="⏹ عملیات قیمت مرجع متوقف شد.", reply_markup=build_main_menu_keyboard()
        )
    finally:
        jobs.pop(platform, None)
        activity.clear_activity(f"reference:{platform}")
        try:
            await asyncio.to_thread(session.close)
        except Exception:  # noqa: BLE001
            logger.debug("Closing the panel browser failed", exc_info=True)


# -- Continuing runs cut off by a restart ---------------------------------------


def _channel(application) -> str:
    settings = application.bot_data.get("settings")
    return getattr(settings, "channel", "telegram")


async def resume_interrupted_runs(application) -> None:
    """post_init hook: continues every run that was cut off (service restart or
    crash) with just the products it had not reached. A run the person stopped,
    or one that finished, leaves nothing behind and is never resumed."""
    service = application.bot_data.get("service")
    if service is None:
        return
    try:
        queues = await asyncio.to_thread(service.state_repository.list_open_queues, _channel(application))
    except Exception:  # noqa: BLE001 - never block startup
        logger.exception("Reading the interrupted runs failed")
        return
    for queue in queues:
        if auto_process.owns_queue(application, queue):
            continue  # the automatic process continues this run itself, then goes on
        if queue.platform not in service.available_platforms or queue.chat_id is None:
            await asyncio.to_thread(service.state_repository.queue_close, queue.queue_id)
            continue
        logger.info(
            "Resuming interrupted %s run on %s: %d products left",
            queue.kind,
            queue.platform,
            len(queue.product_ids),
        )
        application.create_task(_resume_queued_run(application, queue))


async def _resume_queued_run(application, queue) -> None:
    context = SimpleNamespace(application=application, bot=application.bot, user_data={})
    try:
        if queue.kind == "batch":
            platforms = [queue.platform, *queue.batch_after]
            batch = AllPlatformsBatch(triggered_by=queue.triggered_by, remaining=list(platforms))
            application.bot_data[_ALL_PLATFORMS_BATCH_KEY] = batch
            try:
                await _execute_all_platforms_run(
                    context,
                    queue.chat_id,
                    batch,
                    platforms,
                    queue.triggered_by,
                    resume_first_ids=queue.product_ids,
                    resume_replaces=queue.queue_id,
                )
            finally:
                application.bot_data.pop(_ALL_PLATFORMS_BATCH_KEY, None)
            return
        job_manager = _job_manager(context)
        progress = job_manager.try_start(queue.platform, triggered_by=queue.triggered_by)
        if progress is None:
            logger.warning("Cannot resume %s: the platform is busy", queue.platform)
            return
        application.bot_data["last_platform"] = queue.platform
        await _execute_run(
            context,
            queue.chat_id,
            queue.platform,
            progress,
            queue.triggered_by,
            retry_product_ids=queue.product_ids,
            apply_checked=queue.kind == "apply_checked",
            resumed=True,
            resume_replaces=queue.queue_id,
        )
    except Exception:  # noqa: BLE001
        logger.exception("Resuming the interrupted run on %s failed", queue.platform)


# -- Starting and running a platform update --------------------------------------


async def _start_platform_run(
    update: Update, context: ContextTypes.DEFAULT_TYPE, platform: str, *, user_id: int | None
) -> None:
    message = update.message
    if message is None:
        return
    service = _service(context)
    job_manager = _job_manager(context)

    if platform not in service.available_platforms:
        await message.reply_text(
            "🚫 این پلتفرم در دسترس نیست.", reply_markup=build_main_menu_keyboard()
        )
        return

    # The warning is about ANY other process currently running — not only a
    # conflict on this exact platform. Starting "digikala2" while "digikala"
    # is running must still warn, naming whichever platform that other job
    # belongs to (spec: "پردازش دیگری ... برای پلتفرم X در حال انجام است").
    other_job = _find_any_active_job(job_manager, service.available_platforms)
    if other_job is not None:
        # "بله" starts this run anyway — job_manager.start_parallel() if the
        # OTHER job happens to be on this same platform, or a plain
        # try_start() if it's a different (still-free) platform — see
        # _resolve_parallel_run_confirmation. "خیر" cancels this new
        # attempt and leaves every existing run untouched.
        settings = _settings(context)
        other_display_name = _display_name_for_triggered_by(settings, other_job.triggered_by)
        requester_display_name = (
            settings.display_name(user_id) if user_id is not None else "کاربر"
        )
        context.user_data[_PENDING_CONFIRMATION_KEY] = {
            "type": _CONFIRM_PARALLEL_RUN,
            "platform": platform,
            "user_id": user_id,
        }
        await message.reply_text(
            format_parallel_run_confirmation(
                requester_display_name=requester_display_name,
                other_display_name=other_display_name,
                platform_label=platform_button_label(other_job.platform),
            ),
            reply_markup=build_confirm_keyboard(),
        )
        return

    # Spec section 3, acceptance criteria 1-2: only reached when no parallel-
    # run warning fired above — the two confirmations are never chained in
    # the same tap (design assumption in the spec), so a person only ever
    # answers one بله/خیر question before a run actually starts. The product
    # ids themselves are NOT stored in user_data here; see
    # _resolve_retry_failed_confirmation, which recomputes the backlog fresh
    # once the person answers.
    #
    # The question is only asked when something is outstanding AND the
    # platform has been processed at least once: on a platform that has never
    # been run (or whose history was cleared), "everything is unchecked" is
    # just a normal full run, so there is nothing to choose between.
    backlog = await asyncio.to_thread(_load_platform_backlog, service, platform)
    if not backlog.is_empty and backlog.has_any_recorded_state:
        context.user_data[_PENDING_CONFIRMATION_KEY] = {
            "type": _CONFIRM_RETRY_FAILED,
            "platform": platform,
            "user_id": user_id,
        }
        settings = _settings(context)
        display_name = settings.display_name(user_id) if user_id is not None else "کاربر"
        await message.reply_text(
            format_retry_failed_confirmation(
                display_name=display_name,
                platform_label=platform_button_label(platform),
                failed_count=len(backlog.failed_ids),
                unchecked_count=len(backlog.unchecked_ids),
            ),
            reply_markup=build_confirm_keyboard(),
        )
        return

    triggered_by = f"telegram:{user_id}"
    progress = job_manager.try_start(platform, triggered_by=triggered_by)
    if progress is None:
        # Extremely rare race: another job started for this exact platform
        # between the check above and this line. Since nothing was shown to
        # the person to decline, proceed rather than silently drop the tap.
        progress = job_manager.start_parallel(platform, triggered_by=triggered_by)

    await _launch_run(update, context, platform, progress, user_id=user_id)


# -- "All platforms" run -----------------------------------------------------------

_ALL_PLATFORMS_BATCH_KEY = "all_platforms_batch"
# How often a queued platform re-checks whether it is free (only matters when
# the hourly recheck, or another person's run, is holding that platform).
_BATCH_LOCK_POLL_SECONDS = 5.0
_ALL_PLATFORMS_LABEL = "همه‌ی پلتفرم‌ها"


def _active_batch(context: ContextTypes.DEFAULT_TYPE) -> AllPlatformsBatch | None:
    return context.application.bot_data.get(_ALL_PLATFORMS_BATCH_KEY)


def _ordered_platforms(available: list[str]) -> list[str]:
    """Run order for "همه‌ی پلتفرم‌ها": the canonical order in
    platform_names.PLATFORM_DISPLAY_NAMES (Digikala first), with any platform
    not listed there appended in registry order."""
    canonical = [p for p in PLATFORM_DISPLAY_NAMES if p in available]
    return canonical + [p for p in available if p not in canonical]


async def _start_all_platforms_run(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, user_id: int | None
) -> None:
    """"🚀 همه‌ی پلتفرم‌ها": runs the normal full process for every platform,
    one after another — each platform starts only once the previous one has
    completely finished (report sent, job released). The handler returns
    immediately; the whole sequence lives in one background task."""
    message = update.message
    if message is None:
        return
    service = _service(context)
    job_manager = _job_manager(context)

    if _active_batch(context) is not None:
        await message.reply_text(
            format_all_platforms_already_running_message(), reply_markup=build_main_menu_keyboard()
        )
        return
    # A scheduled hourly recheck is not a conflict (the sequence simply waits
    # for that platform); a person's own run is, since chaining onto it would
    # double up work on the same platform.
    if any(
        not job.triggered_by.startswith("scheduler:")
        for p in service.available_platforms
        for job in job_manager.current_all(p)
    ):
        await message.reply_text(
            format_all_platforms_busy_message(), reply_markup=build_main_menu_keyboard()
        )
        return

    platforms = _ordered_platforms(service.available_platforms)
    if not platforms:
        await message.reply_text("هیچ پلتفرمی در دسترس نیست.", reply_markup=build_main_menu_keyboard())
        return

    triggered_by = f"telegram:{user_id}"
    batch = AllPlatformsBatch(triggered_by=triggered_by, remaining=list(platforms))
    context.application.bot_data[_ALL_PLATFORMS_BATCH_KEY] = batch

    chat_id = message.chat.id
    settings = _settings(context)
    task = asyncio.create_task(
        _execute_all_platforms_run(context, chat_id, batch, platforms, triggered_by)
    )
    background_tasks: set = context.application.bot_data.setdefault("_background_tasks", set())
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)

    notice_recipients = _change_notice_recipients(settings, chat_id=chat_id, user_id=user_id)
    if notice_recipients:
        display_name = settings.display_name(user_id) if user_id is not None else "یک کاربر"
        notice_task = asyncio.create_task(
            broadcast_message_with_retry(
                context.bot,
                chat_ids=notice_recipients,
                text=format_change_notice(display_name, _ALL_PLATFORMS_LABEL),
            )
        )
        background_tasks.add(notice_task)
        notice_task.add_done_callback(background_tasks.discard)


async def _execute_all_platforms_run(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    batch: AllPlatformsBatch,
    platforms: list[str],
    triggered_by: str,
    *,
    resume_first_ids: list[str] | None = None,
    resume_replaces: int | None = None,
) -> None:
    job_manager = _job_manager(context)
    settings = _settings(context)
    recipients = _report_recipients(settings, fallback_chat_id=chat_id)
    labels = [platform_button_label(p) for p in platforms]

    try:
        await broadcast_message_with_retry(
            context.bot,
            chat_ids=recipients,
            text=(
                "🔄 ادامه‌ی اجرای همه‌ی پلتفرم‌ها بعد از ریستارت"
                if resume_first_ids is not None
                else format_all_platforms_started_message(labels)
            ),
            reply_markup=build_main_menu_keyboard(),
        )

        completed = 0
        for index, platform in enumerate(platforms):
            if batch.cancel_requested:
                break
            batch.current = platform

            # Wait for this platform to be free (e.g. the hourly recheck is
            # mid-run on it) instead of skipping it or running in parallel.
            progress = job_manager.try_start(platform, triggered_by=triggered_by)
            while progress is None and not batch.cancel_requested:
                await asyncio.sleep(_BATCH_LOCK_POLL_SECONDS)
                progress = job_manager.try_start(platform, triggered_by=triggered_by)
            if progress is None:  # cancelled while waiting
                break

            context.application.bot_data["last_platform"] = platform
            # _execute_run sends this platform's own start banner and final
            # report, and releases the job in its own `finally`.
            resuming_this = resume_first_ids is not None and index == 0
            await _execute_run(
                context,
                chat_id,
                platform,
                progress,
                triggered_by,
                batch_after=tuple(platforms[index + 1 :]),
                **(
                    {
                        "retry_product_ids": resume_first_ids,
                        "resumed": True,
                        "resume_replaces": resume_replaces,
                    }
                    if resuming_this
                    else {}
                ),
            )
            batch.remaining.remove(platform)
            if progress.cancel_requested:
                batch.cancel_requested = True
                break
            completed += 1

        if batch.cancel_requested:
            not_run = [platform_button_label(p) for p in batch.remaining]
            text = format_all_platforms_stopped_message(not_run)
        else:
            text = format_all_platforms_finished_message(completed, len(platforms))
        await broadcast_message_with_retry(
            context.bot, chat_ids=recipients, text=text, reply_markup=build_main_menu_keyboard()
        )
    finally:
        # Always release the batch, so a crash can never leave "already
        # running" / "clear database blocked" stuck until the next restart.
        context.application.bot_data.pop(_ALL_PLATFORMS_BATCH_KEY, None)


def _find_any_active_job(
    job_manager: PlatformJobManager, platforms: list[str]
) -> JobProgress | None:
    """First active job across ANY platform (manual or the hourly
    scheduler). Used for the parallel-run warning: the person asked that a
    new run — even one started on a different, currently-free platform —
    still be flagged whenever some other update is running anywhere, not
    only when it collides with the same platform.
    """
    for p in platforms:
        jobs = job_manager.current_all(p)
        if jobs:
            return jobs[0]
    return None


def _display_name_for_triggered_by(settings: Settings, triggered_by: str | None) -> str:
    """Best-effort human name for whoever (or whatever) owns an already-
    running job, for the parallel-run warning message. Falls back to a
    generic label when the run was started by the hourly scheduler or the
    triggering user can't be identified.
    """
    if triggered_by is None:
        return "کاربر دیگر"
    if triggered_by.startswith("scheduler:"):
        return "بروزرسانی خودکار زمان‌بندی‌شده"
    prefix = "telegram:"
    if not triggered_by.startswith(prefix):
        return "کاربر دیگر"
    try:
        other_user_id = int(triggered_by[len(prefix) :])
    except ValueError:
        return "کاربر دیگر"
    return settings.display_name(other_user_id)


async def _launch_run(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    platform: str,
    progress: JobProgress,
    *,
    user_id: int | None,
    retry_product_ids: list[str] | None = None,
    retry_failed_count: int | None = None,
    retry_unchecked_count: int | None = None,
) -> None:
    """Actually kicks off a run's background task, whether `progress` came
    from a plain try_start() or from start_parallel() after the person
    confirmed running alongside an existing job. Shared by both paths so
    the fire-and-forget task wiring and the "who did what" heads-up only
    ever live in one place.

    `retry_product_ids` (and the two accompanying counts, used only to build
    the start banner and the final report's scope note) come from
    _resolve_retry_failed_confirmation when the person answered "بله" to the
    "failed/unchecked only" question; every other caller leaves them at their default of
    None, which _execute_run treats as "run the normal full process".
    """
    message = update.message
    if message is None:
        return
    context.application.bot_data["last_platform"] = platform
    chat_id = message.chat.id
    settings = _settings(context)
    triggered_by = progress.triggered_by

    # Fire-and-forget: the handler returns immediately so the bot stays
    # responsive (e.g. to the Stop button) while the run proceeds in the
    # background (spec section 2).
    task = asyncio.create_task(
        _execute_run(
            context,
            chat_id,
            platform,
            progress,
            triggered_by,
            retry_product_ids=retry_product_ids,
            retry_failed_count=retry_failed_count,
            retry_unchecked_count=retry_unchecked_count,
        )
    )
    background_tasks: set = context.application.bot_data.setdefault("_background_tasks", set())
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)

    # Best-effort "who did what" heads-up to everyone else. Sent from its own
    # background task so it can never delay the handler or the run itself
    # (broadcast_message_with_retry retries indefinitely during an outage and
    # already swallows/logs per-recipient failures).
    notice_recipients = _change_notice_recipients(settings, chat_id=chat_id, user_id=user_id)
    if notice_recipients:
        display_name = settings.display_name(user_id) if user_id is not None else "یک کاربر"
        notice_text = format_change_notice(display_name, platform_display_name(platform))
        notice_task = asyncio.create_task(
            broadcast_message_with_retry(context.bot, chat_ids=notice_recipients, text=notice_text)
        )
        background_tasks.add(notice_task)
        notice_task.add_done_callback(background_tasks.discard)


def _summary_from_results(platform: str, triggered_by: str, results: list[UpdateResult]) -> RunSummary:
    """A RunSummary built from whatever results were collected so far — used
    to still produce a (partial) report when a run is stopped or crashes."""
    summary = RunSummary(platform=platform, triggered_by=triggered_by)
    for result in results:
        summary.add_result(result)
    return summary


async def _send_final_report(
    context: ContextTypes.DEFAULT_TYPE,
    recipients: list[int],
    *,
    summary: RunSummary,
    platform: str,
    dry_run: bool,
    interrupted_note: str | None = None,
) -> None:
    """Sends the end-of-run performance report for every manual platform
    run, regardless of who triggered it.

    There is only ever one report (format_final_digikala_report) and one
    audience: everyone in `recipients` plus ADMIN_CHAT_ID (added once, if
    configured and not already among `recipients`). Admin and everyone
    else see exactly the same text — no separate admin-only detail.

    Long reports are split across several messages (Telegram rejects >4096
    chars, which used to make a big report silently never arrive). A
    formatting bug must never swallow the report, so there's a minimal
    fallback message.
    """
    settings = _settings(context)
    admin_chat_id = settings.admin_chat_id
    platform_label = platform_display_name(platform)

    all_recipients = list(recipients)
    if admin_chat_id is not None and admin_chat_id not in all_recipients:
        all_recipients.append(admin_chat_id)

    try:
        report_text = format_final_digikala_report(
            summary, dry_run=dry_run, platform_label=platform_label, interrupted_note=interrupted_note
        )
    except Exception:  # noqa: BLE001 - the report itself must still go out
        logger.exception("Building the final report for platform '%s' failed", platform)
        report_text = (
            f"📊 گزارش نهایی بروزرسانی {platform_label}\n\n"
            f"تعداد بررسی‌شده: {len(summary.results)}\n\n"
            "⚠️ ساخت جزئیات گزارش با خطا مواجه شد؛ لطفاً لاگ برنامه را بررسی کنید."
        )
    await broadcast_long_message_with_retry(
        context.bot, chat_ids=all_recipients, text=report_text, reply_markup=build_main_menu_keyboard()
    )


async def _execute_run(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    platform: str,
    progress: JobProgress,
    triggered_by: str,
    *,
    retry_product_ids: list[str] | None = None,
    retry_failed_count: int | None = None,
    retry_unchecked_count: int | None = None,
    apply_checked: bool = False,
    check_totals: dict[str, int] | None = None,
    batch_after: tuple[str, ...] | None = None,
    resumed: bool = False,
    resume_replaces: int | None = None,
) -> None:
    """Runs the platform update and ALWAYS finishes by sending the final
    performance report — no per-product messages during the run. That holds
    whichever way the run ends: normally, stopped by the user, or crashed
    part-way (then the report covers the products processed so far and says
    so). The hooks below only update `progress` (for the pull-based
    "📊 وضعیت اجرا" status menu) and collect results; they never touch
    Telegram themselves, so there's no cross-thread message delivery to
    manage here at all: service.run() does all its work in a worker thread
    via asyncio.to_thread, and the only Telegram calls in this function
    happen before/after that await, safely on the event loop.

    `retry_product_ids` not None means this is a "failed + unchecked only"
    run: service.rerun_specific_products() is called instead of
    service.run(), the start banner names the retry, and the final report
    (on the normal, non-interrupted path only, since a retry run being
    stopped or crashing already produces its own interrupted_note) gets an
    extra scope note built from `retry_failed_count`/`retry_unchecked_count`.
    """
    job_manager = _job_manager(context)
    settings = _settings(context)
    service = _service(context)
    platform_label = platform_button_label(platform)
    recipients = _report_recipients(settings, fallback_chat_id=chat_id)

    if resumed and retry_product_ids is not None:
        start_text = (
            f"🔄 ادامه‌ی اجرای {platform_label} بعد از ریستارت: "
            f"{len(retry_product_ids)} کالای باقی‌مانده…"
        )
    elif apply_checked and retry_product_ids is not None:
        # `retry_product_ids` here are the products a price check found
        # unchanged (see _execute_apply_checked); the run is the normal update
        # restricted to them.
        start_text = f"▶️ شروع تغییر قیمت {len(retry_product_ids)} کالای تغییرنکرده {platform_label}…"
    elif retry_product_ids is not None:
        start_text = (
            f"▶️ شروع بررسی مجدد {len(retry_product_ids)} کالا "
            f"({retry_failed_count or 0} ناموفق، {retry_unchecked_count or 0} بررسی‌نشده) "
            f"{platform_label}…"
        )
    else:
        start_text = f"▶️ شروع پردازش {platform_label}…"
    # Carrying the main-menu keyboard on the start banner is what takes the
    # requester back to the main menu right after tapping "✅ بله"/"❌ خیر"
    # (or a platform button): without it, the بله/خیر keyboard would stay on
    # screen for the whole run, until the final report finally replaced it.
    await broadcast_message_with_retry(
        context.bot,
        chat_ids=recipients,
        text=start_text,
        reply_markup=build_main_menu_keyboard(),
    )
    if settings.dry_run:
        await broadcast_message_with_retry(
            context.bot,
            chat_ids=recipients,
            text=format_dry_run_banner(platform_display_name(platform)),
        )

    # Every result as it lands, so a partial report can be built if the run
    # is stopped or fails before service.run() returns its summaries.
    collected: list[UpdateResult] = []

    def on_products_loaded(total: int) -> None:
        progress.total = total

    def on_product_start(product: Product) -> None:
        progress.current_product_name = product.name

    def on_round_start(round_no: int, product_count: int) -> None:
        progress.start_round(round_no, product_count)

    def on_result(result: UpdateResult) -> None:
        progress.record(result)
        if progress.round_no > 1:
            # A retried product replaces its earlier entry, so a partial
            # report (stop/crash) lists each product once, with its newest
            # outcome. `is` (not ==) so same-named sheet rows stay separate.
            for i in range(len(collected) - 1, -1, -1):
                if collected[i].product is result.product:
                    collected[i] = result
                    return
        collected.append(result)

    def should_cancel() -> bool:
        return progress.cancel_requested

    # Kept in the state DB while it runs, so a restart continues it (see
    # resume_interrupted_runs).
    if apply_checked:
        resume_kind = "apply_checked"
    elif batch_after is not None:
        resume_kind = "batch"
    elif retry_product_ids is not None:
        resume_kind = "retry"
    else:
        resume_kind = "run"
    resume = ResumeInfo(
        chat_id=chat_id,
        kind=resume_kind,
        batch_after=tuple(batch_after or ()),
        replaces=resume_replaces,
        channel=_channel(context.application),
    )

    try:
        try:
            if retry_product_ids is not None:
                retry_summary = await asyncio.to_thread(
                    service.rerun_specific_products,
                    platform,
                    retry_product_ids,
                    triggered_by=triggered_by,
                    on_products_loaded=on_products_loaded,
                    on_product_start=on_product_start,
                    on_result=on_result,
                    on_round_start=on_round_start,
                    should_cancel=should_cancel,
                    resume=resume,
                    **({"require_check_eligible": True} if apply_checked else {}),
                )
                summaries = {platform: retry_summary}
            else:
                summaries = await asyncio.to_thread(
                    service.run,
                    [platform],
                    triggered_by=triggered_by,
                    on_products_loaded=on_products_loaded,
                    on_product_start=on_product_start,
                    on_result=on_result,
                    on_round_start=on_round_start,
                    should_cancel=should_cancel,
                    resume=resume,
                )
        finally:
            # Always release this specific job, whether it finished, was
            # cancelled, or raised. Passing `progress` (rather than just
            # `platform`) matters when a parallel run was confirmed: it
            # ensures only this job is cleared, leaving any other job still
            # running for the same platform untouched.
            job_manager.finish(platform, progress)
    except Exception:  # noqa: BLE001 - one product's error boundary is inside
        # PriceUpdateService itself; this only catches something outside
        # that (e.g. the sheet source failing to load at all).
        logger.exception("Manual run for platform '%s' failed unexpectedly", platform)
        # The unexpected-error notice must only reach ADMIN_CHAT_ID — regular
        # team members must not see error text (the final report below,
        # sent to everyone including admin, never contains error text
        # either way — see format_final_digikala_report). Fall back to the
        # full recipient list only when no admin is configured, so someone
        # still finds out the run stopped (unchanged pre-existing behavior).
        error_recipients = (
            [settings.admin_chat_id] if settings.admin_chat_id is not None else recipients
        )
        await broadcast_message_with_retry(
            context.bot,
            chat_ids=error_recipients,
            text=(
                "❌ اجرا با خطای غیرمنتظره متوقف شد.\n\n"
                f"تعداد پردازش‌شده:\n{progress.processed}"
            ),
            reply_markup=build_main_menu_keyboard(),
        )
        if collected:
            await _send_final_report(
                context,
                recipients,
                summary=_summary_from_results(platform, triggered_by, collected),
                platform=platform,
                dry_run=settings.dry_run,
                interrupted_note=(
                    "❌ اجرا با خطا متوقف شد؛ این گزارش فقط شامل محصولات پردازش‌شده تا آن لحظه است."
                ),
            )
        return

    if progress.cancel_requested:
        await broadcast_message_with_retry(
            context.bot,
            chat_ids=recipients,
            text=format_stopped_message(progress.processed),
            reply_markup=build_main_menu_keyboard(),
        )
        if collected:
            await _send_final_report(
                context,
                recipients,
                summary=_summary_from_results(platform, triggered_by, collected),
                platform=platform,
                dry_run=settings.dry_run,
                interrupted_note=(
                    "⏹ اجرا توسط کاربر متوقف شد؛ این گزارش فقط شامل محصولات پردازش‌شده تا آن لحظه است."
                ),
            )
        return

    summary = summaries.get(platform) or _summary_from_results(platform, triggered_by, collected)
    if resumed:
        retry_scope_note = "🔄 این گزارش فقط کالاهای ادامه‌یافته بعد از ریستارت را شامل می‌شود."
    elif apply_checked:
        retry_scope_note = format_apply_checked_scope_note(
            len(summary.results),
            check_failed_total=(check_totals or {}).get("failed"),
            check_unread=(check_totals or {}).get("unread"),
        )
    else:
        retry_scope_note = (
            format_retry_failed_scope_note(retry_failed_count, retry_unchecked_count)
            if retry_product_ids is not None
            and retry_failed_count is not None
            and retry_unchecked_count is not None
            else None
        )
    await _send_final_report(
        context,
        recipients,
        summary=summary,
        platform=platform,
        dry_run=settings.dry_run,
        interrupted_note=retry_scope_note,
    )