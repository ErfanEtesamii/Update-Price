"""The "🤖 فرایند اتوماتیک" panel: one button per platform runs the whole
price-correction pipeline without any further tapping:

  1. 🔍 check   - read every live price, compare with the Google sheet, record the
                  differences (Excel report).
  2. 💰 update  - change the price of exactly the products that differ.
  3. 🎫 tickets - (DigiKala only) products the platform capped get a reference-price
                  ticket; wait up to 10 minutes; approved ones are re-priced, the ones
                  still waiting / rejected are listed in the Excel report.
  4. 🔍 recheck - read everything again and send the final report.

Each stage reports to the chat (a live card that is edited in place, plus the
normal run reports of the stages that reuse the manual flows) and the Excel
workbook is re-sent after the check, after the tickets and at the end.

This module only orchestrates; it re-uses the manual flows in handlers.py
(imported lazily, handlers.py imports this module).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

AUTO_RUNS_KEY = "auto_runs"  # bot_data: platform -> AutoRun (only while running)
AUTO_LAST_KEY = "auto_last"  # bot_data: platform -> last finished summary text

TICKET_WAIT_SECONDS = 600.0  # "wait 10 minutes for DigiKala's verdict"
_CARD_REFRESH_SECONDS = 8.0

STAGE_CHECK = "check"
STAGE_UPDATE = "update"
STAGE_TICKETS = "tickets"
STAGE_RECHECK = "recheck"

_STAGE_TITLES = {
    STAGE_CHECK: "چک قیمت (شیت ↔ پلتفرم)",
    STAGE_UPDATE: "تغییر قیمت مغایرها",
    STAGE_TICKETS: "ثبت تیکت قیمت مرجع",
    STAGE_RECHECK: "چک نهایی",
}
_ICONS = {"todo": "⬜", "run": "⏳", "done": "✅", "skip": "➖", "fail": "❌", "stop": "⏹"}


@dataclass
class Stage:
    key: str
    status: str = "todo"  # todo | run | done | skip | fail | stop
    note: str = ""


@dataclass
class AutoRun:
    platform: str
    label: str
    chat_id: int
    started_at: float = field(default_factory=time.monotonic)
    cancel_requested: bool = False
    finished: bool = False
    stages: list[Stage] = field(default_factory=list)
    # Data collected for the Excel report.
    first_mismatches: list[dict] = field(default_factory=list)
    first_ids: list[str] = field(default_factory=list)  # internal ids the first check found different
    final_mismatches: list[dict] = field(default_factory=list)
    pending: list[dict] = field(default_factory=list)  # waiting for DigiKala's verdict
    rejected: list[dict] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    live: Any = None  # callable returning the live note of the running stage
    user_id: int | None = None
    triggered_by: str = "telegram:unknown"
    after: list[str] = field(default_factory=list)  # platforms queued behind this one
    resumed: bool = False  # continued after a bot restart
    pre_note: str = ""  # shown under the title (e.g. the panel login at the start)
    panel_ok: bool = True  # False: DigiKala panel login failed, so no tickets can be filed

    def stage(self, key: str) -> Stage:
        return next(s for s in self.stages if s.key == key)


def new_run(
    platform: str,
    label: str,
    chat_id: int,
    *,
    user_id: int | None = None,
    triggered_by: str = "telegram:unknown",
    after: list[str] | None = None,
) -> AutoRun:
    keys = [STAGE_CHECK, STAGE_UPDATE]
    if platform.startswith("digikala"):
        keys.append(STAGE_TICKETS)
    keys.append(STAGE_RECHECK)
    return AutoRun(
        platform=platform,
        label=label,
        chat_id=chat_id,
        stages=[Stage(k) for k in keys],
        user_id=user_id,
        triggered_by=triggered_by,
        after=list(after or []),
    )


def active_runs(context) -> dict[str, AutoRun]:
    return context.application.bot_data.setdefault(AUTO_RUNS_KEY, {})


def request_stop_all(context) -> bool:
    runs = active_runs(context)
    for run in runs.values():
        run.cancel_requested = True
    return bool(runs)


# -- Messages -----------------------------------------------------------------------


def _minutes(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} ثانیه"
    return f"{seconds // 60} دقیقه و {seconds % 60} ثانیه"


def format_card(run: AutoRun, *, title: str = "فرایند اتوماتیک") -> str:
    lines = [f"🤖 {title} ┃ {run.label}", "━━━━━━━━━━━━━━"]
    if run.pre_note:
        lines.append(f"🔐 {run.pre_note}")
    for number, stage in enumerate(run.stages, start=1):
        lines.append(f"{_ICONS[stage.status]} {number}) {_STAGE_TITLES[stage.key]}")
        note = stage.note
        if stage.status == "run" and run.live is not None:
            with contextlib.suppress(Exception):
                note = run.live() or note
        if note:
            lines.append(f"   ↳ {note}")
    lines.append("━━━━━━━━━━━━━━")
    lines.append(f"⏱ زمان سپری‌شده: {_minutes(time.monotonic() - run.started_at)}")
    return "\n".join(lines)


def format_final_message(run: AutoRun, *, stopped: bool, failed: str | None) -> str:
    c = run.counts
    head = "⏹ فرایند اتوماتیک متوقف شد" if stopped else "🏁 گزارش نهایی فرایند اتوماتیک"
    if failed and not stopped:
        head = "⚠️ فرایند اتوماتیک ناتمام ماند"
    lines = [f"{head} ┃ {run.label}", "━━━━━━━━━━━━━━"]
    if failed:
        lines += [f"❗ {failed}", ""]
    if "checked" in c:
        lines.append(
            f"🔍 چک اولیه: {c['checked']} کالا بررسی شد؛ {c.get('first_mismatch', 0)} کالا مغایر بود"
        )
    if STAGE_UPDATE in {s.key for s in run.stages} and "updated" in c:
        lines.append(f"💰 تغییر قیمت: {c['updated']} کالا اعمال شد")
    if _has(run, STAGE_TICKETS) and run.stage(STAGE_TICKETS).status in {"done", "fail", "stop"}:
        lines.append(
            f"🎫 تیکت: {c.get('tickets_approved', 0)} تأیید و اعمال، "
            f"{len(run.pending)} در انتظار، {len(run.rejected)} ردشده"
        )
    if "rechecked" in c:
        lines += [
            "",
            f"📊 وضعیت نهایی: {c['final_match']} از {c['rechecked']} کالا مطابق شیت",
            f"   ❌ مغایر: {c['final_mismatch']}   ⚠️ خطای خواندن: {c.get('final_error', 0)}",
        ]
    if run.pending:
        lines += ["", f"🕓 منتظر تأیید دیجی‌کالا ({len(run.pending)})"]
        lines += [f"▫️ {r['name']}" for r in run.pending[:25]]
        if len(run.pending) > 25:
            lines.append(f"… و {len(run.pending) - 25} مورد دیگر (در اکسل)")
        lines.append("💡 بعداً «🎫 نتیجه‌ی تیکت‌ها» را بزنید؛ تیکت دوباره ثبت نمی‌شود.")
    if run.rejected:
        lines += ["", f"🚫 ردشده توسط دیجی‌کالا ({len(run.rejected)})"]
        reasons: dict[str, list[str]] = {}
        for r in run.rejected:
            reasons.setdefault(r["reason"], []).append(r["name"])
        for reason, names in reasons.items():
            lines.append(f"📌 {len(names)} کالا — {reason}")
            lines += [f"▫️ {n}" for n in names[:10]]
            if len(names) > 10:
                lines.append(f"… و {len(names) - 10} مورد دیگر")
    elif not run.pending and c.get("final_mismatch", 1) == 0:
        lines += ["", "✅ همه‌ی کالاها با شیت یکی هستند."]
    lines += ["", f"⏱ مدت کل: {_minutes(time.monotonic() - run.started_at)}"]
    return "\n".join(lines)


def _has(run: AutoRun, key: str) -> bool:
    return any(s.key == key for s in run.stages)


def format_status(context) -> str:
    runs = active_runs(context)
    last: dict[str, str] = context.application.bot_data.get(AUTO_LAST_KEY, {})
    if not runs and not last:
        return "ℹ️ هنوز فرایند اتوماتیکی اجرا نشده است. یک پلتفرم را انتخاب کنید."
    parts: list[str] = []
    for run in runs.values():
        parts.append(format_card(run, title="در حال اجرا"))
    for platform, text in last.items():
        if platform not in runs:
            parts.append("🗂 آخرین اجرای تمام‌شده\n" + text)
    return "\n\n".join(parts)


# -- Excel report -------------------------------------------------------------------


def build_workbook(run: AutoRun, path: Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = Workbook()
    header_fill = PatternFill("solid", fgColor="305496")

    def sheet(title: str, headers: list[str], rows: list[list], widths: list[int], first: bool = False):
        ws = wb.active if first else wb.create_sheet()
        ws.title = title
        ws.sheet_view.rightToLeft = True
        ws.append(headers)
        for cell in ws[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center")
        for row in rows:
            ws.append(row)
        for letter, width in zip("ABCDEFG", widths, strict=False):
            ws.column_dimensions[letter].width = width
        for row in ws.iter_rows(min_row=2):
            for cell in row:
                if isinstance(cell.value, int) and not isinstance(cell.value, bool):
                    cell.number_format = "#,##0"
        ws.freeze_panes = "A2"

    def price_rows(items: list[dict]) -> list[list]:
        return [[i["name"], i["ref"], i["sheet"], i["platform"], i.get("note", "")] for i in items]

    price_headers = ["نام کالا", "کد/لینک پلتفرم", "قیمت شیت (تومان)", "قیمت پلتفرم (تومان)", "توضیح"]
    price_widths = [45, 28, 18, 20, 45]
    sheet("مغایرت‌های چک اولیه", price_headers, price_rows(run.first_mismatches), price_widths, first=True)
    sheet("مغایرت‌های باقی‌مانده", price_headers, price_rows(run.final_mismatches), price_widths)
    waiting = [[i["name"], i["ref"], "در انتظار تأیید دیجی‌کالا", ""] for i in run.pending]
    rejected = [[i["name"], i["ref"], "ردشده", i["reason"]] for i in run.rejected]
    sheet(
        "وضعیت تیکت‌ها", ["نام کالا", "کد/لینک پلتفرم", "وضعیت", "دلیل"], waiting + rejected, [45, 28, 28, 70]
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def _mismatch_rows(entries, platform: str) -> list[dict]:
    rows = []
    for e in entries:
        current = e.current_price
        sheet_price = e.target_price if e.target_price is not None else e.expected_price
        rows.append(
            {
                "name": e.product.name,
                "ref": str(e.product.platform_ref(platform) or ""),
                "sheet": sheet_price // 10 if sheet_price is not None else None,
                "platform": current // 10 if current is not None else None,
                "note": "پلتفرم گران‌تر از شیت" if (e.difference or 0) > 0 else "پلتفرم ارزان‌تر از شیت",
                "id": e.product.internal_id,
            }
        )
    return rows


# -- Persistence (survives a bot restart) -------------------------------------------

_COMPLETE = {"done", "skip", "fail", "stop"}


def _data_dir(context) -> Path:
    return context.application.bot_data["settings"].data_dir


def snapshot(run: AutoRun) -> dict:
    return {
        "saved_at": time.time(),
        "platform": run.platform,
        "chat_id": run.chat_id,
        "user_id": run.user_id,
        "triggered_by": run.triggered_by,
        "after": list(run.after),
        "stages": [[s.key, s.status, s.note] for s in run.stages],
        "first_ids": list(run.first_ids),
        "first_mismatches": run.first_mismatches,
        "final_mismatches": run.final_mismatches,
        "pending": run.pending,
        "rejected": run.rejected,
        "counts": {k: v for k, v in run.counts.items() if isinstance(v, int)},
    }


def run_from_snapshot(state: dict, label: str) -> AutoRun:
    run = new_run(
        state["platform"],
        label,
        int(state["chat_id"]),
        user_id=state.get("user_id"),
        triggered_by=state.get("triggered_by") or "telegram:unknown",
        after=state.get("after") or [],
    )
    saved = {key: (status, note) for key, status, note in state.get("stages", [])}
    for stage in run.stages:
        if stage.key in saved:
            stage.status, stage.note = saved[stage.key]
    run.first_ids = list(state.get("first_ids") or [])
    run.first_mismatches = list(state.get("first_mismatches") or [])
    run.final_mismatches = list(state.get("final_mismatches") or [])
    run.pending = list(state.get("pending") or [])
    run.rejected = list(state.get("rejected") or [])
    run.counts = dict(state.get("counts") or {})
    run.resumed = True
    return run


def _persist(context, run: AutoRun) -> None:
    from faraz_honar.update import auto_state_store as store

    store.save(_data_dir(context), snapshot(run), _channel(context.application))


def _channel(application) -> str:
    settings = application.bot_data.get("settings")
    return getattr(settings, "channel", "telegram")


def owns_queue(application, queue) -> bool:
    """True when this cut-off price run belongs to an automatic process that will
    continue it itself (so the generic resume must not start it a second time)."""
    from faraz_honar.update import auto_state_store as store

    settings = application.bot_data.get("settings")
    if settings is None or queue.kind != "apply_checked":
        return False
    state = store.load(settings.data_dir, _channel(application))
    if not state or state.get("platform") != queue.platform:
        return False
    stages = {key: status for key, status, _note in state.get("stages", [])}
    return stages.get(STAGE_UPDATE) == "run"


# -- Orchestration ------------------------------------------------------------------

MAX_RESUME_AGE_SECONDS = 12 * 3600
LOCK_WAIT_SECONDS = 600.0  # another job (manual run, hourly recheck) may hold the platform
LOCK_POLL_SECONDS = 5.0


class _Stopped(Exception):
    """The person pressed ⏹ (checked between stages)."""


class _Busy(Exception):
    """Another job owns this platform and did not let go in time."""


def _todo(run: AutoRun, key: str) -> bool:
    return _has(run, key) and run.stage(key).status not in _COMPLETE


async def start_auto(context, chat_id: int, platforms: list[str], user_id: int | None) -> list[str]:
    """Launches the pipeline (platforms one after another). Returns the platforms
    that were refused because an automatic run for them is already going."""
    from faraz_honar.telegram_bot import handlers as h

    runs = active_runs(context)
    accepted = [p for p in platforms if p not in runs]
    refused = [p for p in platforms if p in runs]
    if not accepted:
        return refused
    triggered_by = f"telegram:{user_id}" if user_id is not None else "telegram:unknown"
    chain = [
        new_run(
            p,
            h.platform_button_label(p),
            chat_id,
            user_id=user_id,
            triggered_by=triggered_by,
            after=accepted[i + 1 :],
        )
        for i, p in enumerate(accepted)
    ]
    for run in chain:  # reserve now, so a second tap cannot start a duplicate
        runs[run.platform] = run
    h._spawn(context, _sequence(context, chain))
    return refused


async def _sequence(context, chain: list[AutoRun]) -> None:
    runs = active_runs(context)
    for run in chain:
        if runs.get(run.platform) is not run:
            continue
        if run.cancel_requested:
            runs.pop(run.platform, None)
            continue
        await run_pipeline(context, run)


async def resume_auto_process(application) -> None:
    """post_init hook: continues an automatic process that a restart/crash cut off,
    from the stage it was in. A process the person stopped, or one that finished,
    leaves no state file and is never resumed."""
    from types import SimpleNamespace

    from faraz_honar.telegram_bot import handlers as h
    from faraz_honar.update import auto_state_store as store

    settings = application.bot_data.get("settings")
    service = application.bot_data.get("service")
    if settings is None or service is None:
        return
    channel = _channel(application)
    state = store.load(settings.data_dir, channel)
    if not state:
        return
    chat_id = state.get("chat_id")
    saved_at = state.get("saved_at")
    age = time.time() - float(saved_at) if saved_at else 0.0
    if age > MAX_RESUME_AGE_SECONDS:
        # Down for so long that the sheet and the platforms have moved on: a fresh
        # start is the safe choice, not a continuation of stale findings.
        store.clear(settings.data_dir, channel)
        if chat_id is not None:
            with contextlib.suppress(Exception):
                await application.bot.send_message(
                    chat_id=chat_id,
                    text=(
                        "ℹ️ فرایند اتوماتیکِ نیمه‌تمام بیش از 12 ساعت قدیمی بود و ادامه داده نشد؛ "
                        "در صورت نیاز دوباره از «🤖 فرایند اتوماتیک» شروع کنید."
                    ),
                )
        return
    queue = [state["platform"], *(state.get("after") or [])]
    valid = [p for p in queue if p in service.available_platforms]
    if chat_id is None or not valid:
        store.clear(settings.data_dir, channel)
        return
    context = SimpleNamespace(application=application, bot=application.bot, user_data={})
    chain: list[AutoRun] = []
    for i, platform in enumerate(valid):
        if platform == state["platform"]:
            run = run_from_snapshot(state, h.platform_button_label(platform))
            run.after = valid[i + 1 :]
        else:
            run = new_run(
                platform,
                h.platform_button_label(platform),
                int(chat_id),
                user_id=state.get("user_id"),
                triggered_by=state.get("triggered_by") or "telegram:unknown",
                after=valid[i + 1 :],
            )
        chain.append(run)
    runs = active_runs(context)
    for run in chain:
        runs[run.platform] = run
    logger.info("Resuming the automatic process: %s", [r.platform for r in chain])
    application.create_task(_sequence(context, chain))


async def run_pipeline(context, run: AutoRun) -> None:
    from faraz_honar.telegram_bot import handlers as h
    from faraz_honar.telegram_bot.keyboards import build_auto_keyboard
    from faraz_honar.telegram_bot.sending import broadcast_long_message_with_retry
    from faraz_honar.update import auto_state_store as store

    runs = active_runs(context)
    card = h._ProgressCard(context.bot, run.chat_id)
    failed: str | None = None
    stopped = False

    async def refresh() -> None:
        await card.show(format_card(run))

    async def ticker() -> None:
        while True:
            await asyncio.sleep(_CARD_REFRESH_SECONDS)
            await refresh()

    _persist(context, run)
    if run.resumed:
        first_open = next((n for n, s in enumerate(run.stages, 1) if s.status not in _COMPLETE), None)
        where = f"از مرحله‌ی {first_open}" if first_open else "برای گزارش نهایی"
        await context.bot.send_message(
            chat_id=run.chat_id,
            text=f"🔄 فرایند اتوماتیک ┃ {run.label}\nبعد از ریستارت ربات {where} ادامه پیدا می‌کند.",
        )
    ticker_task = asyncio.create_task(ticker())
    try:
        await refresh()
        if _todo(run, STAGE_TICKETS):
            await _preflight_login(h, context, run)
            await refresh()
        if _todo(run, STAGE_CHECK):
            await _stage_check(h, context, run, card, final=False)
        if _todo(run, STAGE_UPDATE):
            await _stage_update(h, context, run)
        if _todo(run, STAGE_TICKETS):
            await _stage_tickets(h, context, run)
        if _todo(run, STAGE_RECHECK):
            await _stage_check(h, context, run, card, final=True)
    except _Stopped:
        stopped = True
    except _Busy as exc:
        failed = str(exc)
    except Exception as exc:  # noqa: BLE001 - always tell the person what happened
        logger.exception("Automatic process for %s failed", run.platform)
        failed = f"خطای غیرمنتظره: {exc}"
    finally:
        # NOTE: no state-file cleanup here. A shutdown cancels this task and must leave
        # the file for the next start; it is removed below, only on a normal end.
        ticker_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await ticker_task
        for stage in run.stages:
            if stage.status == "run":
                stage.status = "stop" if (stopped or run.cancel_requested) else "fail"
                if failed and not stopped:
                    stage.note = failed
        run.live = None
        run.finished = True
        runs.pop(run.platform, None)

    if stopped or not run.after:
        store.clear(_data_dir(context), _channel(context.application))
    await refresh()
    final_text = format_final_message(run, stopped=stopped, failed=failed)
    context.application.bot_data.setdefault(AUTO_LAST_KEY, {})[run.platform] = final_text
    await broadcast_long_message_with_retry(
        context.bot,
        chat_ids=[run.chat_id],
        text=final_text,
        reply_markup=build_auto_keyboard(_platforms(context)),
    )
    await _send_workbook(h, context, run, caption=f"📎 گزارش اکسل فرایند اتوماتیک ┃ {run.label}")


def _platforms(context) -> list[str]:
    service = context.application.bot_data["service"]
    return list(service.available_platforms)


async def _send_workbook(h, context, run: AutoRun, *, caption: str) -> None:
    try:
        settings = h._settings(context)
        name = f"auto_{run.platform}_{h._jalali_date_now()}_{datetime.now(UTC).strftime('%H%M%S')}.xlsx"
        path = await asyncio.to_thread(build_workbook, run, h._exports_dir(settings) / name)
        with path.open("rb") as handle:
            await context.bot.send_document(chat_id=run.chat_id, document=handle, caption=caption)
    except Exception:  # noqa: BLE001 - the Excel is a convenience, never fatal
        logger.exception("Could not send the automatic-process workbook")


async def _preflight_login(h, context, run: AutoRun) -> None:
    """DigiKala needs a logged-in seller panel for the ticket stage. Check it NOW and ask for
    the SMS code right away (instead of stalling in the middle of the process, minutes later)."""
    run.pre_note = "بررسی ورود به پنل دیجی‌کالا…"
    run.panel_ok = await h._ensure_panel_login(context, run.chat_id, run.platform)
    if run.cancel_requested:
        _uncancel()
    _guard(run)
    run.pre_note = (
        "پنل دیجی‌کالا وارد شده است ✔️"
        if run.panel_ok
        else "ورود به پنل انجام نشد؛ چک و تغییر قیمت انجام می‌شود ولی تیکتی ثبت نمی‌شود"
    )


def _guard(run: AutoRun) -> None:
    if run.cancel_requested:
        raise _Stopped


def _uncancel() -> None:
    """A Stop may cancel the task that is awaiting a reference job; that job swallows the
    cancellation, so clear it here or later awaits of this task would misbehave."""
    task = asyncio.current_task()
    if task is not None and hasattr(task, "uncancel"):
        while task.cancelling():
            task.uncancel()


async def _acquire(h, context, run: AutoRun, stage: Stage):
    """The platform's job lock, waiting (visibly) while a manual run or the hourly recheck
    holds it, instead of abandoning the whole process on the first refusal."""
    job_manager = h._job_manager(context)
    waited = 0.0
    previous = stage.note
    while True:
        progress = job_manager.try_start(run.platform, triggered_by=run.triggered_by)
        if progress is not None:
            stage.note = previous
            return progress
        _guard(run)
        if waited >= LOCK_WAIT_SECONDS:
            raise _Busy(
                "این پلتفرم بیش از 10 دقیقه توسط اجرای دیگری اشغال بود؛ بعد از پایان آن دوباره امتحان کنید."
            )
        stage.note = "⏳ منتظر پایان اجرای دیگرِ همین پلتفرم…"
        await asyncio.sleep(LOCK_POLL_SECONDS)
        waited += LOCK_POLL_SECONDS


async def _stage_check(h, context, run: AutoRun, card, *, final: bool) -> None:
    key = STAGE_RECHECK if final else STAGE_CHECK
    stage = run.stage(key)
    _guard(run)
    stage.status = "run"
    stage.note = "در حال خواندن شیت…"
    _persist(context, run)
    await card.show(format_card(run))

    service = h._service(context)
    job_manager = h._job_manager(context)
    products = await asyncio.to_thread(service.product_source.fetch_products)
    selections = service.plan_price_check([run.platform], products)
    selection = selections.get(run.platform)
    if selection is None:
        stage.status = "skip"
        stage.note = "کالایی برای چک وجود ندارد"
        if final:
            run.counts.update(rechecked=0, final_match=0, final_mismatch=0)
        else:
            run.counts.update(checked=0, first_mismatch=0)
        _persist(context, run)
        return
    progress = await _acquire(h, context, run, stage)
    progress.kind = "check"
    progress.total = len(selection.products)

    def on_start(_platform, product) -> None:
        progress.current_product_name = product.name

    def on_entry(entry) -> None:
        from faraz_honar.update.price_check import CheckStatus

        progress.processed += 1
        if entry.status is CheckStatus.MATCH:
            progress.success += 1
        elif entry.status is CheckStatus.MISMATCH:
            progress.mismatched += 1
        else:
            progress.failed += 1

    run.live = lambda: (
        f"{progress.processed} از {progress.total} بررسی شد · "
        f"{progress.mismatched} مغایر · {progress.failed} خطا"
    )
    try:
        results = await asyncio.to_thread(
            service.check_prices,
            {run.platform: selection},
            on_product_start=on_start,
            on_entry=on_entry,
            should_cancel=lambda _p: progress.cancel_requested or run.cancel_requested,
        )
    finally:
        job_manager.finish(run.platform, progress)
        run.live = None
    result = results[run.platform]
    if result.cancelled or run.cancel_requested:
        stage.status = "stop"
        raise _Stopped
    if result.platform_error:
        stage.status = "fail"
        stage.note = result.platform_error
        raise _Busy(f"چک قیمت ناموفق بود: {result.platform_error}")

    mismatched = result.mismatched
    if final:
        run.counts.update(
            rechecked=len(result.entries),
            final_match=len(result.matched),
            final_mismatch=len(mismatched),
            final_error=len(result.errors),
        )
        rows = _mismatch_rows(mismatched, run.platform)
        waiting = {r["id"] for r in run.pending}
        rejected = {r["id"]: r for r in run.rejected}
        for row in rows:
            if row["id"] in waiting:
                row["note"] = "تیکت ثبت شده؛ منتظر تأیید دیجی‌کالا"
            elif row["id"] in rejected:
                row["note"] = "تیکت ردشده: " + rejected[row["id"]]["reason"]
        run.final_mismatches = rows
        stage.note = f"{len(result.matched)} مطابق · {len(mismatched)} مغایر · {len(result.errors)} خطا"
    else:
        run.counts.update(checked=len(result.entries), first_mismatch=len(mismatched))
        run.first_mismatches = _mismatch_rows(mismatched, run.platform)
        run.first_ids = list(dict.fromkeys(e.product.internal_id for e in mismatched))
        stage.note = (
            f"{len(result.entries)} کالا بررسی شد · {len(mismatched)} مغایر · "
            f"{len(result.errors)} خطای خواندن"
        )
    stage.status = "done"
    _persist(context, run)
    await card.show(format_card(run))
    if not final:
        await _send_workbook(
            h, context, run, caption=f"📎 نتیجه‌ی چک اولیه ┃ {run.label} — {len(mismatched)} مغایرت"
        )


async def _stage_update(h, context, run: AutoRun) -> None:
    stage = run.stage(STAGE_UPDATE)
    _guard(run)
    resuming = run.resumed and stage.status == "run"  # cut off in the middle of this stage
    ids = list(run.first_ids)
    queue = None
    if resuming:
        service = h._service(context)
        open_queues = await asyncio.to_thread(
            service.state_repository.list_open_queues, _channel(context.application)
        )
        queue = next(
            (q for q in open_queues if q.platform == run.platform and q.kind == "apply_checked"), None
        )
        if queue is not None:
            ids = list(queue.product_ids)
    if not ids:
        stage.status = "skip"
        stage.note = "مغایرتی نبود؛ نیازی به تغییر قیمت نیست"
        run.counts["updated"] = 0
        _persist(context, run)
        return
    stage.status = "run"
    _persist(context, run)
    progress = await _acquire(h, context, run, stage)
    run.live = lambda: (
        f"{progress.processed} از {progress.total or len(ids)} · "
        f"{progress.success} موفق · {progress.capped} محدودشده · {progress.failed} ناموفق"
    )
    context.application.bot_data["last_platform"] = run.platform
    extra = {"resumed": True, "resume_replaces": queue.queue_id} if queue is not None else {}
    try:
        await h._execute_run(
            context,
            run.chat_id,
            run.platform,
            progress,
            run.triggered_by,
            retry_product_ids=ids,
            apply_checked=True,
            **extra,
        )
    finally:
        run.live = None
    run.counts["updated"] = run.counts.get("updated", 0) + progress.success
    stage.note = (
        f"{progress.success} موفق · {progress.capped} محدودشده (برای تیکت) · {progress.failed} ناموفق"
    )
    if progress.cancel_requested or run.cancel_requested:
        stage.status = "stop"
        raise _Stopped
    stage.status = "done"
    _persist(context, run)


def _merge(existing: list[dict], new: list[dict]) -> list[dict]:
    seen = {r["id"] for r in existing}
    return existing + [r for r in new if r["id"] not in seen]


async def _stage_tickets(h, context, run: AutoRun) -> None:
    from faraz_honar.update import reference_ticket_store as ticket_store

    stage = run.stage(STAGE_TICKETS)
    _guard(run)
    if not run.panel_ok:
        stage.status = "fail"
        stage.note = "ورود به پنل دیجی‌کالا انجام نشد؛ تیکتی ثبت نشد"
        _persist(context, run)
        return
    service = h._service(context)
    settings = h._settings(context)
    platform = run.platform
    capped = await asyncio.to_thread(service.state_repository.list_capped_products, platform)
    saved_tickets = ticket_store.load(settings.data_dir, platform)
    if not capped and not saved_tickets:
        stage.status = "skip"
        stage.note = "کالای محدودشده‌ای نیست"
        _persist(context, run)
        return
    stage.status = "run"
    _persist(context, run)

    # Tickets filed earlier (previous run, manual button, before a restart) may still be
    # waiting: read their verdicts first (re-pricing the approved ones) and never file a
    # second ticket for a product that already has one under review.
    waiting_ids: set[str] = set()
    approved = 0
    if saved_tickets:
        stage.note = f"خواندن نتیجه‌ی {len(saved_tickets)} تیکت قبلی…"
        previous: dict = {}
        await h._run_reference_job(
            context,
            run.chat_id,
            platform,
            [],
            run.user_id,
            reprice=True,
            check_tickets=True,
            result_sink=previous,
        )
        if run.cancel_requested:
            _uncancel()
        _guard(run)
        prev = previous.get("result")
        if prev is None:
            stage.status = "fail"
            stage.note = "نتیجه‌ی تیکت‌های قبلی خوانده نشد؛ برای جلوگیری از تیکت تکراری، تیکت جدیدی ثبت نشد"
            _persist(context, run)
            return
        approved += len(prev.retry_product_ids)
        waiting_ids = {c.internal_id for c in prev.pending}
        run.pending = _merge(
            run.pending,
            [{"id": c.internal_id, "name": c.name, "ref": f"DKP-{c.dkp_product_id}"} for c in prev.pending],
        )
        capped = await asyncio.to_thread(service.state_repository.list_capped_products, platform)

    plan = None
    if capped:
        stage.note = f"بررسی {len(capped)} کالای محدودشده و بازه‌ی مجاز قیمت…"
        try:
            _cands, _skipped, plan, _n_capped, _names = await asyncio.to_thread(
                h._prepare_reference_plan, service, platform, settings.data_dir
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Automatic process: reference planning failed for %s", platform)
            stage.status = "fail"
            stage.note = f"برنامه‌ریزی تیکت ناموفق بود: {exc}"
            _persist(context, run)
            return
        _guard(run)

    needs = [c for c in (plan.needs_ticket if plan else []) if c.candidate.internal_id not in waiting_ids]
    sink: dict = {}
    if needs:
        stage.note = f"ثبت تیکت برای {len(needs)} کالا و انتظار تا 10 دقیقه برای تأیید…"
        await h._run_reference_job(
            context,
            run.chat_id,
            platform,
            needs,
            run.user_id,
            reprice=True,
            wait_seconds=TICKET_WAIT_SECONDS,
            result_sink=sink,
        )
        if run.cancel_requested:
            _uncancel()
    result = sink.get("result")
    if result is not None:
        approved += len(result.retry_product_ids)
        run.pending = _merge(
            run.pending,
            [{"id": c.internal_id, "name": c.name, "ref": f"DKP-{c.dkp_product_id}"} for c in result.pending],
        )
        run.rejected = _merge(
            run.rejected,
            [
                {"id": c.internal_id, "name": c.name, "ref": f"DKP-{c.dkp_product_id}", "reason": reason}
                for c, reason in result.rejected
            ],
        )
    run.counts["tickets_approved"] = approved
    unplannable = len(plan.unplannable) if plan else 0
    if needs and result is None:
        stage.status = "fail"
        stage.note = "تیکت ثبت نشد (ورود به پنل یا ثبت تیکت ناموفق بود)"
    else:
        stage.status = "done"
        stage.note = (
            f"{approved} تأیید و اعمال · {len(run.pending)} در انتظار · {len(run.rejected)} ردشده"
            if (needs or saved_tickets)
            else "نیازی به تیکت نبود"
        )
        if unplannable:
            stage.note += f" · {unplannable} کالا بازه‌ی مجاز قیمتشان خوانده نشد"
    _persist(context, run)

    direct = [c.internal_id for c in plan.direct_ok] if plan else []
    if direct and not run.cancel_requested:
        progress = h._job_manager(context).try_start(platform, triggered_by=run.triggered_by)
        if progress is not None:
            await h._execute_run(
                context,
                run.chat_id,
                platform,
                progress,
                run.triggered_by,
                retry_product_ids=direct,
                apply_checked=True,
            )
    await _send_workbook(h, context, run, caption=f"📎 وضعیت تیکت‌ها ┃ {run.label}")
    _guard(run)
