"""Application entrypoint.

Run with: python -m faraz_honar.main

Wires: product source (Google Sheets, or a local CSV fallback for
dev/testing) -> platform registry -> state repository -> update service ->
Telegram bot AND (if configured) a second, parallel Bale bot, both sharing
that same service/state repository and the same PlatformJobManager, so a
run started from either bot is visible to, and mutually exclusive with,
the other -> hourly recheck job(s) -> starts polling both.

Nothing here makes a real price-changing API call on its own — that only
happens when a command explicitly triggers PriceUpdateService.run(), and
even then only if DRY_RUN=false.
"""
from __future__ import annotations

import asyncio
import logging
import signal
import sys

from telegram.ext import Application

from faraz_honar.bale_bot.bot import build_bale_application
from faraz_honar.config import Settings, get_settings
from faraz_honar.core.exceptions import ConfigurationError
from faraz_honar.logger import setup_logging
from faraz_honar.platforms.registry import build_platform_registry
from faraz_honar.scheduler.jobs import schedule_hourly_recheck
from faraz_honar.sheets.base import ProductSource
from faraz_honar.sheets.csv_source import CSVProductSource
from faraz_honar.sheets.google_sheets import GoogleSheetsProductSource
from faraz_honar.sheets.mapping import SheetMapping
from faraz_honar.state.repository import StateRepository
from faraz_honar.telegram_bot.bot import build_application as build_telegram_application
from faraz_honar.telegram_bot.state import PlatformJobManager
from faraz_honar.update.service import PriceUpdateService

logger = logging.getLogger(__name__)

DEFAULT_SHEET_MAPPING_PATH = "config/sheet_mapping.yaml"


def configure_logging() -> None:
    # stderr + rotating logs/faraz-honar.log (see faraz_honar/logger.py).
    setup_logging()


def build_product_source(settings: Settings) -> ProductSource:
    from pathlib import Path

    mapping = SheetMapping.load(Path(DEFAULT_SHEET_MAPPING_PATH))

    if settings.product_source_csv_path:
        logger.warning(
            "PRODUCT_SOURCE_CSV_PATH is set — using local CSV product source (%s) instead of "
            "live Google Sheets. This is a development/testing fallback only; leave this "
            "variable unset in production so the app reads the live Google Sheet.",
            settings.product_source_csv_path,
        )
        return CSVProductSource(settings.product_source_csv_path, mapping)

    logger.info("Using live Google Sheets product source (sheet_id=%s)", settings.google_sheet_id)
    return GoogleSheetsProductSource(
        sheet_id=settings.google_sheet_id or "",
        mapping=mapping,
        service_account_file=settings.google_service_account_file,
        worksheet_gid=settings.google_sheet_worksheet_gid,
        worksheet_name=settings.google_sheet_worksheet_name,
    )


def build_service(settings: Settings) -> PriceUpdateService:
    # ONE service -> ONE StateRepository -> ONE state.db, handed to both
    # bots below. This is the "shared database" the Telegram and Bale bots
    # read/write through: a price-check or update run recorded by one bot
    # is immediately visible to the other (same-process menus, hourly
    # recheck, "who changed what" reports, ...).
    product_source = build_product_source(settings)
    platform_registry = build_platform_registry(settings)
    state_repository = StateRepository(settings.state_db_path)
    return PriceUpdateService(
        product_source=product_source,
        platform_registry=platform_registry,
        state_repository=state_repository,
        max_increase_pct=settings.max_price_increase_pct,
        max_retry_attempts=settings.max_retry_attempts,
        error_rounds_enabled=settings.error_rounds_enabled,
        error_rounds_cooldown_seconds=settings.error_rounds_cooldown_seconds,
    )


