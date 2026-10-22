// DjauntMemGuardBar — menu bar meter for Djaunt MemGuard.
//
// Deliberately dumb: the daemon owns all policy and publishes ~/.djaunt/memguard/state.json.
// This process only renders that file and shells back to the `memguard` CLI for
// actions, so the protection rules are enforced in exactly one place.

import Cocoa

let stateURL = FileManager.default.homeDirectoryForCurrentUser
    .appendingPathComponent(".djaunt/memguard/state.json")

final class DjauntMemGuardBar: NSObject, NSApplicationDelegate, NSMenuDelegate {

    private var statusItem: NSStatusItem!
    private var refreshTimer: Timer?
    private var state: [String: Any] = [:]

    /// The CLI lives at <repo>/bin/memguard; this app at <repo>/menubar/DjauntMemGuardBar.app.
    private lazy var cliPath: String = Bundle.main.bundleURL
        .deletingLastPathComponent()
        .deletingLastPathComponent()
        .appendingPathComponent("bin/djt-memguard")
        .path

    func applicationDidFinishLaunching(_ notification: Notification) {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        let menu = NSMenu()
        menu.delegate = self
        statusItem.menu = menu

        refresh()
        refreshTimer = Timer.scheduledTimer(withTimeInterval: 5.0, repeats: true) { [weak self] _ in
            self?.refresh()
        }
    }

    // MARK: - State

    private func refresh() {
        guard let data = try? Data(contentsOf: stateURL),
              let parsed = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            renderTitle(text: "◌ MEM —", color: .secondaryLabelColor)
            return
        }
        state = parsed

        let tier = state["tier"] as? Int ?? 0
        let paused = state["paused"] as? Bool ?? false
        let loadPercent = state["load_pct"] as? Int ?? 0

