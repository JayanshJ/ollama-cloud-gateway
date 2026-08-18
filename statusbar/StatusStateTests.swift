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
         exhaustedAt: Double? = nil, cooldownUntil: Double? = nil,
         lastError: LastError? = nil,
         weeklyUsage: Double? = nil, dailyUsageDelta: Double? = nil,
         dailyCapped: Bool? = nil, dailyCap: Double? = nil,
         daysLeft: Int? = nil) -> KeyInfo {
    KeyInfo(index: index, status: status, active: active,
            exhaustedAt: exhaustedAt, cooldownUntil: cooldownUntil,
            lastError: lastError,
            weeklyUsage: weeklyUsage, dailyUsageDelta: dailyUsageDelta,
            dailyCapped: dailyCapped, dailyCap: dailyCap,
            daysLeft: daysLeft)
}

@main
struct TestRunner {
    static func main() {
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
                key(0, "exhausted", false, lastError: LastError(status: 429, snippet: "quota exceeded")),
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

        // --- daily bar + usage detail tests ---
        DailyBarTests.run()

        // --- token totals (formatting, parsing, field population) ---
        TokenTotalsTests.run()

        // --- viewDataForKey: structured fields for the custom renderer ---
        do {
            let k = key(0, "active", true, weeklyUsage: 0.20, dailyUsageDelta: 0.07,
                        dailyCap: 0.14, daysLeft: 5)
            let v = viewDataForKey(k, now: 0)
            assertEqual(v.weeklyPct, 20, "vd weekly pct")
            assertEqual(v.daysLeft, 5, "vd days left")
            assertEqual(v.dailyCapPct, 14, "vd cap pct")
            assertEqual(v.todayPct, 50, "vd today pct")
            assertTrue(abs((v.todayRatio ?? -1) - 0.5) < 0.001, "vd today ratio")
            assertTrue(!v.capped, "vd not capped")
            assertTrue(v.errorText == nil, "vd no error")
        }
        do {
            // capped key: today delta exceeds cap -> ratio clamps to 1.0
            let k = key(0, "active", true, weeklyUsage: 0.30, dailyUsageDelta: 0.20,
                        dailyCapped: true, dailyCap: 0.14, daysLeft: 4)
            let v = viewDataForKey(k, now: 0)
            assertTrue(v.capped, "vd capped flag")
            assertEqual(v.todayPct, 100, "vd today clamps to 100")
            assertTrue(abs((v.todayRatio ?? -1) - 1.0) < 0.001, "vd ratio clamps 1.0")
        }
        do {
            // exhausted key -> errorText/cooldownSec populated, no usage bars
            let k = key(0, "exhausted", false, exhaustedAt: 1000, cooldownUntil: 1723)
            let v = viewDataForKey(k, now: 1000)
            assertEqual(v.cooldownSec, 723, "vd cooldown seconds")
            assertTrue(v.weeklyPct == nil, "vd exhausted no weekly")
        }
        do {
            // old payload (no usage fields) -> optionals nil, no crash
            let k = key(0, "active", true)
            let v = viewDataForKey(k, now: 0)
            assertTrue(v.weeklyPct == nil && v.daysLeft == nil && v.todayPct == nil, "vd old payload nils")
        }

        if failures > 0 {
            print("\(failures) test(s) FAILED")
            exit(1)
        }
        print("all tests passed")
    }
}

// Token-totals tests: formatting + parsing stats-cache.json + the field
// being populated on both up and down states (totals are independent of
// gateway health).
enum TokenTotalsTests {
    static func run() {
        // --- formatTokens: compact suffixes ---
        assertEqual(formatTokens(0), "0", "fmt 0")
        assertEqual(formatTokens(999), "999", "fmt 999")
        assertEqual(formatTokens(1_000), "1k", "fmt 1k")
        assertEqual(formatTokens(842_000), "842k", "fmt 842k")
        assertEqual(formatTokens(17_926_775), "17.9M", "fmt 17.9M")
        assertEqual(formatTokens(3_288_575_643), "3.29B", "fmt 3.29B")

        // --- loadTokenTotals: parse a realistic stats-cache.json ---
        // Sums inputTokens + cacheRead + cacheCreation across models.
        let tmp = NSTemporaryDirectory() + "stats-cache-test-\(getpid()).json"
        let json = """
        {"version":5,"lastComputedDate":"2026-08-18","modelUsage":{
          "glm-5.2":{"inputTokens":1000,"outputTokens":200,
                     "cacheReadInputTokens":500,"cacheCreationInputTokens":300},
          "claude-opus-4-8":{"inputTokens":2000,"outputTokens":400,
                     "cacheReadInputTokens":1000,"cacheCreationInputTokens":600}
        }}
        """.data(using: .utf8)!
        try? json.write(to: URL(fileURLWithPath: tmp))
        let t = loadTokenTotals(statsPath: tmp)
        assertTrue(t != nil, "totals parsed")
        // input = (1000+500+300) + (2000+1000+600) = 5400
        assertEqual(t!.inputTokens, 5400, "totals input sum incl cache")
        // output = 200 + 400 = 600
        assertEqual(t!.outputTokens, 600, "totals output sum")
        try? FileManager.default.removeItem(at: URL(fileURLWithPath: tmp))

        // --- loadTokenTotals: missing file -> nil (no throw) ---
        assertTrue(loadTokenTotals(statsPath: "/no/such/path_xyz") == nil,
                   "missing stats file -> nil")

        // --- loadTokenTotals: malformed JSON -> nil ---
        let bad = NSTemporaryDirectory() + "stats-bad-\(getpid()).json"
        try? "not json".data(using: .utf8)!.write(to: URL(fileURLWithPath: bad))
        assertTrue(loadTokenTotals(statsPath: bad) == nil, "bad json -> nil")
        try? FileManager.default.removeItem(at: URL(fileURLWithPath: bad))

        // --- deriveState populates tokenTotals on UP and DOWN ---
        // Use a stats path that doesn't exist so totals are nil in both
        // states (verifies the field is threaded through both branches and
        // that nil degrades cleanly).
        let noStats = "/no/such/stats-\(getpid()).json"
        let up = deriveState(.up(KeysResponse(total: 1, activeIndex: 0,
            keys: [key(0, "active", true)])), now: 0, statsPath: noStats)
        assertTrue(up.tokenTotals == nil, "up totals nil when no file")
        let down = deriveState(.down("x"), now: 0, statsPath: noStats)
        assertTrue(down.tokenTotals == nil, "down totals nil when no file")
    }
}

