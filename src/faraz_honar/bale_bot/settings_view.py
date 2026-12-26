"""Makes one Bale control bot run on the exact same handlers/auth/alerts/
sending code as the Telegram bot, with zero changes to any of those modules.

telegram_bot/handlers.py, auth.py, alerts.py and sending.py never import
Settings fields directly — every one of them reads a fixed, generic
attribute surface off whatever object lives at
`context.application.bot_data["settings"]` (telegram_bot_token,
telegram_allowed_user_ids_set, telegram_chat_ids_set,
numbered_chat_ids_set, admin_chat_id, display_name(), telegram_proxy_url,
telegram_alerts_enabled, telegram_alert_cooldown_minutes,
telegram_request_timeout_seconds). This view sits in that slot for the
Bale Application and maps each of those names onto the matching BALE_*
field of the one real, shared Settings instance — everything else
(state_db_path, platform credentials, business rules, ...) is identical
for both bots, so it's simply delegated straight through via __getattr__.

Because this is a view over the same Settings object, not a copy, any
field that genuinely IS shared (DRY_RUN, MAX_PRICE_INCREASE_PCT, the
DigiKala/WooCommerce/... platform settings, state_db_path, ...) is always
read from the one source of truth — there is nothing here to keep in sync.
"""
from __future__ import annotations

from typing import Any

from faraz_honar.config import Settings

# attribute name (as handlers.py/auth.py/alerts.py/sending.py read it) ->
# attribute name on Settings that actually holds the Bale value.
_RENAMED = {
    "telegram_bot_token": "bale_bot_token",
    "telegram_proxy_url": "bale_proxy_url",
    "telegram_alerts_enabled": "bale_alerts_enabled",
    "telegram_alert_cooldown_minutes": "bale_alert_cooldown_minutes",
    "telegram_request_timeout_seconds": "bale_request_timeout_seconds",
    "admin_chat_id": "bale_admin_chat_id",
}
_RENAMED_PROPERTIES = {
    "telegram_allowed_user_ids_set": "bale_allowed_user_ids_set",
    "telegram_chat_ids_set": "bale_chat_ids_set",
    "numbered_chat_ids_set": "bale_numbered_chat_ids_set",
}


class BaleSettingsView:
    """Drop-in replacement for Settings, scoped to the Bale bot."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    channel = "bale"

    def display_name(self, chat_id: int) -> str:
        return self._settings.bale_display_name(chat_id)

    def __getattr__(self, name: str) -> Any:
        # __getattr__ only fires when the plain attribute lookup above
        # (display_name, _settings) misses, so every other read falls
        # through here.
        real_name = _RENAMED.get(name) or _RENAMED_PROPERTIES.get(name, name)
        return getattr(self._settings, real_name)
