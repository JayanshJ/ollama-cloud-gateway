# Menu Bar Status Indicator Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A native macOS menu bar item that shows Ollama gateway health and key-pool state in real time, polling the local `/keys` endpoint every 5s, with notifications on down/recover/failover.

**Architecture:** One Swift app split into a pure, AppKit-free helper file (`StatusState.swift` — types + `deriveState`, `transitions`, `parseEnv`, `buildKeysURL`) and an AppKit app file (`ollama-status-bar.swift`). The helper file is compiled twice: once with the app (release binary) and once with a test harness (`StatusStateTests.swift`). A `build.sh` produces the binary and runs the tests. A separate launchd KeepAlive job `com.ollama.statusbar` runs the binary in the user GUI session.

**Tech Stack:** Swift 6.3 (`/usr/bin/swiftc`), AppKit (`NSStatusItem`, `NSMenu`), Foundation (`URLSession`, `JSONDecoder`), `osascript` for notifications, launchd `LaunchAgent`.

## Global Constraints

- Zero external dependencies. No SwiftPM, no `pip`, no third-party Swift packages. Only `swiftc` (already at `/usr/bin/swiftc`).
- The app must never `exit(1)` on a transient poll error; it shows 🔴 DOWN and retries on the next 5s tick (so launchd `KeepAlive` does not thrash).
- Never read, log, or display raw Ollama API key text. Only `GATEWAY_API_KEY` (the local gateway token) is read from `.env`, and it is used only as a Bearer header — never printed.
- Bind only to the loopback gateway (`127.0.0.1:15721`); the app makes no outbound calls to Ollama Cloud.
- New launchd job `com.ollama.statusbar` is separate from `com.ollama.gateway`; do not modify the gateway's plist.
- `.env` path is fixed: `~/Downloads/ollama-gateway-main/.env` (resolved via `NSHomeDirectory()`).
- File permissions: built binary `0755`; plist `0644`.

**Verified `/keys` JSON shape** (observed live this session):
```json
{"total": 2, "active_index": 0, "keys": [
  {"index": 0, "status": "active", "active": true,
   "exhausted_at": null, "cooldown_until": null, "last_error": null}
]}
```
`status` is `"active"` or `"exhausted"`. Timestamps are epoch seconds (Double).

---

## File Structure

```
statusbar/
  StatusState.swift          # PURE: types + deriveState/transitions/parseEnv/buildKeysURL/formatCooldown (no AppKit)
  StatusStateTests.swift     # test harness (@main struct): asserts on the pure functions
  main.swift                 # AppKit app entry point (top-level code): poll, render, notify
  build.sh                   # builds app binary + test binary, runs tests
  ollama-status-bar          # built binary (git-ignored)
  statusbar-test             # built test binary (git-ignored)
~/Library/LaunchAgents/com.ollama.statusbar.plist
```

Compile units (no SwiftPM):
- App:   `swiftc -O StatusState.swift main.swift -o ollama-status-bar`  (top-level code is only allowed in a file literally named `main.swift` under multi-file `swiftc`; the app source is therefore `main.swift`, not `ollama-status-bar.swift`)
- Tests: `swiftc StatusState.swift StatusStateTests.swift -o statusbar-test && ./statusbar-test`

`StatusState.swift` has only declarations (no top-level code), so it links cleanly into both. `StatusStateTests.swift` uses `@main struct TestRunner { static func main() }` for its executable statements (top-level executable code is illegal in a non-`main.swift` file).

---

### Task 1: Pure state types and `deriveState` (TDD)

**Files:**
- Create: `statusbar/StatusState.swift`
- Test: `statusbar/StatusStateTests.swift`

**Interfaces:**
- Produces: `KeyInfo`, `KeysResponse`, `Level`, `KeyRow`, `StatusState`, `PollResult`, and `func deriveState(_ result: PollResult, now: Double) -> StatusState`, `func formatCooldown(_ seconds: Double) -> String`.