        // The item names itself rather than showing a bare dot, so it is
        // identifiable in a crowded menu bar without clicking it.
        let label = paused ? "MEM paused" : "MEM \(loadPercent)%"
        renderTitle(text: "\(glyph(forTier: tier, paused: paused)) \(label)",
                    color: color(forTier: tier, paused: paused))
    }

    /// Shape carries the tier too, so the meter still reads when colour does not.
    private func glyph(forTier tier: Int, paused: Bool) -> String {
        if paused { return "◐" }
        switch tier {
        case 2:  return "▲"
        case 1:  return "◆"
        default: return "●"
        }
    }

    private func color(forTier tier: Int, paused: Bool) -> NSColor {
        if paused { return .secondaryLabelColor }
        switch tier {
        case 2:  return .systemRed
        case 1:  return .systemOrange
        default: return .systemGreen
        }
    }

    private func renderTitle(text: String, color: NSColor) {
        statusItem.button?.attributedTitle = NSAttributedString(
            string: text,
            attributes: [
                .foregroundColor: color,
                .font: NSFont.monospacedDigitSystemFont(ofSize: 11, weight: .medium)
            ])
    }

    // MARK: - Menu

    func menuNeedsUpdate(_ menu: NSMenu) {
        refresh()
        menu.removeAllItems()

        let tierName = state["tier_name"] as? String ?? "unknown"
        let reason = state["reason"] as? String ?? "no data from daemon"
        addHeader(menu, "Djaunt MemGuard — \(tierName)")
        addInfo(menu, reason)
        menu.addItem(.separator())

        addMetric(menu, "Memory load", "\(describe("load_pct"))% of RAM")
        addMetric(menu, "Swap used", "\(describe("swap_used_gb")) GB")
        addMetric(menu, "Swap growth", "\(describe("swap_growth_gb_per_min")) GB/min")
        addMetric(menu, "Compressor", "\(describe("compressor_gb")) GB")
        menu.addItem(.separator())

        addMemoryOwners(menu)

        let reclaimable = state["reclaimable_gb"] as? Double ?? 0

        let candidates = state["candidates"] as? [[String: Any]] ?? []
        if !candidates.isEmpty {
            let reclaimTarget = state["reclaim_target_gb"] as? Double ?? 0
            addAction(menu, String(format: "Reclaim ~%.1f GB of idle tabs now", reclaimTarget), #selector(reclaimSafe))

            let reclaimItem = NSMenuItem(
                title: String(format: "Reclaim one tab — %.1f GB available", reclaimable),
                action: nil, keyEquivalent: "")
            let submenu = NSMenu()

            for candidate in candidates {
                guard let pid = candidate["pid"] as? Int,
                      let mb = candidate["mb"] as? Int else { continue }
                let app = candidate["app"] as? String ?? "?"
                let risky = (candidate["risk"] as? String) == "RISKY"
                let title = String(format: "%@  %d MB%@", app, mb, risky ? "  (reloads window)" : "")
                let item = NSMenuItem(title: title, action: #selector(reclaimOne(_:)), keyEquivalent: "")
                item.target = self
                item.tag = pid
                submenu.addItem(item)
            }
            reclaimItem.submenu = submenu
            menu.addItem(reclaimItem)
        }

        menu.addItem(.separator())
        let paused = state["paused"] as? Bool ?? false
        addAction(menu, paused ? "Resume monitoring" : "Pause for 1 hour",
                  paused ? #selector(resume) : #selector(pause))
        addAction(menu, "Drop file cache (does not free app memory)", #selector(runRelief))
        addAction(menu, "Open log", #selector(openLog))
        addAction(menu, "Quit DjauntMemGuardBar", #selector(quit))
    }

    // MARK: - Where memory is going

    private static let ownerRowsShown = 5
    private static let valueColumn = NSTextTab(textAlignment: .right, location: 300)
    private static let sessionIdleColumn = NSTextTab(textAlignment: .right, location: 300)
    private static let sessionGBColumn = NSTextTab(textAlignment: .right, location: 360)
    private static let sessionMarkerColumn = NSTextTab(textAlignment: .left, location: 380)
    private static let sessionNameMaxCharacters = 36

    private func addMemoryOwners(_ menu: NSMenu) {
        let owners = state["owners"] as? [[String: Any]] ?? []
        guard !owners.isEmpty else { return }

        addSectionHeader(menu, "Where memory is going")
        for owner in owners.prefix(Self.ownerRowsShown) {
            let label = owner["label"] as? String ?? "?"
            let line = columns([(label, .secondaryLabelColor), (gigabytes(owner["gb"]), .labelColor)],
                               stops: [Self.valueColumn], size: 12)
            let item = NSMenuItem(title: label, action: nil, keyEquivalent: "")
            item.attributedTitle = line
            if (owner["kind"] as? String) == "claude-session" {
                item.submenu = claudeSessionsMenu()
            } else {
                item.isEnabled = false
            }
            menu.addItem(item)
        }

        let findings = state["findings"] as? [String] ?? []
        if !findings.isEmpty {
            menu.addItem(.separator())
            findings.forEach { addInfo(menu, $0) }
        }
        menu.addItem(.separator())
    }

    /// List only: sessions are ended from their own terminal, never from here.
    private func claudeSessionsMenu() -> NSMenu {
        let submenu = NSMenu()
        submenu.autoenablesItems = false
        let sessions = (state["sessions"] as? [[String: Any]] ?? [])
        let stops = [Self.sessionIdleColumn, Self.sessionGBColumn, Self.sessionMarkerColumn]

        let heading = NSMenuItem(title: "Sessions", action: nil, keyEquivalent: "")
        heading.attributedTitle = columns(
            [("Session", .tertiaryLabelColor), ("Idle", .tertiaryLabelColor), ("GB", .tertiaryLabelColor)],
            stops: stops, size: 11)
        heading.isEnabled = false
        submenu.addItem(heading)

        var mcpTotal = 0.0
        for session in sessions {
            let name = truncated(session["name"] as? String ?? "?", to: Self.sessionNameMaxCharacters)
            let idleSeconds = (session["idle_s"] as? NSNumber)?.intValue ?? -1
            let isStale = session["stale"] as? Bool ?? false
            mcpTotal += (session["mcp_gb"] as? NSNumber)?.doubleValue ?? 0
            let item = NSMenuItem(title: name, action: nil, keyEquivalent: "")
            item.attributedTitle = columns(
                [(name, .labelColor), (duration(idleSeconds), .secondaryLabelColor),
                 (gigabytes(session["gb"]), .labelColor), (isStale ? "stale" : "", .systemOrange)],
                stops: stops, size: 12)
            item.isEnabled = false
            submenu.addItem(item)
        }

        submenu.addItem(.separator())
        addInfo(submenu, String(format: "%.1f GB of this is MCP servers (one set per session)", mcpTotal))
        addInfo(submenu, "Stale = idle 2+ days. /exit it; claude --resume brings it back")
        return submenu
    }

    private func columns(_ cells: [(String, NSColor)], stops: [NSTextTab], size: CGFloat) -> NSAttributedString {
        let paragraph = NSMutableParagraphStyle()
        paragraph.tabStops = stops
        let font = NSFont.monospacedDigitSystemFont(ofSize: size, weight: .regular)
        let line = NSMutableAttributedString()
        for (index, cell) in cells.enumerated() {
            let text = index == 0 ? cell.0 : "\t" + cell.0
            line.append(NSAttributedString(string: text, attributes: [
                .font: font, .foregroundColor: cell.1, .paragraphStyle: paragraph]))
        }
        return line
    }

    private func gigabytes(_ value: Any?) -> String {
        String(format: "%.1f GB", (value as? NSNumber)?.doubleValue ?? 0)
    }

    private func duration(_ seconds: Int) -> String {
        if seconds < 0 { return "?" }
        if seconds < 3600 { return "\(seconds / 60)m" }
        if seconds < 86400 { return "\(seconds / 3600)h" }
        return "\(seconds / 86400)d"
    }

    private func truncated(_ text: String, to limit: Int) -> String {
        text.count <= limit ? text : String(text.prefix(limit - 1)) + "…"
    }

    private func describe(_ key: String) -> String {
        if let value = state[key] as? Double { return String(format: "%.2f", value) }
        if let value = state[key] as? Int { return "\(value)" }
        return "—"
    }

    private func addHeader(_ menu: NSMenu, _ text: String) {
        let item = NSMenuItem(title: text, action: nil, keyEquivalent: "")
        item.attributedTitle = NSAttributedString(
            string: text, attributes: [.font: NSFont.boldSystemFont(ofSize: 13)])
        menu.addItem(item)
    }

    private func addSectionHeader(_ menu: NSMenu, _ text: String) {
        if #available(macOS 14.0, *) {
            menu.addItem(.sectionHeader(title: text))
        } else {
            addHeader(menu, text)
        }
    }

    private func addMetric(_ menu: NSMenu, _ label: String, _ value: String) {
        let item = NSMenuItem(title: label, action: nil, keyEquivalent: "")
        item.attributedTitle = columns([(label, .secondaryLabelColor), (value, .secondaryLabelColor)],
                                       stops: [Self.valueColumn], size: 11)
        item.isEnabled = false
        menu.addItem(item)
    }

    private func addInfo(_ menu: NSMenu, _ text: String) {
        let item = NSMenuItem(title: text, action: nil, keyEquivalent: "")
        item.attributedTitle = NSAttributedString(
            string: text,
            attributes: [.font: NSFont.monospacedDigitSystemFont(ofSize: 11, weight: .regular),
                         .foregroundColor: NSColor.secondaryLabelColor])
        item.isEnabled = false
        menu.addItem(item)
    }

    private func addAction(_ menu: NSMenu, _ title: String, _ selector: Selector) {
        let item = NSMenuItem(title: title, action: selector, keyEquivalent: "")
        item.target = self
        menu.addItem(item)
    }

    // MARK: - Actions

    private func runCLI(_ arguments: [String]) {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/bash")
        process.arguments = ["-lc", ([cliPath] + arguments)
            .map { "'\($0.replacingOccurrences(of: "'", with: "'\\''"))'" }
            .joined(separator: " ")]
        try? process.run()
    }

    @objc private func runRelief()   { runCLI(["relief"]) }
    @objc private func reclaimSafe() { runCLI(["reclaim", "--safe"]) }
    @objc private func pause()       { runCLI(["pause", "60"]) }
    @objc private func resume()      { runCLI(["resume"]) }

    @objc private func reclaimOne(_ sender: NSMenuItem) {
        runCLI(["reclaim", "\(sender.tag)"])
    }

    @objc private func openLog() {
        let log = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".djaunt/memguard/memguard.log")
        NSWorkspace.shared.open(log)
    }

    @objc private func openIncidents() {
        let dir = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".djaunt/memguard/incidents")
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        NSWorkspace.shared.open(dir)
    }

    @objc private func quit() { NSApplication.shared.terminate(nil) }
}

let application = NSApplication.shared
let controller = DjauntMemGuardBar()
application.delegate = controller
application.setActivationPolicy(.accessory)
application.run()