def build_applications(
    settings: Settings, service: PriceUpdateService
) -> list[Application]:
    """Which bot(s) THIS process builds is controlled by RUN_BOTS
    ("both"/"telegram"/"bale", default "both" — see config.py). This lets
    Telegram and Bale run either in one process (the original setup) or as
    two separate processes/services, each with RUN_BOTS set to just its
    own bot but pointed at the same DATA_DIR, so they still share the one
    state.db (same PriceUpdateService data, built fresh in each process
    from that shared DB).

    Both bots, when built in the SAME process, are handed the SAME
    PlatformJobManager instance (not one each) — that's what stops a
    Telegram-triggered run and a Bale-triggered run from ever processing
    the same platform at once; see telegram_bot/state.py. IMPORTANT: that
    lock is in-process memory only. Split across two processes (RUN_BOTS
    set differently in each), there is no cross-process lock — the two
    processes could in theory both start a run for the same platform at
    the same moment. In practice a manual run is operator-triggered and
    takes a visible "already running" reply within the SAME process, so
    this only matters if two people manage to click "run" in Telegram and
    Bale within the same instant; if that risk matters to you, keep
    RUN_BOTS=both (one process, real mutual exclusion) instead.
    """
    job_manager = PlatformJobManager()

    applications: list[Application] = []

    if settings.run_telegram:
        telegram_app = build_telegram_application(settings, service)
        telegram_app.bot_data["job_manager"] = job_manager
        applications.append(telegram_app)

    if settings.run_bale:
        if not settings.bale_bot_token:
            if settings.run_bots.strip().lower() == "bale":
                raise ConfigurationError(
                    "RUN_BOTS=bale but BALE_BOT_TOKEN is not configured."
                )
            logger.info("BALE_BOT_TOKEN is not set — running the Telegram bot only.")
        else:
            bale_app = build_bale_application(settings, service, job_manager=job_manager)
            applications.append(bale_app)
            if settings.run_telegram:
                logger.info("Bale bot configured — running alongside Telegram in this process, sharing the same state.")
            else:
                logger.info("Running the Bale bot only in this process (RUN_BOTS=bale).")

    if not applications:
        raise ConfigurationError(f"RUN_BOTS={settings.run_bots!r} starts no bot in this process.")

    return applications


async def _run_all(
    applications: list[Application], settings: Settings, service: PriceUpdateService
) -> None:
    """Start every Application's polling loop inside this one asyncio
    event loop (Application.run_polling() can't be called twice in a
    process — it owns the whole loop — so this does, by hand, what
    run_polling() does for a single bot: initialize -> start -> start
    polling -> wait -> stop -> shutdown, for each bot, with every bot's
    polling loop running concurrently in the same loop).
    """
    # python-telegram-bot logs every failed bootstrap attempt at DEBUG,
    # which the INFO-level root logger drops — a failing startup would
    # otherwise retry silently forever. Make those lines (class name only,
    # no URL/token) visible, same as the previous single-bot main().
    logging.getLogger("telegram.ext._utils.networkloop").setLevel(logging.DEBUG)

    for application in applications:
        schedule_hourly_recheck(application, settings)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            # Signal handlers aren't available on every platform (e.g.
            # Windows without ProactorEventLoop support for this signal) —
            # Ctrl+C still raises KeyboardInterrupt and is caught below.
            pass

    started: list[Application] = []
    try:
        for application in applications:
            await application.initialize()
            await application.start()
            await application.updater.start_polling(bootstrap_retries=-1)
            started.append(application)
            # Only run_polling() calls post_init by itself; this loop replaces
            # it, so the startup notice and the resume of cut-off runs are
            # started here.
            if application.post_init:
                await application.post_init(application)

        names = ", ".join(service.available_platforms) or "(none)"
        logger.info("Bot(s) ready (%d running). Available platforms: %s", len(started), names)
        await stop_event.wait()
    finally:
        for application in reversed(started):
            try:
                if application.updater.running:
                    await application.updater.stop()
                await application.stop()
                await application.shutdown()
            except Exception:  # noqa: BLE001 - never let shutdown of one bot block the others
                logger.exception("Error while shutting down a bot")


def main() -> int:
    configure_logging()
    settings = get_settings()
    settings.ensure_data_dir()

    logger.info("Starting Faraz Honar price updater (dry_run=%s)", settings.dry_run)

    try:
        service = build_service(settings)
    except ConfigurationError as exc:
        logger.error("Cannot build the update service: %s", exc)
        return 1

    try:
        applications = build_applications(settings, service)
    except ConfigurationError as exc:
        logger.error("Cannot start the bot(s): %s", exc)
        logger.error("Check RUN_BOTS and the matching bot token/allowed user ids in .env, then try again.")
        return 1

    try:
        asyncio.run(_run_all(applications, settings, service))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
