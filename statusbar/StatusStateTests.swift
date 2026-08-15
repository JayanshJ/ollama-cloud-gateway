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

        if failures > 0 {
            print("\(failures) test(s) FAILED")
            exit(1)
        }
        print("all tests passed")
    }
}