- [ ] **Step 1: Write the failing tests**

Create `statusbar/StatusStateTests.swift`:

```swift
import Foundation

var failures = 0
func assertEqual<T: Equatable>(_ got: T, _ want: T, _ msg: String,
                              file: String = #file, line: Int = #line) {
    if got != want {
        print("FAIL \(file):\(line): \(msg): got \(got) want \(want)")
        failures += 1
    }
}
func assertTrue(_ cond: Bool, _ msg: String,
                file: String = #file, line: Int = #line) {
    if !cond { print("FAIL \(file):\(line): \(msg)"); failures += 1 }
}

func key(_ index: Int, _ status: String, _ active: Bool,
         _ exhaustedAt: Double? = nil, _ cooldownUntil: Double? = nil,
         _ lastError: String? = nil) -> KeyInfo {
    KeyInfo(index: index, status: status, active: active,
            exhaustedAt: exhaustedAt, cooldownUntil: cooldownUntil,
            lastError: lastError)
}

// --- deriveState: green ---
do {
    let resp = KeysResponse(total: 2, activeIndex: 0, keys: [
        key(0, "active", true), key(1, "active", false)
    ])
    let s = deriveState(.up(resp), now: 1000)
    assertEqual(s.level, .green, "green level")
    assertEqual(s.glyph, "🟢 2/2", "green glyph")
    assertEqual(s.headline, "Gateway: up", "green headline")
    assertEqual(s.activeKeyIndex, 0, "green activeKeyIndex")
    assertEqual(s.rows.count, 2, "green row count")
    assertEqual(s.rows[0].label, "Key 1", "row0 label")
    assertEqual(s.rows[0].detail, "active", "row0 detail")
    assertTrue(s.rows[0].isActive, "row0 active")
}

// --- deriveState: yellow with cooldown countdown ---
do {
    let resp = KeysResponse(total: 2, activeIndex: 1, keys: [
        key(0, "exhausted", false, exhaustedAt: 1000, cooldownUntil: 1723),
        key(1, "active", true)
    ])
    let s = deriveState(.up(resp), now: 1000)
    assertEqual(s.level, .yellow, "yellow level")
    assertEqual(s.glyph, "🟡 1/2", "yellow glyph")  // 1 active of 2
    assertEqual(s.activeKeyIndex, 1, "yellow activeKeyIndex")
    assertEqual(s.rows[0].label, "Key 1", "exhausted row label")
    assertEqual(s.rows[0].detail, "exhausted (cooldown 12m03s)",
                "exhausted cooldown detail")
}

// --- deriveState: yellow with last_error (no cooldown) ---
do {
    let resp = KeysResponse(total: 2, activeIndex: 1, keys: [
        key(0, "exhausted", false, lastError: "quota exceeded"),
        key(1, "active", true)
    ])
    let s = deriveState(.up(resp), now: 1000)
    assertEqual(s.level, .yellow, "error yellow level")
    assertEqual(s.rows[0].detail, "error: quota exceeded", "error row detail")
}

// --- deriveState: red (down) ---
do {
    let s = deriveState(.down("connection refused"), now: 1000)
    assertEqual(s.level, .red, "red level")
    assertEqual(s.glyph, "🔴 DOWN", "red glyph")
    assertEqual(s.headline, "Gateway: DOWN", "red headline")
    assertTrue(s.activeKeyIndex == nil, "red activeKeyIndex nil")
    assertEqual(s.rows[0].detail, "connection refused", "red row reason")
}

// --- formatCooldown ---
assertEqual(formatCooldown(0), "0m00s", "cooldown zero")
assertEqual(formatCooldown(7), "0m07s", "cooldown 7s")
assertEqual(formatCooldown(63), "1m03s", "cooldown 63s")
assertEqual(formatCooldown(723), "12m03s", "cooldown 723s")

if failures > 0 {
    print("\(failures) test(s) FAILED")
    exit(1)
}
print("all tests passed")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd statusbar && swiftc StatusState.swift StatusStateTests.swift -o statusbar-test && ./statusbar-test`
Expected: compile error — `StatusState.swift` does not exist / `deriveState` undefined.

