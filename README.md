# Ollama Cloud Gateway for Claude

A local Anthropic-compatible gateway for [Ollama Cloud](https://ollama.com) with
**multi-account key rotation, usage-aware routing, a dynamic daily-usage cap,
and a macOS menu-bar monitor**. It lets Claude Code / Claude Desktop drive
Ollama Cloud models through the Anthropic Messages API while spreading usage
across multiple Ollama accounts so a single plan never gets burned in a few
days.

```text
Claude (Anthropic Messages API)
      -> http://127.0.0.1:15721
      -> protocol translation + key rotation + usage pacing
      -> https://ollama.com/api/chat
```

Ollama is not an Anthropic API endpoint, so `https://ollama.com` cannot be
entered directly as a Claude gateway URL. Claude calls `/v1/messages`; Ollama
expects `/api/chat`. `gateway.py` performs that translation for normal
responses, streaming responses, images, and client-side tool calls — and adds
the key-rotation / usage-pacing layer on top.

## Features

- **Protocol translation** — Anthropic Messages API ↔ Ollama `/api/chat`,
  including streaming, images, and client-side tool calls.
- **Multi-account key pool** — one Ollama key per line in
  `~/.ollama-gateway/keys.txt`; the gateway rotates between them.
- **Least-used routing** — reads each key's weekly usage fraction from
  Ollama's `/api/usage` and routes new requests to the account with the most
  headroom, so load spreads across accounts instead of burning the first one.
- **Dynamic daily cap** — paces each account across the week:
  `daily_cap = clamp(remaining / days_left, 0.02, 0.5)`, where `days_left` is
  rounded up to match Ollama's "N days remaining" display. Early in the week
  this is ~14 %/day; as the reset approaches the cap rises so leftover budget
  gets spent, and it tightens when an account is running low. A key that
  exceeds its cap over a rolling 24 h is parked (`daily-capped`) until the
  oldest over-cap sample rolls out.
- **Self-correcting reset anchor** — Ollama exposes no reset timestamp, so the
  per-key reset is seeded in `~/.ollama-gateway/resets.json` and then
  auto-corrected from observed usage drops (early rolloff pulls the anchor
  forward; a missed reset nudges it +1 day; a confirmed reset auto-advances
  +7 days for a fixed weekly cadence).
- **Exhaustion failover** — if Ollama still returns 402/429, the key is marked
  exhausted and the next is tried (last line of defense under the usage cap).
- **macOS menu-bar monitor** — a Swift app (`statusbar/`) showing each key's
  weekly usage, today-vs-cap progress bars, days-left, and capped/cooldown
  state, with a "Restart gateway" menu item.
- **Loopback-only, zero secrets exposed** — binds to `127.0.0.1`; the real
  Ollama keys never leave the gateway and are never logged or returned to
  clients.

## Requirements

- Python 3.9+ (the gateway is zero-dependency — stdlib only).
- One or more Ollama Cloud API keys from <https://ollama.com/settings/keys>.
- macOS 11+ for the menu-bar app (optional).

## Configure

1. **Keys** — put your Ollama keys in `~/.ollama-gateway/keys.txt`, one per line:

   ```text
   sk-ollama-aaaaaaaaaaaaaaaaaaaaaaaa
   sk-ollama-bbbbbbbbbbbbbbbbbbbbbbbb
   ```

   ```sh
   mkdir -p ~/.ollama-gateway
   chmod 700 ~/.ollama-gateway
   touch ~/.ollama-gateway/keys.txt
   chmod 600 ~/.ollama-gateway/keys.txt
   # (edit keys.txt with your editor of choice — never commit it)
   ```

2. **Gateway token + model routes** — copy `.env.example` to `.env` and edit:

   ```sh
   cp .env.example .env
   ```

   ```dotenv
   OLLAMA_API_KEY=replace-with-your-ollama-api-key   # fallback only when keys.txt is empty
   GATEWAY_API_KEY=ollama                            # local password Claude sends to the gateway
   OLLAMA_SONNET_MODEL=kimi-k2.7-code
   OLLAMA_OPUS_MODEL=glm-5.2
   OLLAMA_HAIKU_MODEL=gpt-oss:20b
   GATEWAY_HOST=127.0.0.1
   GATEWAY_PORT=15721
   OLLAMA_BASE_URL=https://ollama.com
   ```

   `GATEWAY_API_KEY` is **only a local gateway password**, not an Ollama key.
   The real Ollama keys stay in `keys.txt` / `.env` and are added only to
   requests the gateway sends upstream.

3. **(Optional) Reset anchors** — to enable the dynamic daily cap, seed
   `~/.ollama-gateway/resets.json` with each key's next weekly-limit reset
   time (ISO-8601 UTC). The gateway self-corrects these from observed usage, so
   an approximate date is fine:

   ```json
   {
     "0": "2026-08-23T00:00:00Z",
     "1": "2026-08-23T00:00:00Z"
   }
   ```

   With no `resets.json`, the daily cap falls back to the fixed
   `MAX_DAILY_USAGE_FRACTION` (0.14).

## Run

```sh
python3 gateway.py
```

Confirm it is healthy:

```sh
curl http://127.0.0.1:15721/health
```

List the Claude-compatible model aliases:

```sh
curl http://127.0.0.1:15721/v1/models -H 'Authorization: Bearer ollama'
```

Inspect the live key pool and usage (statuses only, no key text):

```sh
curl http://127.0.0.1:15721/usage -H 'Authorization: Bearer ollama'
```

Example `/usage` response:

```json
{
  "total": 2,
  "active_index": 1,
  "keys": [
    {
      "index": 0, "status": "active", "active": false,
      "weekly_usage": 0.20, "remaining": 0.80,
      "daily_cap": 0.1333, "days_left": 5, "reset_at": "2026-08-23T00:00:00Z",
      "daily_usage_delta": 0.0, "daily_capped": false
    },
    {
      "index": 1, "status": "active", "active": true,
      "weekly_usage": 0.156, "remaining": 0.844,
      "daily_cap": 0.1407, "days_left": 5, "reset_at": "2026-08-23T00:00:00Z",
      "daily_usage_delta": 0.014, "daily_capped": false
    }
  ]
}
```

Requests are routed to the key with the lowest `weekly_usage` that is not
`daily_capped` (key 1 above).

### Point Claude at it

Set `ANTHROPIC_BASE_URL=http://127.0.0.1:15721` and
`ANTHROPIC_API_KEY=<your GATEWAY_API_KEY>` in your environment, or in Claude
Desktop's **Settings → Developer → Configure third-party inference**:

| Field | Value |
|---|---|
| Gateway base URL | `http://127.0.0.1:15721` |
| Gateway API key | `ollama` (your `GATEWAY_API_KEY`) |
| Gateway auth scheme | `bearer` |

Model discovery exposes three convenience routes first:

| Claude model | Default Ollama Cloud target |
|---|---|
| `claude-sonnet-4-6` | `kimi-k2.7-code` |
| `claude-opus-4-8` | `glm-5.2` |
| `claude-haiku-4-5-20251001` | `gpt-oss:20b` |

Direct Ollama model IDs are also accepted by the messages endpoint. Override
the routes in `.env` (see `OLLAMA_SONNET_MODEL` etc. above).

### Run as a launchd service (macOS)

A sample plist is provided at `statusbar/com.ollama.statusbar.plist` for the
menu-bar app. For the gateway itself, create
`~/Library/LaunchAgents/com.ollama.gateway.plist` pointing at `gateway.py`
with `KeepAlive` so it survives restarts, then load it:

```sh
launchctl load ~/Library/LaunchAgents/com.ollama.gateway.plist
```

Reload after a code/config change:

```sh
launchctl kickstart -k gui/$(id -u)/com.ollama.gateway
```

## Menu-bar monitor (macOS)

The `statusbar/` directory contains a small Swift menu-bar app that polls
`GET /keys` every 5 s and shows, per key: weekly usage, a drawn progress bar
for today's usage against the daily cap, days-left to reset, and
active/capped/cooldown state. Build and run:

```sh
cd statusbar
./build.sh                 # runs unit tests, then builds the release binary
```

It reads the same `.env` for `GATEWAY_API_KEY` / host / port. Run it as its
own launchd agent (`com.ollama.statusbar`) so it never touches the gateway
process.

## Configuration reference

All settings are env vars (set in `.env` or the environment).

| Variable | Default | Purpose |
|---|---|---|
| `OLLAMA_API_KEY` | — | Fallback key used only when `keys.txt` is empty. |
| `GATEWAY_API_KEY` | `ollama` | Local password Claude sends to the gateway. |
| `OLLAMA_KEYS_FILE` | `~/.ollama-gateway/keys.txt` | One Ollama key per line. |
| `OLLAMA_RESETS_FILE` | `~/.ollama-gateway/resets.json` | Per-key weekly reset anchors. |
| `OLLAMA_SAMPLES_FILE` | `~/.ollama-gateway/usage-samples.json` | Persisted rolling daily-usage samples so the "today" bar survives restarts. |
| `USAGE_POLL_SECONDS` | `60` | How often to refresh per-key usage from `/api/usage`. |
| `MAX_DAILY_USAGE_FRACTION` | `0.14` | Fixed daily-cap fallback (no `resets.json`). |
| `DYNAMIC_CAP_MIN` / `DYNAMIC_CAP_MAX` | `0.02` / `0.5` | Clamp bounds for the dynamic daily cap. |
| `DAILY_USAGE_WINDOW_SECONDS` | `86400` | Rolling window for the daily cap (24 h). |
| `RESET_AUTO_ADVANCE` | `1` | Auto-advance a confirmed reset +7 days (fixed weekly). |
| `KEY_COOLDOWN_SECONDS` | `3600` | How long an exhausted key stays parked before retry. |
| `EXHAUSTED_STATUS` | `402,429` | Upstream statuses that trigger key exhaustion. |
| `OLLAMA_BASE_URL` | `https://ollama.com` | Upstream Ollama Cloud base URL. |
| `GATEWAY_HOST` / `GATEWAY_PORT` | `127.0.0.1` / `15721` | Bind address. |
| `OLLAMA_SONNET_MODEL` / `OLLAMA_OPUS_MODEL` / `OLLAMA_HAIKU_MODEL` | see `.env.example` | Model route overrides. |

## Verify

Run the offline suite (no network needed):

```sh
python3 -m unittest discover -s tests -v
python3 -m py_compile gateway.py
```

## How the daily cap is computed

For each key, on every request cycle the gateway:

1. Reads `limits.weekly.usage` (a 0.0–1.0 fraction) from
   `GET https://ollama.com/api/usage` (Bearer-authed with that key; cached for
   `USAGE_POLL_SECONDS`).
2. Computes `remaining = 1.0 - weekly.usage` and
   `days_left = ceil((reset_at - now) / 86400)` — rounded **up** to match
   Ollama's "N days remaining" display (5 days 5 h shows as "6 days").
3. Sets `daily_cap = clamp(remaining / days_left, DYNAMIC_CAP_MIN,
   DYNAMIC_CAP_MAX)`. Ceil already absorbs the partial-day imprecision, so the
   budget can't run out before the reset (the cap errs conservative: it
   overestimates days, giving a slightly smaller per-day allowance).
