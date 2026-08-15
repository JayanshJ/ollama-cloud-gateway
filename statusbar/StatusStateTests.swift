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
         lastError: String? = nil) -> KeyInfo {
    KeyInfo(index: index, status: status, active: active,
            exhaustedAt: exhaustedAt, cooldownUntil: cooldownUntil,
            lastError: lastError)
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

        if failures > 0 {
            print("\(failures) test(s) FAILED")
            exit(1)
        }
        print("all tests passed")
    }
}