- [ ] **Step 3: Write the minimal implementation**

Create `statusbar/StatusState.swift`:

```swift
import Foundation

struct KeyInfo: Decodable, Equatable {
    let index: Int
    let status: String
    let active: Bool
    let exhaustedAt: Double?
    let cooldownUntil: Double?
    let lastError: String?

    enum CodingKeys: String, CodingKey {
        case index, status, active
        case exhaustedAt = "exhausted_at"
        case cooldownUntil = "cooldown_until"
        case lastError = "last_error"
    }
}

struct KeysResponse: Decodable, Equatable {
    let total: Int
    let activeIndex: Int
    let keys: [KeyInfo]

    enum CodingKeys: String, CodingKey {
        case total
        case activeIndex = "active_index"
        case keys
    }
}

enum Level: Equatable { case green, yellow, red }

struct KeyRow: Equatable {
    let label: String
    let detail: String
    let isActive: Bool
}

struct StatusState: Equatable {
    let level: Level
    let glyph: String
    let headline: String
    let rows: [KeyRow]
    let activeKeyIndex: Int?
}

enum PollResult {
    case up(KeysResponse)
    case down(String)
}

func formatCooldown(_ seconds: Double) -> String {
    let secs = max(0, Int(seconds.rounded()))
    let m = secs / 60
    let s = secs % 60
    return String(format: "%dm%02ds", m, s)
}

func truncate(_ s: String, _ n: Int) -> String {
    s.count <= n ? s : String(s.prefix(n - 1)) + "…"
}

private func rowForKey(_ k: KeyInfo, now: Double) -> KeyRow {
    let label = "Key \(k.index + 1)"
    if k.status == "exhausted" {
        if let until = k.cooldownUntil, until > now {
            return KeyRow(label: label,
                          detail: "exhausted (cooldown \(formatCooldown(until - now)))",
                          isActive: k.active)
        }
        return KeyRow(label: label, detail: "exhausted", isActive: k.active)
    }
    if let err = k.lastError {
        return KeyRow(label: label, detail: "error: \(truncate(err, 60))",
                      isActive: k.active)
    }
    return KeyRow(label: label, detail: "active", isActive: k.active)
}

func deriveState(_ result: PollResult, now: Double) -> StatusState {
    switch result {
    case .down(let reason):
        return StatusState(level: .red, glyph: "🔴 DOWN",
                           headline: "Gateway: DOWN",
                           rows: [KeyRow(label: "Gateway", detail: reason,
                                         isActive: false)],
                           activeKeyIndex: nil)
    case .up(let resp):
        let activeCount = resp.keys.filter { $0.status == "active" }.count
        let hasProblem = resp.keys.contains {
            $0.status == "exhausted" || $0.lastError != nil
        }
        let level: Level = hasProblem ? .yellow : .green
        let glyph = "\(hasProblem ? "🟡" : "🟢") \(activeCount)/\(resp.total)"
        return StatusState(level: level, glyph: glyph,
                           headline: "Gateway: up",
                           rows: resp.keys.map { rowForKey($0, now: now) },
                           activeKeyIndex: resp.activeIndex)
    }
}
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd statusbar && swiftc StatusState.swift StatusStateTests.swift -o statusbar-test && ./statusbar-test`
Expected: prints `all tests passed`, exit 0.

- [ ] **Step 5: Commit**

```bash
cd ~/Downloads/ollama-gateway-main
git add statusbar/StatusState.swift statusbar/StatusStateTests.swift
git commit -m "feat(statusbar): pure deriveState + types with tests"
```

---

### Task 2: Pure helpers — `parseEnv`, `buildKeysURL`, `transitions` (TDD)

