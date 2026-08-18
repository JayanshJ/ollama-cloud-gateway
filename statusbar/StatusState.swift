import Foundation

struct KeyInfo: Decodable, Equatable {
    let index: Int
    let status: String
    let active: Bool
    let exhaustedAt: Double?
    let cooldownUntil: Double?
    let lastError: LastError?

    // Usage-rotation fields. All optional + defaulted so the app keeps working
    // against an older /keys response that lacks them (graceful decode).
    let weeklyUsage: Double?
    let dailyUsageDelta: Double?
    let dailyCapped: Bool?
    let dailyCap: Double?
    let daysLeft: Int?
    let resetAt: String?
    let hoursUntilDailyReset: Double?
    let hoursUntilWeeklyReset: Double?

    enum CodingKeys: String, CodingKey {
        case index, status, active
        case exhaustedAt = "exhausted_at"
        case cooldownUntil = "cooldown_until"
        case lastError = "last_error"
        case weeklyUsage = "weekly_usage"
        case dailyUsageDelta = "daily_usage_delta"
        case dailyCapped = "daily_capped"
        case dailyCap = "daily_cap"
        case daysLeft = "days_left"
        case resetAt = "reset_at"
        case hoursUntilDailyReset = "hours_until_daily_reset"
        case hoursUntilWeeklyReset = "hours_until_weekly_reset"
    }

    // Backward-compatible defaults so decoding an older /keys payload (without
    // the usage fields) still succeeds.
    init(index: Int, status: String, active: Bool,
         exhaustedAt: Double? = nil, cooldownUntil: Double? = nil,
         lastError: LastError? = nil,
         weeklyUsage: Double? = nil, dailyUsageDelta: Double? = nil,
         dailyCapped: Bool? = nil, dailyCap: Double? = nil,
         daysLeft: Int? = nil, resetAt: String? = nil,
         hoursUntilDailyReset: Double? = nil,
         hoursUntilWeeklyReset: Double? = nil) {
        self.index = index; self.status = status; self.active = active
        self.exhaustedAt = exhaustedAt; self.cooldownUntil = cooldownUntil
        self.lastError = lastError
        self.weeklyUsage = weeklyUsage; self.dailyUsageDelta = dailyUsageDelta
        self.dailyCapped = dailyCapped; self.dailyCap = dailyCap
        self.daysLeft = daysLeft; self.resetAt = resetAt
        self.hoursUntilDailyReset = hoursUntilDailyReset
        self.hoursUntilWeeklyReset = hoursUntilWeeklyReset
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        self.init(
            index: try c.decode(Int.self, forKey: .index),
            status: try c.decode(String.self, forKey: .status),
            active: try c.decode(Bool.self, forKey: .active),
            exhaustedAt: try c.decodeIfPresent(Double.self, forKey: .exhaustedAt),
            cooldownUntil: try c.decodeIfPresent(Double.self, forKey: .cooldownUntil),
            lastError: try c.decodeIfPresent(LastError.self, forKey: .lastError),
            weeklyUsage: try c.decodeIfPresent(Double.self, forKey: .weeklyUsage),
            dailyUsageDelta: try c.decodeIfPresent(Double.self, forKey: .dailyUsageDelta),
            dailyCapped: try c.decodeIfPresent(Bool.self, forKey: .dailyCapped),
            dailyCap: try c.decodeIfPresent(Double.self, forKey: .dailyCap),
            daysLeft: try c.decodeIfPresent(Int.self, forKey: .daysLeft),
            resetAt: try c.decodeIfPresent(String.self, forKey: .resetAt),
            hoursUntilDailyReset: try c.decodeIfPresent(Double.self, forKey: .hoursUntilDailyReset),
            hoursUntilWeeklyReset: try c.decodeIfPresent(Double.self, forKey: .hoursUntilWeeklyReset)
        )
    }
}

// The gateway returns last_error as an object {"status":429,"snippet":"..."}.
// Modeling it as a struct (not String?) avoids the decode crash that previously
// made the status bar show a false DOWN whenever any key had a last_error.
struct LastError: Decodable, Equatable {
    let status: Int?
    let snippet: String?

