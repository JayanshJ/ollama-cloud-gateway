# Ollama Gateway — Menu Bar Status Indicator

**Date:** 2026-08-15
**Status:** Approved design, pending implementation plan
**Related:** `docs/superpowers/specs/2026-08-12-ollama-key-rotation-design.md`, memory `ollama-gateway-key-rotation`

## Problem

The Ollama key-rotation gateway runs headless as a launchd job. The user has no
visible signal that it is running, that requests are succeeding, or that a key
failover has occurred. They want a persistent, glanceable indicator showing the
gateway is active and actually working, plus a record of failover events.

## Goal

A native macOS menu bar item that reflects gateway health and pool state in real
time, using only local endpoints so it never consumes Ollama Cloud quota.

## Non-goals

- No upstream (Ollama Cloud) probing. "Working" is inferred from the gateway's own
  local `/keys` response and its per-key `last_error`/`status` fields.
- No persistent logging or history beyond the in-memory last-failover timestamp.
- No configuration GUI. Settings live in the shared `.env` + launchd plist.
- No replacement or coupling to the existing `com.ollama.gateway` job; the
  indicator is a separate process that merely observes it.

## Approach

A single-file Swift `NSStatusItem` app, compiled with `swiftc` to one binary, kept
alive by a new launchd job. It reads `GATEWAY_API_KEY`, `GATEWAY_HOST`,
`GATEWAY_PORT` from the same `.env` the gateway uses and polls `/keys` every 5s.

Chosen over Python+`rumps` (would require `pip install rumps`/PyObjC, neither
installed) and over shell+`osascript` (cannot render a menu bar item).

## Components

### 1. `ollama-status-bar` (Swift menu bar app)

One source file: `statusbar/ollama-status-bar.swift`.

**Responsibilities:**

- Load `.env` from a known path (`~/Downloads/ollama-gateway-main/.env`) at
  startup to obtain `GATEWAY_API_KEY`, `GATEWAY_HOST` (default `127.0.0.1`),
  `GATEWAY_PORT` (default `15721`). Missing `GATEWAY_API_KEY` → DOWN state with
  reason "not configured"; the app stays alive and retries.
- Create an `NSStatusItem` on `NSStatusBar.system().statusItem(withLength:)`.
- Run a `Timer` that fires every 5s and calls the poller.
- On each tick: `GET /keys` with `Authorization: Bearer <GATEWAY_API_KEY>` against
  `http://<host>:<port>/keys`, parse JSON, derive state via the pure
  `deriveState` function, update the glyph + menu title, and detect failover by
  diffing `active_index` against the previous tick.
- Build the dropdown menu lazily on each click from the latest cached state
  (so the menu always reflects the most recent poll, not a stale snapshot).
- Post native macOS notifications on three transitions: DOWN, recover (DOWN→up),
  and key failover (active_index changed while gateway up).
- Menu actions: `Restart gateway` → runs
  `launchctl kickstart -k gui/$(id -u)/com.ollama.gateway`; `Quit` → exits.

**Isolated pure function — `deriveState`:**

```
deriveState(response: PollResult) -> StatusState
```

`PollResult` is one of:
- `.up(json: KeysResponse)` — 200 + valid JSON.
- `.down(reason: String)` — connection refused / non-200 / bad JSON / not configured.

`KeysResponse` mirrors the gateway's `/keys` body, verified against the live
endpoint during this session:
`{ total: Int, active_index: Int, keys: [{ index: Int, status: String, active: Bool, exhausted_at: Int|null, cooldown_until: Int|null, last_error: String|null }] }`.
`status` is `"active"` or `"exhausted"`. Timestamps are epoch seconds.

`StatusState`:
- `glyph: String` — "🟢 2/2" / "🟡 1/2" / "🔴 DOWN".
- `headline: String` — "Gateway: up" / "Gateway: DOWN".
- `rows: [KeyRow]` — one per key: label, status text (active / exhausted +
  remaining cooldown mm:ss / error text), `active` flag.
- `activeKeyIndex: Int?`.
- `level: Level` — `.green | .yellow | .red`.

Mapping rules:
- `.down` → `level=.red`, `glyph="🔴 DOWN"`, `headline="Gateway: DOWN"`,
  `rows=[reason]`.