**Files:**
- Modify: `statusbar/StatusState.swift` (add three pure functions + an `Edge` enum)
- Modify: `statusbar/StatusStateTests.swift` (add tests)

**Interfaces:**
- Produces: `func parseEnv(_ text: String) -> [String: String]`, `func buildKeysURL(host: String, port: String) -> URL`, `enum Edge { case down(String); case recover(Int); case failover(Int, Int) }`, `func transitions(prevLevel: Level?, prevActiveIndex: Int?, cur: StatusState) -> [Edge]`.

- [ ] **Step 1: Write the failing tests**

Append to `statusbar/StatusStateTests.swift`, **before** the final `if failures > 0 { ... }` block:

```swift
// --- parseEnv ---
let env = parseEnv("""
GATEWAY_API_KEY=abc123
GATEWAY_HOST=127.0.0.1
GATEWAY_PORT=15721
# a comment
EMPTY=
QUOTED="has spaces"
""")
assertEqual(env["GATEWAY_API_KEY"], "abc123", "env plain")
assertEqual(env["GATEWAY_HOST"], "127.0.0.1", "env host")
assertEqual(env["GATEWAY_PORT"], "15721", "env port")
assertEqual(env["EMPTY"], "", "env empty value")
assertEqual(env["QUOTED"], "has spaces", "env quoted")
assertTrue(env["# a comment"] == nil, "env comment skipped")

// --- buildKeysURL ---
let url = buildKeysURL(host: "127.0.0.1", port: "15721")
assertEqual(url.absoluteString, "http://127.0.0.1:15721/keys", "keys url")

// --- transitions: first tick is silent ---
do {
    let s = deriveState(.up(KeysResponse(total: 2, activeIndex: 0,
        keys: [key(0, "active", true), key(1, "active", false)])), now: 0)
    assertEqual(transitions(prevLevel: nil, prevActiveIndex: nil, cur: s).count,
                0, "first tick silent")
}

// --- transitions: down edge ---
do {
    let up = deriveState(.up(KeysResponse(total: 2, activeIndex: 0,
        keys: [key(0, "active", true), key(1, "active", false)])), now: 0)
    let down = deriveState(.down("connection refused"), now: 1)
    let edges = transitions(prevLevel: .green, prevActiveIndex: 0, cur: down)
    assertEqual(edges.count, 1, "down one edge")
    if case .down(let reason) = edges[0] { assertEqual(reason, "connection refused", "down reason") }
    else { assertTrue(false, "expected .down") }
}

// --- transitions: recover edge ---
do {
    let down = deriveState(.down("x"), now: 0)
    let up = deriveState(.up(KeysResponse(total: 2, activeIndex: 1,
        keys: [key(0, "exhausted", false), key(1, "active", true)])), now: 1)
    let edges = transitions(prevLevel: .red, prevActiveIndex: nil, cur: up)
    assertEqual(edges.count, 1, "recover one edge")
    if case .recover(let idx) = edges[0] { assertEqual(idx, 1, "recover active idx") }
    else { assertTrue(false, "expected .recover") }
}

// --- transitions: failover edge (green->green, active index changed) ---
do {
    let prev = deriveState(.up(KeysResponse(total: 2, activeIndex: 0,
        keys: [key(0, "active", true), key(1, "active", false)])), now: 0)
    let cur = deriveState(.up(KeysResponse(total: 2, activeIndex: 1,
        keys: [key(0, "exhausted", false), key(1, "active", true)])), now: 1)
    let edges = transitions(prevLevel: prev.level, prevActiveIndex: 0, cur: cur)
    // recover? no (wasn't red). failover? yes (active index 0 -> 1).
    var sawFailover = false
    for e in edges { if case .failover(let a, let b) = e { assertEqual(a,0,"fo a"); assertEqual(b,1,"fo b"); sawFailover = true } }
    assertTrue(sawFailover, "failover edge present")
}
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd statusbar && swiftc StatusState.swift StatusStateTests.swift -o statusbar-test && ./statusbar-test`
Expected: compile error — `parseEnv`, `buildKeysURL`, `Edge`, `transitions` undefined.

