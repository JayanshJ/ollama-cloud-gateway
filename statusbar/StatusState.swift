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
        if let err = k.lastError {
            return KeyRow(label: label, detail: "error: \(truncate(err, 60))",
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