4. Tracks a rolling 24 h of usage samples; if the delta exceeds the cap, the
   key is `daily_capped` (skipped by routing) until the oldest over-cap sample
   rolls out.

Worked example: `remaining = 0.90`, Ollama shows `days_left = 2` →
`cap = 0.90 / 2 = 0.45` per day. Fresh week (`remaining ≈ 1.0`,
`days_left = 7`) → `cap ≈ 0.143`, matching the fixed fallback. Final hours
(`days_left = 1`, the minimum ceil value before reset) → `cap = remaining`,
so leftover budget is spendable before reset.

## Known compatibility limits

- Ollama does not implement Anthropic server-side tools, prompt caching,
  citations, the Files API, or exact Anthropic token counting. Client-side
  function tools are translated.
- The token-count endpoint returns an estimate (Ollama Cloud exposes no
  Anthropic tokenizer).
- Ollama Cloud does not expose a reset timestamp; the reset anchor is seeded
  by you and self-corrected from usage behavior (see above).
- Third-party inference features in Claude Desktop can differ from those
  available with Anthropic-hosted Claude models.

## Project layout

```text
gateway.py                 # the gateway (protocol translation + rotation + cap)
tests/test_gateway.py      # offline test suite (47 tests)
.env.example               # template for .env (placeholders only)
statusbar/                 # macOS menu-bar monitor (Swift)
  StatusState.swift        #   data model + view data (unit-tested)
  main.swift               #   AppKit app + custom-view menu rendering
  StatusStateTests.swift   #   Swift unit tests
  build.sh                 #   build tests + release binary
Caddyfile, ccrouter.toml   # legacy experiment, not used by the current gateway
```

## License

MIT — see [LICENSE](LICENSE).