- [ ] **Step 3: Write the minimal implementation**

Append to `statusbar/StatusState.swift`:

```swift
func parseEnv(_ text: String) -> [String: String] {
    var out: [String: String] = [:]
    for raw in text.split(separator: "\n", omittingEmptySubsequences: true) {
        let line = raw.trimmingCharacters(in: .whitespaces)
        if line.isEmpty || line.hasPrefix("#") { continue }
        guard let eq = line.firstIndex(of: "=") else { continue }
        let k = String(line[..<eq]).trimmingCharacters(in: .whitespaces)
        var v = String(line[line.index(after: eq)...]).trimmingCharacters(in: .whitespaces)
        if v.hasPrefix("\"") && v.hasSuffix("\"") && v.count >= 2 {
            v = String(v.dropFirst().dropLast())
        }
        out[k] = v
    }
    return out
}

func buildKeysURL(host: String, port: String) -> URL {
    URL(string: "http://\(host):\(port)/keys")!
}

enum Edge {
    case down(String)
    case recover(Int)
    case failover(Int, Int)
}

func transitions(prevLevel: Level?, prevActiveIndex: Int?, cur: StatusState) -> [Edge] {
    guard let prev = prevLevel else { return [] }  // first tick silent
    var edges: [Edge] = []
    if cur.level == .red && prev != .red {
        let reason = cur.rows.first?.detail ?? ""
        edges.append(.down(reason))
        return edges
    }
    if cur.level != .red && prev == .red {
        if let idx = cur.activeKeyIndex { edges.append(.recover(idx)) }
    }
    if cur.level != .red,
       let p = prevActiveIndex, let c = cur.activeKeyIndex, p != c {
        edges.append(.failover(p, c))
    }
    return edges
}
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd statusbar && swiftc StatusState.swift StatusStateTests.swift -o statusbar-test && ./statusbar-test`
Expected: `all tests passed`, exit 0.

- [ ] **Step 5: Commit**

```bash
cd ~/Downloads/ollama-gateway-main
git add statusbar/StatusState.swift statusbar/StatusStateTests.swift
git commit -m "feat(statusbar): parseEnv, buildKeysURL, transitions with tests"
```

---

### Task 3: The AppKit menu bar app

**Files:**
- Create: `statusbar/main.swift`  (MUST be named `main.swift` — top-level code is only allowed in a file literally named `main.swift` under multi-file `swiftc`; any other name fails with "expressions are not allowed at the top level")

**Interfaces:**
- Consumes: `deriveState`, `transitions`, `parseEnv`, `buildKeysURL`, `PollResult`, `KeysResponse`, `StatusState`, `Edge`, `Level` (all from Task 1/2).
- Produces: the runnable `ollama-status-bar` binary (via `build.sh` in Task 4).

This task has no unit tests (it is AppKit + network + osascript glue). Its correctness is verified by compilation here and manually in Task 4. The pure logic it depends on is already tested.

- [ ] **Step 1: Write the app**

Create `statusbar/main.swift` with this code (verified to compile cleanly with `swiftc -O StatusState.swift main.swift -o ollama-status-bar` on this machine):