    var display: String { snippet ?? (status.map { "HTTP \($0)" } ?? "") }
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
    // Raw key info for the custom-view menu renderer (nil when down).
    let keyInfos: [KeyInfo]?
    // Cumulative all-time token totals from Claude Code's stats-cache.json.
    // nil when unavailable (file missing/unreadable) so the row hides cleanly.
    let tokenTotals: TokenTotals?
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

/// Cumulative token totals read from Claude Code's stats-cache.json. The menu
/// bar shows these as a "Total used" row so the user can see all-time usage at
/// a glance, independent of the per-key weekly/daily bars.
struct TokenTotals: Equatable {
    let inputTokens: Int64
    let outputTokens: Int64
}

/// Parse stats-cache.json and sum per-model token counts across ALL models.
/// "input" includes cache reads + cache creation, since those are the bulk of
/// real usage and "total tokens used" should mean everything that went in.
/// Returns nil on any read/parse failure so the caller can hide the row.
func loadTokenTotals(statsPath: String) -> TokenTotals? {
    guard let data = try? Data(contentsOf: URL(fileURLWithPath: statsPath)) else { return nil }
    guard let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
    guard let usage = root["modelUsage"] as? [String: Any] else { return nil }
    var inp: Int64 = 0
    var out: Int64 = 0
    for (_, v) in usage {
        guard let m = v as? [String: Any] else { continue }
        inp += num64(m["inputTokens"]) + num64(m["cacheReadInputTokens"]) + num64(m["cacheCreationInputTokens"])
        out += num64(m["outputTokens"])
    }
    return TokenTotals(inputTokens: inp, outputTokens: out)
}

private func num64(_ v: Any?) -> Int64 {
    (v as? NSNumber)?.int64Value ?? 0
}

/// Compact token formatting: 3.29B / 17.9M / 842k / 999. Raw comma numbers
/// overflow the 340px menu width, so suffixes keep the row on one line.
func formatTokens(_ n: Int64) -> String {
    let absN = n < 0 ? -n : n
    if absN >= 1_000_000_000 {
        return String(format: "%.2fB", Double(n) / 1_000_000_000)
    } else if absN >= 1_000_000 {
        return String(format: "%.1fM", Double(n) / 1_000_000)
    } else if absN >= 1_000 {
        return "\(absN / 1_000)k"
    }
    return "\(n)"
}

/// Format an hours value compactly: <24h -> "Xh", >=24h -> "Xd Yh".
func formatHours(_ hours: Double) -> String {
    let h = max(0, Int(hours.rounded()))
    if h < 24 { return "\(h)h" }
    let d = h / 24
    let rem = h % 24
    return rem == 0 ? "\(d)d" : "\(d)d \(rem)h"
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
        if let err = k.lastError, !err.display.isEmpty {
            return KeyRow(label: label, detail: "error: \(truncate(err.display, 60))",
                          isActive: k.active)
        }
        return KeyRow(label: label, detail: "exhausted", isActive: k.active)
    }
    if let err = k.lastError, !err.display.isEmpty {
        return KeyRow(label: label, detail: "error: \(truncate(err.display, 60))",
                      isActive: k.active)
    }
    // Active key: show weekly usage + a daily-cap progress bar.
    let detail = activeDetail(k)
    return KeyRow(label: label, detail: detail, isActive: k.active)
}

/// Structured per-key data for the custom-view menu renderer.
/// Ratios are 0.0...1.0 (clamped); nil means "unknown / not available" so the
/// renderer can hide that row (e.g. daysLeft is nil against an older gateway).
struct KeyViewData: Equatable {
    let index: Int
    let isActive: Bool
    let status: String             // "active" | "exhausted"
    let weeklyPct: Int?            // 0...100 weekly usage
    let daysLeft: Int?             // floored days to reset
    let dailyCapPct: Int?          // daily cap as % of weekly limit, 0...100
    let todayPct: Int?             // today's usage as % of daily cap, 0...100
    let todayRatio: Double?        // 0...1, for the drawn bar
    let capped: Bool
    let errorText: String?         // non-nil if the key has an error to show
    let cooldownSec: Int?          // seconds of cooldown remaining (if exhausted)
    let hoursUntilDailyReset: Double?   // until local midnight
    let hoursUntilWeeklyReset: Double?  // until weekly limit reset
}

