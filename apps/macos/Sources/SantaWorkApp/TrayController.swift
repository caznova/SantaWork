import AppKit

/// Menu bar item: live status + mesh role, quick actions, quit.
final class TrayController: NSObject, NSMenuDelegate {
    private weak var app: SantaWorkAppDelegate?
    private let state: () -> ServerSupervisor.State
    private let port: () -> Int
    private let remoteURL: () -> String
    private let statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let menu = NSMenu()
    private let headerItem = NSMenuItem(title: "SantaWork: …", action: nil, keyEquivalent: "")
    private let roleItem = NSMenuItem(title: "Network: —", action: nil, keyEquivalent: "")
    private let remoteItem = NSMenuItem(title: "Copy Remote / Funnel URL", action: #selector(copyRemoteAction), keyEquivalent: "")

    init(app: SantaWorkAppDelegate, state: @escaping () -> ServerSupervisor.State, port: @escaping () -> Int, remoteURL: @escaping () -> String) {
        self.app = app
        self.state = state
        self.port = port
        self.remoteURL = remoteURL
        super.init()
        menu.delegate = self
        menu.addItem(headerItem)
        menu.addItem(roleItem)
        menu.addItem(.separator())
        add("Open Mission Control", "o", #selector(openAction))
        add("Open WebView in Browser", "", #selector(openBrowserAction))
        add("Copy Mod Connect URL", "", #selector(copyConnectAction))
        remoteItem.target = self
        menu.addItem(remoteItem)
        add("Configure Port & Remote Access…", "", #selector(configureAction))
        menu.addItem(.separator())
        add("Restart Background Server", "", #selector(restartAction))
        add("Quit SantaWork", "q", #selector(quitAction))
        statusItem.menu = menu
        if let image = NSImage(systemSymbolName: "network", accessibilityDescription: "SantaWork") {
            image.isTemplate = true
            statusItem.button?.image = image
        } else {
            statusItem.button?.title = "SW"
        }
    }

    func validateMenuItem(_ menuItem: NSMenuItem) -> Bool {
        menuItem != remoteItem || !remoteURL().isEmpty
    }

    func menuNeedsUpdate(_ menu: NSMenu) {
        app?.reloadConfiguration()
        let currentPort = port()
        let word: String
        switch state() {
        case .running: word = "Running (:\(currentPort))"
        case .starting: word = "Starting… (:\(currentPort))"
        case .stopping: word = "Stopping…"
        case .crashed(let reason): word = "Stopped — \(reason)"
        case .idle: word = "Stopped"
        }
        headerItem.title = "SantaWork: \(word)"
        roleItem.title = "Network: —"
        if state() == .running {
            MeshRole.fetch(port: currentPort) { [weak self] role in self?.roleItem.title = "Network: \(role)" }
        }
    }

    private func add(_ title: String, _ key: String, _ action: Selector) {
        let item = NSMenuItem(title: title, action: action, keyEquivalent: key)
        item.target = self
        menu.addItem(item)
    }

    @objc private func openAction() { app?.showMissionControl() }
    @objc private func openBrowserAction() { app?.openInBrowser() }
    @objc private func copyConnectAction() { app?.copyConnectURL() }
    @objc private func copyRemoteAction() { app?.copyRemoteURL() }
    @objc private func configureAction() { app?.configurePortAndRemote() }
    @objc private func restartAction() { app?.restartServer() }
    @objc private func quitAction() { app?.quit() }

    /// Sheet with Listen Port / Bind Address / Public Funnel URL; returns the validated values on Save, nil on Cancel.
    static func askForConfiguration(_ current: DesktopConfig, configPath: String) -> DesktopConfig? {
        let alert = NSAlert()
        alert.messageText = "Port & Remote Access"
        alert.informativeText = "Saved to \(configPath). Changing the port or bind address restarts the background server. 0.0.0.0 exposes it to your LAN (use a Funnel URL for public access)."
        alert.alertStyle = .informational
        let portField = NSTextField(string: String(current.port))
        portField.placeholderString = String(DesktopConfig.defaultPort)
        let bindPopup = NSPopUpButton(frame: .zero, pullsDown: false)
        bindPopup.addItems(withTitles: ["127.0.0.1", "0.0.0.0"])
        bindPopup.selectItem(withTitle: current.host)
        let remoteField = NSTextField(string: current.remoteURL)
        remoteField.placeholderString = "https://example.trycloudflare.com"
        func row(_ title: String, _ field: NSView) -> [NSView] {
            let label = NSTextField(labelWithString: title)
            label.alignment = .right
            return [label, field]
        }
        let form = NSGridView(views: [row("Listen Port:", portField), row("Bind Address:", bindPopup), row("Public Funnel URL:", remoteField)])
        form.xPlacement = .leading
        form.column(at: 1).xPlacement = .fill
        form.rowSpacing = 8
        form.frame = NSRect(x: 0, y: 0, width: 440, height: form.fittingSize.height)
        alert.accessoryView = form
        alert.addButton(withTitle: "Save")
        alert.addButton(withTitle: "Cancel")
        while true {
            NSApp.activate(ignoringOtherApps: true)
            guard alert.runModal() == .alertFirstButtonReturn else { return nil }
            let text = portField.stringValue.trimmingCharacters(in: .whitespaces)
            guard let port = DesktopConfig.validPort(Int(text)) else {
                let error = NSAlert()
                error.messageText = "Port must be a number between 1 and 65535."
                error.alertStyle = .warning
                error.runModal()
                continue
            }
            var updated = current
            updated.port = port
            updated.host = bindPopup.titleOfSelectedItem ?? current.host
            updated.remoteURL = remoteField.stringValue.trimmingCharacters(in: .whitespaces)
            return updated
        }
    }
}

/// Lightly polled from /api/mesh/status when the menu opens; anything else is Standalone.
enum MeshRole {
    static func fetch(port: Int, completion: @escaping (String) -> Void) {
        var request = URLRequest(url: URL(string: "http://127.0.0.1:\(port)/api/mesh/status")!)
        request.timeoutInterval = 2
        URLSession.shared.dataTask(with: request) { data, response, _ in
            let json = (response as? HTTPURLResponse)?.statusCode == 200 ? data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } : nil
            let role = ((json?["role"] as? String) ?? (json?["mode"] as? String) ?? "").lowercased()
            let name = role.contains("master") || role.contains("primary") ? "Master" : role.contains("peer") || role.contains("replica") ? "Peer" : "Standalone"
            DispatchQueue.main.async { completion(name) }
        }.resume()
    }
}
