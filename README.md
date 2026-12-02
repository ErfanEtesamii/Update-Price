# Update-Price: multi-platform price updater

Reads product prices from a Google Sheet and updates them on seller platforms (DigiKala first) through their APIs. Every update respects a maximum price increase of 12% per run, and Telegram is the control and reporting interface. Python only, no web UI.

> **Status: not run against the live DigiKala API.** The whole flow is implemented against the DigiKala OpenAPI (OAS3) spec and is tested end to end with fully mocked HTTP (`tests/test_digikala_integration.py`). No real DigiKala request has ever been made by this code. `DRY_RUN=true` is the default and blocks every real DigiKala call.

## How it works

```
Google Sheet row
  -> DigiKala product link -> DKP code
  -> GET /open-api/v1/variants?search[search_term]=<dkp>
  -> matched variant: id (variant id) and price_list (live reference price)
  -> 12% increase cap
  -> PUT /open-api/v1/variants/{id}
```

- With `DRY_RUN=true`, reads (variant search and detail) and the price-update write are both blocked, so every product fails at the variant-resolution step with a message saying so. That is expected behaviour, not a bug.
- Token refresh is implemented too, but it only fires when `DIGIKALA_ENABLE_TOKEN_REFRESH=true`, independent of `DRY_RUN`.
- One judgment call that cannot be fully verified without a live call: the list response has both `id` and `product_variant_id` per item. The spec describes `id` as the variant id, so that is what is used. Check it on the first live run.

## Project layout

```
src/faraz_honar/
  config.py            settings (env vars / .env)
  core/                models, 12% pricing rule, retry helper, exceptions
  sheets/              Google Sheet <-> Product mapping (+ CSV fallback)
  platforms/           PlatformClient interface; digikala/, woocommerce/, ...
  state/               SQLite: per-product/platform outcome history
  update/service.py    orchestrates sheet -> pricing -> platform -> state
  telegram_bot/        handlers, platform-selection keyboard, reports
  scheduler/           hourly recheck job (off unless HOURLY_RECHECK_ENABLED=true)
  main.py              entry point: python -m faraz_honar.main
config/sheet_mapping.yaml   sheet column name -> field mapping (edit, don't touch code)
tests/                      pytest; all platform and Telegram calls are mocked
```

Adding a platform means writing `platforms/<name>/client.py` that implements `platforms.base.PlatformClient` and registering it in `platforms/registry.py`. Nothing else changes.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
cp .env.example .env     # then fill in real values (see below)
```

Run the tests, linter and type checker:

```bash
.venv/bin/python -m pytest tests/ -v
.venv/bin/python -m ruff check src tests
.venv/bin/python -m mypy src
```

Run the app (needs `TELEGRAM_BOT_TOKEN` at minimum, otherwise it exits with an error naming what is missing):

```bash
.venv/bin/python -m faraz_honar.main
```

## Configuration (`.env`)

See `.env.example` for the full list with comments.

| Variable | Purpose |
|---|---|
| `DRY_RUN` | `true` = never send real price-update requests (default) |
| `GOOGLE_SHEET_ID`, `GOOGLE_SERVICE_ACCOUNT_FILE` | live Google Sheets access |
| `PRODUCT_SOURCE_CSV_PATH` | development only: read products from a local CSV instead |
| `DIGIKALA_ACCESS_TOKEN`, `DIGIKALA_REFRESH_TOKEN` | bootstrap tokens (first run only; refreshed tokens persist to `DATA_DIR/tokens.json`) |
| `DIGIKALA_ENABLE_TOKEN_REFRESH` | must be `true` for the refresh call to ever fire |
| `WOOCOMMERCE_CONSUMER_KEY`, `WOOCOMMERCE_CONSUMER_SECRET` | WooCommerce store REST API credentials |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USER_IDS` | bot control interface and allowlist |
| `TELEGRAM_CHAT_ID_1..10`, `TELEGRAM_CHAT_NAME_1..10` | optional numbered per-person chats (see below) |
| `MAX_PRICE_INCREASE_PCT`, `MAX_RETRY_ATTEMPTS`, `HOURLY_RECHECK_MINUTES` | business-rule settings, default `0.12`, `3`, `60` |

### Numbered chats

Optional and additive. If `TELEGRAM_CHAT_ID_1..10` are all unset, authorization and messages work exactly as before. When set, each `TELEGRAM_CHAT_ID_N`:

- is authorized to use the bot, on top of the ids in `TELEGRAM_ALLOWED_USER_IDS` (the two lists are unioned; the allowlist still fails closed if both are empty);
- gets a short "who started what" notice whenever another configured person starts a platform price update. Sending is best-effort and never blocks or fails the update run.

`TELEGRAM_CHAT_NAME_N` is an optional display name for that notice. If it is blank, the raw chat id is shown.

## Before the first live run

1. Confirm the target price column in `config/sheet_mapping.yaml` (`target_price_column`, currently a guess based on the sample sheet's header pattern).
2. Create a Google Cloud service account, download its JSON key, share the sheet with its `client_email` (Viewer is enough) and set `GOOGLE_SERVICE_ACCOUNT_FILE`.
3. Put the DigiKala access and refresh tokens in `.env` (or `DATA_DIR/tokens.json`).
4. Set `DRY_RUN=false` only when you are ready for a real call. Start with read-only checks if possible.