// Separate runner for the daily-bar tests (compiled in the same binary).
enum DailyBarTests {
    static func run() {
        // bar at 0%: empty
        let k0 = key(0, "active", true, weeklyUsage: 0.2, dailyUsageDelta: 0.0,
                     dailyCap: 0.14, daysLeft: 5)
        assertEqual(dailyBar(k0), "▱▱▱▱▱▱▱▱ 0%", "bar 0%")

        // bar at 50%: delta 0.07 / cap 0.14 -> 4 of 8 filled
        let k50 = key(0, "active", true, weeklyUsage: 0.2, dailyUsageDelta: 0.07,
                      dailyCap: 0.14, daysLeft: 5)
        assertEqual(dailyBar(k50), "▰▰▰▰▱▱▱▱ 50%", "bar 50%")

        // bar clamps at 100%: delta > cap
        let kover = key(0, "active", true, weeklyUsage: 0.2, dailyUsageDelta: 0.30,
                        dailyCap: 0.14, daysLeft: 5)
        assertEqual(dailyBar(kover), "▰▰▰▰▰▰▰▰ 100%", "bar clamp 100%")

        // bar missing cap -> ""
        let knocap = key(0, "active", true, weeklyUsage: 0.2, dailyUsageDelta: 0.07)
        assertEqual(dailyBar(knocap), "", "bar no cap -> empty")

        // activeDetail includes weekly %, days left, and bar
        let s = deriveState(.up(KeysResponse(total: 1, activeIndex: 0, keys: [
            key(0, "active", true, weeklyUsage: 0.20, dailyUsageDelta: 0.07,
                dailyCap: 0.14, daysLeft: 5)
        ])), now: 0)
        assertEqual(s.rows[0].detail, "wk 20% 5d left  ▰▰▰▰▱▱▱▱ 50%", "active detail")

        // CAPPED marker when daily_capped is true
        let sc = deriveState(.up(KeysResponse(total: 1, activeIndex: 0, keys: [
            key(0, "active", true, weeklyUsage: 0.30, dailyUsageDelta: 0.20,
                dailyCapped: true, dailyCap: 0.14, daysLeft: 4)
        ])), now: 0)
        assertTrue(sc.rows[0].detail.contains("CAPPED"), "capped marker present")

        // Old /keys payload (no usage fields) -> detail "active", no crash
        let oldResp = KeysResponse(total: 1, activeIndex: 0, keys: [
            key(0, "active", true)
        ])
        let so = deriveState(.up(oldResp), now: 0)
        assertEqual(so.rows[0].detail, "active", "old payload fallback")

        // last_error as object decodes without crashing (the old false-DOWN bug)
        do {
            let json = """
            {"total":1,"active_index":0,"keys":[{"index":0,"status":"exhausted",
            "active":false,"exhausted_at":1000,"cooldown_until":null,
            "last_error":{"status":429,"snippet":"weekly usage limit"}}]}
            """.data(using: .utf8)!
            let resp = try JSONDecoder().decode(KeysResponse.self, from: json)
            assertEqual(resp.keys[0].lastError?.snippet, "weekly usage limit", "last_error object decode")
            let s = deriveState(.up(resp), now: 1001)
            assertEqual(s.rows[0].detail, "error: weekly usage limit", "last_error row detail")
        } catch {
            assertTrue(false, "last_error object decode threw: \(error)")
        }
    }
}