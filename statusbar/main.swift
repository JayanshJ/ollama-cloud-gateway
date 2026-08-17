import AppKit
import Foundation

// ---- config from .env ----
// Canonical gateway dir is ~/Developer/ollama-gateway/ (the old
// ~/Downloads/ollama-gateway-main/ was deleted 2026-08-17; pointing here keeps
// the app reading the same .env the gateway uses).
let envPath = NSHomeDirectory() + "/Developer/ollama-gateway/.env"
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
// Schedule the timer in .commonModes (not the default mode) so it keeps firing
// while a menu is open or the app is in event-tracking mode. A default-mode
// Timer scheduled via scheduledTimer stops firing in those states, which left
// the status bar stuck on a stale state (e.g. "DOWN" caught during a gateway
// restart) until the next manual interaction.
poll()
let timer = Timer(timeInterval: 5.0, repeats: true) { _ in poll() }
RunLoop.main.add(timer, forMode: .common)
app.run()