- `.up`:
  - If any key `status == "exhausted"` or non-nil `last_error` → `level=.yellow`,
    `glyph="🟡 {active_count}/{total}"` where `active_count` = number of keys with
    `status == "active"`.
  - Else → `level=.green`, `glyph="🟢 {total}/{total}"`.
  - `headline="Gateway: up"`.
  - `rows` from per-key fields; for an exhausted key with `cooldown_until`, show
    `exhausted (cooldown {mm}m{ss}s)` computed from `cooldown_until` vs now.

This function is pure (no I/O, no AppKit) so it is unit-testable without a menu bar.

**Failover tracking** — the app keeps `previousActiveIndex: Int?` in memory. On a
tick where gateway is up and `active_index != previousActiveIndex` (and
`previousActiveIndex != nil`), record `lastFailover` (key N→M) and post a
notification. Update `previousActiveIndex` each up tick.

### 2. `build.sh`

`statusbar/build.sh` — compiles the Swift file with `swiftc -O` into
`statusbar/ollama-status-bar` (executable). Idempotent; safe to re-run.

### 3. launchd job `com.ollama.statusbar`

Plist: `~/Library/LaunchAgents/com.ollama.statusbar.plist`.
- `ProgramArguments` → the built binary path.
- `RunAtLoad=true`, `KeepAlive=true` (restarts if it crashes).
- Separate from `com.ollama.gateway` so the indicator and gateway can be
  restarted independently. Do NOT modify the gateway plist.

## Data flow

```
Timer (5s) -> GET /keys (Bearer GATEWAY_API_KEY) -> JSON
          -> deriveState(json) -> StatusState
          -> diff active_index vs previous -> maybe failover event + notification
          -> update NSStatusItem title (glyph) ; cache StatusState for menu
click  -> build menu from cached StatusState -> user action (restart/quit)
```

No data is written to disk. State is in-memory only.

## Error handling

- Connection refused / timeout / non-200 → `.down(reason)` → 🔴, menu shows
  reason, notification posted on DOWN transition.
- JSON parse failure → `.down("bad response")`.
- Missing `GATEWAY_API_KEY` → `.down("not configured")`.
- The app must never `exit(1)` on a transient error; KeepAlive would thrash. It
  shows DOWN and retries on the next tick.
- A `401` from `/keys` (wrong/rotated `GATEWAY_API_KEY`) → `.down("auth: /keys 401")`.

## Notifications

Default ON. Three transitions post a native `UNUserNotificationCenter` banner:

- DOWN: `"Ollama gateway down — <reason>"`.
- Recover: `"Ollama gateway recovered (key #N active)"`.
- Failover: `"Key failover: #A → #B"`.

Notifications are de-duplicated by transition edge (only post on change, not
every tick while in the same state).

## Testing

- **Unit:** `deriveState` tested directly with synthesized `PollResult` values:
  - all-active 2-key pool → green `2/2`.
  - one exhausted with `cooldown_until` in the future → yellow `1/2`, row shows
    cooldown countdown.
  - `.down("connection refused")` → red `DOWN`, reason row.
  - malformed/missing fields handled gracefully.
- **Manual end-to-end:**
  - Stop the gateway (`launchctl kill SIGTERM .../com.ollama.gateway` or set
    KeepAlive aside briefly) → glyph becomes 🔴 within ~5s, notification fires;
    restart it → 🟢 returns, recover notification fires.
  - Failover: trigger a real exhaustion on the active key (via the gateway's
    existing exhaustion path / a forced 402) → glyph becomes 🟡 `1/2` and the
    menu shows the exhausted key + cooldown; failover notification fires.
- Swift unit tests run via `swift test` if packaged as a tiny SwiftPM module, or
  via a separate `tests` target in `build.sh`. The pure function has no AppKit
  dependency so it compiles in a headless test target.

## File layout

```
statusbar/
  ollama-status-bar.swift      # app + deriveState
  build.sh                     # swiftc -O -> ollama-status-bar
  ollama-status-bar            # built binary (git-ignored)
~/Library/LaunchAgents/com.ollama.statusbar.plist
```

## Open questions for implementation plan

- Whether the gateway exposes a way to force-mark a key exhausted for the
  failover manual test; if not, the manual test uses a crafted 402 or a
  temporary bad key in `keys.txt` + restart.
- Notification framework choice on current macOS (UNUserNotificationCenter vs
  deprecated NSUserNotification) — confirm at build time.