```swift
import AppKit
import Foundation

// ---- config from .env ----
let envPath = NSHomeDirectory() + "/Downloads/ollama-gateway-main/.env"
let envText = (try? String(contentsOfFile: envPath, encoding: .utf8)) ?? ""
let env = parseEnv(envText)
let gatewayKey = env["GATEWAY_API_KEY"] ?? ""
let host = env["GATEWAY_HOST"] ?? "127.0.0.1"
let port = env["GATEWAY_PORT"] ?? "15721"
let keysURL = buildKeysURL(host: host, port: port)

// ---- app state ----
var cached: StatusState = deriveState(.down("starting…"), now: Date().timeIntervalSince1970)
var prevLevel: Level? = nil
var prevActiveIndex: Int? = nil

// ---- menu bar item ----
let app = NSApplication.shared
app.setActivationPolicy(.accessory)  // no Dock icon
let statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
let menu = NSMenu()
let menuController = MenuController()  // strong ref — NSMenu.delegate is weak
menu.delegate = menuController

// ---- notifications via osascript ----
func postNotification(_ title: String, _ message: String) {
    let p = Process()
    p.launchPath = "/usr/bin/osascript"
    func esc(_ s: String) -> String { s.replacingOccurrences(of: "\\", with: "\\\\")
                                       .replacingOccurrences(of: "\"", with: "\\\"") }
    let script = "display notification \"\(esc(message))\" with title \"\(esc(title))\""
    p.arguments = ["-e", script]
    try? p.run()
}

func handleEdges(_ edges: [Edge]) {
    for e in edges {
        switch e {
        case .down(let reason):
            postNotification("Ollama gateway", "down — \(reason)")
        case .recover(let idx):
            postNotification("Ollama gateway", "recovered (key #\(idx + 1) active)")
        case .failover(let a, let b):
            postNotification("Ollama gateway", "key failover: #\(a + 1) → #\(b + 1)")
        }
    }
}

// ---- poll ----
func poll() {
    let now = Date().timeIntervalSince1970
    var req = URLRequest(url: keysURL, timeoutInterval: 4.0)
    req.setValue("Bearer " + gatewayKey, forHTTPHeaderField: "Authorization")
    let task = URLSession.shared.dataTask(with: req) { data, response, error in
        let result: PollResult
        if error != nil {
            result = .down("connection refused")
        } else if let http = response as? HTTPURLResponse {
            if http.statusCode == 401 { result = .down("auth: /keys 401") }
            else if http.statusCode != 200 { result = .down("HTTP \(http.statusCode)") }
            else if let d = data {
                do { result = .up(try JSONDecoder().decode(KeysResponse.self, from: d)) }
                catch { result = .down("bad response") }
            } else { result = .down("empty response") }
        } else {
            result = .down("no response")
        }
        let state = deriveState(result, now: now)
        let edges = transitions(prevLevel: prevLevel,
                                 prevActiveIndex: prevActiveIndex, cur: state)
        handleEdges(edges)
        prevLevel = state.level
        prevActiveIndex = state.activeKeyIndex
        cached = state
        DispatchQueue.main.async { statusItem.button?.title = state.glyph }
    }
    if gatewayKey.isEmpty {
        // nothing to poll against meaningfully, but still mark down
        let state = deriveState(.down("not configured"), now: now)
        let edges = transitions(prevLevel: prevLevel, prevActiveIndex: prevActiveIndex, cur: state)
        handleEdges(edges)
        prevLevel = state.level; prevActiveIndex = state.activeKeyIndex; cached = state
        DispatchQueue.main.async { statusItem.button?.title = state.glyph }
        return
    }
    task.resume()
}

// ---- menu controller: rebuilds items on each open ----
final class MenuController: NSObject, NSMenuDelegate {
    func menuWillOpen(_ menu: NSMenu) {
        menu.removeAllItems()
        let head = NSMenuItem(title: cached.headline, action: nil, keyEquivalent: "")
        menu.addItem(head)
        menu.addItem(.separator())
        for row in cached.rows {
            let mark = row.isActive ? "▸ " : "   "
            menu.addItem(NSMenuItem(title: "\(mark)\(row.label) — \(row.detail)",
                                    action: nil, keyEquivalent: ""))
        }
        if let idx = cached.activeKeyIndex {
            menu.addItem(.separator())
            menu.addItem(NSMenuItem(title: "Active key: #\(idx + 1)",
                                    action: nil, keyEquivalent: ""))
        }
        menu.addItem(.separator())
        let restart = NSMenuItem(title: "Restart gateway", action: #selector(AppActions.restartGateway),
                                  keyEquivalent: "")
        restart.target = AppActions.shared
        menu.addItem(restart)
        let quit = NSMenuItem(title: "Quit", action: #selector(NSApplication.terminate(_:)),
                              keyEquivalent: "q")
        menu.addItem(quit)
    }
}

final class AppActions: NSObject {
    static let shared = AppActions()
    @objc func restartGateway() {
        let p = Process()
        p.launchPath = "/bin/launchctl"
        p.arguments = ["kickstart", "-k", "gui/" + String(getuid()) + "/com.ollama.gateway"]
        try? p.run()
    }
}

statusItem.menu = menu
statusItem.button?.title = cached.glyph

// ---- run: poll now, then every 5s ----
poll()
Timer.scheduledTimer(withTimeInterval: 5.0, repeats: true) { _ in poll() }
app.run()
```

