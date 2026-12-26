"""Build the price-updater control bot on Bale's Bot API.

Bale documents a Telegram-Bot-API-compatible schema, so the same mature
python-telegram-bot library is reused as pure transport, with both the API
and file base URLs pointed at Bale instead of api.telegram.org. Every
handler, the auth check, and the alerting/sending code is shared verbatim
with the Telegram bot (telegram_bot/handlers.py et al.) - see
bale_bot/settings_view.py for how that works with two different sets of
credentials/recipients.

This bot is meant to run IN PARALLEL with the Telegram bot (see
main.py::build_applications), not instead of it: both are handed the same
`service` (so the same PriceUpdateService / StateRepository / SQLite file)
and the same `job_manager` (so a run started from one can never overlap
with a run started from the other for the same platform).
"""
from __future__ import annotations

from telegram.ext import Application, CommandHandler, MessageHandler, filters

from faraz_honar.bale_bot.settings_view import BaleSettingsView
from faraz_honar.config import Settings
from faraz_honar.core.exceptions import ConfigurationError
from faraz_honar.telegram_bot import alerts
from faraz_honar.telegram_bot.bot import _on_startup
from faraz_honar.telegram_bot.handlers import menu_message_handler, start_command
from faraz_honar.telegram_bot.state import PlatformJobManager
from faraz_honar.update.service import PriceUpdateService


def build_bale_application(
    settings: Settings,
    service: PriceUpdateService,
    job_manager: PlatformJobManager | None = None,
) -> Application:
    """`job_manager` should be the SAME instance passed to the Telegram
    bot's build_application (see main.py) so the two bots can't both run a
    recheck/update for the same platform at once. A fresh one is created
    only for callers (e.g. tests) that run this bot on its own.
    """
    if not settings.bale_bot_token:
        raise ConfigurationError("BALE_BOT_TOKEN is not configured.")

    bale_settings = BaleSettingsView(settings)
    timeout = max(5.0, float(settings.bale_request_timeout_seconds))
    builder = (
        Application.builder()
        .token(settings.bale_bot_token)
        .base_url(settings.bale_api_base_url)
        .base_file_url(settings.bale_file_base_url)
        .connect_timeout(timeout)
        .read_timeout(timeout)
        .write_timeout(timeout)
        .pool_timeout(timeout)
        .get_updates_connect_timeout(timeout)
        .get_updates_read_timeout(timeout + 10.0)
        .get_updates_write_timeout(timeout)
        .get_updates_pool_timeout(timeout)
        .post_init(_on_startup)
    )
    proxy = (settings.bale_proxy_url or "").strip()
    if proxy:
        builder = builder.proxy(proxy).get_updates_proxy(proxy)
    application = builder.build()
    application.bot_data["settings"] = bale_settings
    application.bot_data["service"] = service
    application.bot_data["job_manager"] = job_manager or PlatformJobManager()
    alerts.install(application, bale_settings)
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, menu_message_handler))
    return application


build_application = build_bale_application