/// Build structured view data for a key. nil optional fields mean "unknown".
func viewDataForKey(_ k: KeyInfo, now: Double) -> KeyViewData {
    var errorText: String? = nil
    var cooldown: Int? = nil
    if k.status == "exhausted" {
        if let until = k.cooldownUntil, until > now {
            cooldown = Int((until - now).rounded())
        } else if let err = k.lastError, !err.display.isEmpty {
            errorText = truncate(err.display, 60)
        } else {
            errorText = "exhausted"
        }
    } else if let err = k.lastError, !err.display.isEmpty {
        errorText = truncate(err.display, 60)
    }
    let weeklyPct: Int? = k.weeklyUsage.map { Int(($0 * 100).rounded()) }
    let daysLeft: Int? = k.daysLeft
    let dailyCapPct: Int? = k.dailyCap.map { Int(($0 * 100).rounded()) }
    var todayPct: Int? = nil
    var todayRatio: Double? = nil
    if let cap = k.dailyCap, cap > 0 {
        let delta = k.dailyUsageDelta ?? 0.0
        let r = max(0.0, min(1.0, delta / cap))
        todayRatio = r
        todayPct = Int((r * 100).rounded())
    }
    return KeyViewData(
        index: k.index, isActive: k.active, status: k.status,
        weeklyPct: weeklyPct, daysLeft: daysLeft, dailyCapPct: dailyCapPct,
        todayPct: todayPct, todayRatio: todayRatio,
        capped: k.dailyCapped == true, errorText: errorText, cooldownSec: cooldown,
        hoursUntilDailyReset: k.hoursUntilDailyReset,
        hoursUntilWeeklyReset: k.hoursUntilWeeklyReset
    )
}

/// Build the detail string for an active key: weekly usage %, days left, and a
/// text progress bar of today's usage against the daily cap. If the usage
/// fields are absent (older gateway), falls back to just "active".
func activeDetail(_ k: KeyInfo) -> String {
    guard let weekly = k.weeklyUsage else { return "active" }
    let pct = Int((weekly * 100).rounded())
    var parts: [String] = ["wk \(pct)%"]
    if let dl = k.daysLeft { parts.append("\(dl)d left") }
    if k.dailyCapped == true { parts.append("CAPPED") }
    let bar = dailyBar(k)
    return parts.joined(separator: " ") + "  " + bar
}

/// A compact text progress bar of daily usage vs the daily cap, e.g. "▰▰▱▱ 50%".
/// 8 cells, filled proportional to daily_usage_delta / daily_cap (clamped 0..1).
/// Returns "" if the needed fields are missing.
func dailyBar(_ k: KeyInfo) -> String {
    guard let cap = k.dailyCap, cap > 0 else { return "" }
    let delta = k.dailyUsageDelta ?? 0.0
    let ratio = max(0.0, min(1.0, delta / cap))
    let cells = 8
    let filled = Int((ratio * Double(cells)).rounded())
    let bar = String(repeating: "▰", count: filled) +
              String(repeating: "▱", count: cells - filled)
    let pct = Int((ratio * 100).rounded())
    return "\(bar) \(pct)%"
}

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

func deriveState(_ result: PollResult, now: Double,
                  statsPath: String = defaultStatsPath) -> StatusState {
    // Token totals are independent of gateway health — show the row even
    // when the gateway is down, as long as stats-cache.json is readable.
    let totals = loadTokenTotals(statsPath: statsPath)
    switch result {
    case .down(let reason):
        return StatusState(level: .red, glyph: "🔴 DOWN",
                           headline: "Gateway: DOWN",
                           rows: [KeyRow(label: "Gateway", detail: reason,
                                         isActive: false)],
                           activeKeyIndex: nil,
                           keyInfos: nil,
                           tokenTotals: totals)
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
                           activeKeyIndex: resp.activeIndex,
                           keyInfos: resp.keys,
                           tokenTotals: totals)
    }
}

/// Default path to Claude Code's cumulative stats file. Overridable in
/// deriveState only so tests can point it at fixtures.
private let defaultStatsPath = NSHomeDirectory() + "/.claude/stats-cache.json"