- [ ] **Step 2: Verify it compiles**

Run: `cd statusbar && swiftc -O StatusState.swift main.swift -o ollama-status-bar`
Expected: no errors, no warnings, produces the `ollama-status-bar` binary. (Do not launch it yet — Task 4 launches it.)

- [ ] **Step 3: Commit**

```bash
cd ~/Downloads/ollama-gateway-main
git add statusbar/main.swift
git commit -m "feat(statusbar): AppKit menu bar app (poll, render, notify)"
```

---

### Task 4: build.sh, launchd plist, install + manual verification

**Files:**
- Create: `statusbar/build.sh`
- Create: `~/Library/LaunchAgents/com.ollama.statusbar.plist`

**Interfaces:**
- Produces: `statusbar/build.sh` (builds app + runs tests), the installed launchd job, and a running menu bar item.

- [ ] **Step 1: Write `build.sh`**

Create `statusbar/build.sh` (then `chmod 755`):

```bash
#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"

echo ">> building test binary and running tests"
swiftc StatusState.swift StatusStateTests.swift -o statusbar-test
./statusbar-test

echo ">> building release app"
swiftc -O StatusState.swift main.swift -o ollama-status-bar
chmod 755 ollama-status-bar

echo ">> done: $(pwd)/ollama-status-bar"
```

- [ ] **Step 2: Run build.sh and confirm tests pass + binary builds**

Run: `cd ~/Downloads/ollama-gateway-main/statusbar && chmod 755 build.sh && ./build.sh`
Expected: prints `all tests passed` then `>> done: .../statusbar/ollama-status-bar`; the binary exists.

- [ ] **Step 3: Commit build.sh**

```bash
cd ~/Downloads/ollama-gateway-main
git add statusbar/build.sh
git commit -m "feat(statusbar): build.sh (build app + run tests)"
```

- [ ] **Step 4: Write the launchd plist**

Create `~/Library/LaunchAgents/com.ollama.statusbar.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.ollama.statusbar</string>
    <key>ProgramArguments</key>
    <array>
        <string>/Users/jayansh/Downloads/ollama-gateway-main/statusbar/ollama-status-bar</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>LimitLoadToSessionType</key>
    <string>Aqua</string>
</dict>
</plist>
```

- [ ] **Step 5: Load the job and confirm the menu bar item appears**

Run:
```bash
chmod 644 ~/Library/LaunchAgents/com.ollama.statusbar.plist
launchctl load ~/Library/LaunchAgents/com.ollama.statusbar.plist 2>/dev/null || \
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.ollama.statusbar.plist
sleep 3
launchctl list | grep com.ollama.statusbar
```
Expected: a line for `com.ollama.statusbar` with a PID; a menu bar item showing 🟢 `2/2` (the gateway is up and both keys are active). Click it: dropdown shows `Gateway: up`, `Key 1 — active`, `Key 2 — active`, `Active key: #1`, `Restart gateway`, `Quit`.

If the glyph is 🔴 `DOWN`: click it and read the reason row. Most likely "auth: /keys 401" (GATEWAY_API_KEY not read — verify `.env` has `GATEWAY_API_KEY=` set) or "connection refused" (gateway not running — `launchctl list | grep com.ollama.gateway`).

- [ ] **Step 6: Manual red-state test (gateway down)**

Run:
```bash
launchctl kill TERM gui/$(id -u)/com.ollama.gateway
sleep 7
```
Expected: within ~5s the glyph becomes 🔴 `DOWN`; a macOS notification banner "Ollama gateway — down — connection refused" appears. Click the item: headline `Gateway: DOWN`, a row with `connection refused`.

Then restore:
```bash
launchctl kickstart -k gui/$(id -u)/com.ollama.gateway
sleep 7
```
Expected: glyph returns to 🟢 `2/2`; a notification "Ollama gateway — recovered (key #1 active)" appears.

(Note: the gateway plist has `KeepAlive`, so `kill TERM` will cause launchd to relaunch it immediately. To observe the DOWN state reliably, first disable KeepAlive by unloading the gateway job entirely for this test: `launchctl bootout gui/$(id -u)/com.ollama.gateway` → observe 🔴 → re-load with `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.ollama.gateway.plist` → observe 🟢. Use whichever you prefer.)

- [ ] **Step 7: Yellow/failover verification (logic already unit-tested)**

The yellow glyph (`🟡 1/2`), cooldown row text, and failover notification are covered by the Task 1/2 unit tests (`deriveState` + `transitions`). No live failover is triggered, because the gateway has no force-exhaust endpoint and disturbing the real `keys.txt` is off-limits. If a real exhaustion happens in normal use, the item will go 🟡 and post "key failover: #1 → #2" automatically.

- [ ] **Step 8: Commit the plist into the repo (not the installed copy)**

Copy the plist into the repo for versioning, keeping the installed one in `~/Library/LaunchAgents/`:

```bash
cp ~/Library/LaunchAgents/com.ollama.statusbar.plist \
   ~/Downloads/ollama-gateway-main/statusbar/com.ollama.statusbar.plist
cd ~/Downloads/ollama-gateway-main
git add statusbar/com.ollama.statusbar.plist
git commit -m "feat(statusbar): launchd plist for com.ollama.statusbar"
```

- [ ] **Step 9: Update memory**

Update the project memory file `~/.claude/projects/-Users-jayansh/memory/ollama-gateway-key-rotation.md` to note the status bar app exists: binary at `statusbar/ollama-status-bar`, launchd job `com.ollama.statusbar`, rebuild with `statusbar/build.sh`, reload after code changes with `launchctl kickstart -k gui/$(id -u)/com.ollama.statusbar`.

---

## Self-Review (run after writing)

1. **Spec coverage** — all spec sections mapped:
   - Components (Swift app, build.sh, launchd job) → Tasks 3, 4.
   - `deriveState` pure function + glyphs → Task 1.
   - Failover tracking / notifications / transitions → Task 2 + Task 3 (`handleEdges`).
   - Error handling (refused, non-200, 401, bad JSON, not configured) → Task 3 `poll()` + Task 1 `.down`.
   - Testing (unit + manual green/red) → Tasks 1-2 (unit), Task 4 steps 5-6 (manual).
   - File layout → matches File Structure above.
2. **Placeholder scan** — none; every code step contains full code.
3. **Type consistency** — `StatusState.activeKeyIndex: Int?`, `Level`, `Edge` used consistently across tasks. `transitions(prevLevel:prevActiveIndex:cur:)` signature identical in Task 2 impl and Task 3 call. `deriveState(_:now:)` identical everywhere.

## Execution Handoff

Plan complete and saved to `docs/superpowers/plans/2026-08-15-statusbar-indicator.md`. Two execution options:

1. **Subagent-Driven (recommended)** — I dispatch a fresh subagent per task, review between tasks, fast iteration.
2. **Inline Execution** — Execute tasks in this session using executing-plans, batch execution with checkpoints.

Which approach?