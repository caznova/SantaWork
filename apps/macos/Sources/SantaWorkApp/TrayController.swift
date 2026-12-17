import AppKit

/// Menu bar status item: live status + mesh topology role, quick route jumps, and server lifecycle controls.
final class TrayController: NSObject, NSMenuDelegate {
    private weak var app: SantaWorkAppDelegate?
    private let state: () -> ServerSupervisor.State
    private let port: () -> Int
    private let remoteURL: () -> String
    private let statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let menu = NSMenu()
    private let headerItem = NSMenuItem(title: "SantaWork: …", action: nil, keyEquivalent: "")
    private let roleItem = NSMenuItem(title: "Mesh: —", action: nil, keyEquivalent: "")
    private let machinesItem = NSMenuItem(title: "Switch Machine Dashboard", action: nil, keyEquivalent: "")
    private let machinesSubmenu = NSMenu(title: "Switch Machine Dashboard")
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
        machinesItem.submenu = machinesSubmenu
        menu.addItem(machinesItem)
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
        if let topo = app?.currentTopology, !topo.nodes.isEmpty {
            roleItem.title = "Mesh: \(topo.roleInfo.displayLabel)"
            populateMachinesSubmenu(topo, viewedNodeId: app?.currentViewedNodeId)
        } else {
            roleItem.title = "Mesh: —"
            populateMachinesSubmenu(.empty, viewedNodeId: nil)
        }
        if state() == .running {
            MeshRole.fetchTopology(port: currentPort) { [weak self] topo in
                guard let self else { return }
                self.roleItem.title = "Mesh: \(topo.roleInfo.displayLabel)"
                self.populateMachinesSubmenu(topo, viewedNodeId: self.app?.currentViewedNodeId)
            }
        }
    }

    private func populateMachinesSubmenu(_ topo: MeshTopology, viewedNodeId: String?) {
        machinesSubmenu.removeAllItems()
        let activeId = viewedNodeId ?? topo.selfNodeId
        if topo.nodes.isEmpty {
            let empty = NSMenuItem(title: "Local Mac Only", action: #selector(selectMachineItem(_:)), keyEquivalent: "")
            empty.target = self
            empty.representedObject = ""
            empty.state = .on
            machinesSubmenu.addItem(empty)
            return
        }
        for node in topo.nodes {
            let item = NSMenuItem(title: node.menuTitle, action: #selector(selectMachineItem(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = node.isSelf ? "" : node.nodeId
            item.state = (node.isSelf && (viewedNodeId == nil || viewedNodeId == topo.selfNodeId)) || (!node.isSelf && node.nodeId == activeId) ? .on : .off
            item.image = node.statusDotImage()
            machinesSubmenu.addItem(item)
        }
        if viewedNodeId != nil {
            machinesSubmenu.addItem(.separator())
            let back = NSMenuItem(title: "Return to This Mac", action: #selector(selectMachineItem(_:)), keyEquivalent: "")
            back.target = self
            back.representedObject = ""
            machinesSubmenu.addItem(back)
        }
    }

    @objc private func selectMachineItem(_ sender: NSMenuItem) {
        let raw = (sender.representedObject as? String) ?? ""
        app?.switchMachine(nodeId: raw.isEmpty ? nil : raw)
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

/// Polled from `/api/mesh/status` to display live Master / Peer / Standalone status in the Command Deck and menu bar.
struct MeshRoleInfo: Equatable {
    enum Kind: Equatable { case master, peer, standalone }
    let kind: Kind
    let nodeName: String

    var badgeText: String {
        switch kind {
        case .master: return nodeName.isEmpty ? "MASTER" : "MASTER · \(nodeName.uppercased())"
        case .peer: return nodeName.isEmpty ? "PEER" : "PEER · \(nodeName.uppercased())"
        case .standalone: return "LOCAL"
        }
    }

    var displayLabel: String {
        switch kind {
        case .master: return nodeName.isEmpty ? "Master" : "Master (\(nodeName))"
        case .peer: return nodeName.isEmpty ? "Peer" : "Peer (\(nodeName))"
        case .standalone: return "Standalone"
        }
    }
}

struct MeshNode: Equatable {
    let nodeId: String
    let nodeName: String
    let role: MeshRoleInfo.Kind
    let url: String
    let isSelf: Bool
    let healthy: Bool?
    let latencyMs: Double?

    var displayName: String { nodeName.isEmpty ? nodeId : nodeName }

    var roleBadge: String {
        switch role {
        case .master: return "MASTER"
        case .peer: return "PEER"
        case .standalone: return "LOCAL"
        }
    }

    var menuTitle: String {
        var label = displayName
        if isSelf { label += " (This Mac)" }
        var meta = [roleBadge]
        if !isSelf, let ms = latencyMs, healthy == true {
            meta.append("\(Int(ms.rounded())) ms")
        } else if healthy == false {
            meta.append("offline")
        }
        return "\(label)  [\(meta.joined(separator: " · "))]"
    }

    func statusDotImage() -> NSImage {
        let size = NSSize(width: 8, height: 8)
        let img = NSImage(size: size)
        img.lockFocus()
        let color: NSColor
        if isSelf || healthy == true {
            color = .systemGreen
        } else if healthy == false {
            color = .systemRed
        } else {
            color = .systemGray
        }
        color.setFill()
        NSBezierPath(ovalIn: NSRect(origin: .zero, size: size)).fill()
        img.unlockFocus()
        img.isTemplate = false
        return img
    }
}

struct MeshTopology: Equatable {
    let roleInfo: MeshRoleInfo
    let selfNodeId: String
    let nodes: [MeshNode]

    static let empty = MeshTopology(roleInfo: MeshRoleInfo(kind: .standalone, nodeName: ""), selfNodeId: "", nodes: [])

    static func parseKind(_ raw: String) -> MeshRoleInfo.Kind {
        let lower = raw.lowercased()
        if lower.contains("master") || lower.contains("primary") { return .master }
        if lower.contains("peer") || lower.contains("replica") { return .peer }
        return .standalone
    }

    static func parse(json: [String: Any]?) -> MeshTopology {
        guard let json else { return .empty }
        let roleStr = (json["role"] as? String) ?? (json["mode"] as? String) ?? ""
        let selfId = ((json["node_id"] as? String) ?? "").trimmingCharacters(in: .whitespaces)
        let selfName = ((json["node_name"] as? String) ?? selfId).trimmingCharacters(in: .whitespaces)
        let kind = parseKind(roleStr)
        let roleInfo = MeshRoleInfo(kind: kind, nodeName: selfName)

        var parsedNodes: [MeshNode] = []
        var seen = Set<String>()
        func appendNode(_ dict: [String: Any], fallbackSelf: Bool = false) {
            let nid = ((dict["node_id"] as? String) ?? "").trimmingCharacters(in: .whitespaces)
            guard !nid.isEmpty, !seen.contains(nid) else { return }
            seen.insert(nid)
            let name = ((dict["node_name"] as? String) ?? nid).trimmingCharacters(in: .whitespaces)
            let nRole = parseKind((dict["role"] as? String) ?? "")
            let url = ((dict["url"] as? String) ?? (dict["advertise_url"] as? String) ?? "").trimmingCharacters(in: .whitespaces)
            let isSelf = (dict["is_self"] as? Bool) ?? (fallbackSelf || (!selfId.isEmpty && nid == selfId))
            let healthy = dict["healthy"] as? Bool
            let latency: Double?
            if let d = dict["latency_ms"] as? Double { latency = d }
            else if let i = dict["latency_ms"] as? Int { latency = Double(i) }
            else { latency = nil }
            parsedNodes.append(MeshNode(nodeId: nid, nodeName: name, role: nRole, url: url, isSelf: isSelf, healthy: isSelf ? true : healthy, latencyMs: latency))
        }

        if let rawList = json["nodes"] as? [[String: Any]], !rawList.isEmpty {
            for entry in rawList { appendNode(entry) }
        } else if !selfId.isEmpty {
            appendNode([
                "node_id": selfId,
                "node_name": selfName,
                "role": roleStr,
                "url": (json["advertise_url"] as? String) ?? "",
                "is_self": true,
                "healthy": true,
            ], fallbackSelf: true)
            if let peers = json["peers"] as? [[String: Any]] {
                let masterId = (json["master_node_id"] as? String) ?? ""
                for p in peers {
                    var copy = p
                    if !masterId.isEmpty, (p["node_id"] as? String) == masterId {
                        copy["role"] = "master"
                        if copy["healthy"] == nil, let mh = json["master_healthy"] as? Bool { copy["healthy"] = mh }
                        if copy["latency_ms"] == nil, let ml = json["master_latency_ms"] { copy["latency_ms"] = ml }
                    }
                    appendNode(copy)
                }
            }
        }
        return MeshTopology(roleInfo: roleInfo, selfNodeId: selfId, nodes: parsedNodes)
    }

    /// Build the loopback URL to load either local (`/`) or a proxied mesh peer (`/mesh-node/<id>/`) preserving the `#/...` tab route.
    static func dashboardURL(baseURL: URL, targetNodeId: String?, currentHash: String = "#/overview") -> URL {
        var comps = URLComponents()
        comps.scheme = baseURL.scheme ?? "http"
        comps.host = baseURL.host ?? "127.0.0.1"
        comps.port = baseURL.port
        if let target = targetNodeId?.trimmingCharacters(in: .whitespacesAndNewlines), !target.isEmpty {
            let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "._-"))
            let safe = target.addingPercentEncoding(withAllowedCharacters: allowed) ?? target
            comps.path = "/mesh-node/\(safe)/"
        } else {
            comps.path = "/"
        }
        let trimmedHash = currentHash.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanFragment: String
        if trimmedHash.hasPrefix("#") {
            cleanFragment = String(trimmedHash.dropFirst())
        } else if trimmedHash.isEmpty {
            cleanFragment = "/overview"
        } else {
            cleanFragment = trimmedHash
        }
        comps.percentEncodedFragment = cleanFragment
        return comps.url ?? baseURL
    }

    /// Extract the remote node ID when `url.path` is `/mesh-node/<id>[/...]`, returning `nil` when viewing the local machine.
    static func viewedNodeId(from url: URL?, selfNodeId: String = "") -> String? {
        guard let path = url?.path else { return nil }
        let parts = path.split(separator: "/").map(String.init)
        guard parts.count >= 2, parts[0] == "mesh-node" else { return nil }
        let nodeId = parts[1]
        if nodeId.isEmpty || (!selfNodeId.isEmpty && nodeId == selfNodeId) { return nil }
        return nodeId
    }
}

enum MeshRole {
    static func fetchTopology(port: Int, completion: @escaping (MeshTopology) -> Void) {
        var request = URLRequest(url: URL(string: "http://127.0.0.1:\(port)/api/mesh/status")!)
        request.timeoutInterval = 2.5
        URLSession.shared.dataTask(with: request) { data, response, _ in
            let json = (response as? HTTPURLResponse)?.statusCode == 200
                ? data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
                : nil
            let topology = MeshTopology.parse(json: json)
            DispatchQueue.main.async { completion(topology) }
        }.resume()
    }

    static func fetch(port: Int, completion: @escaping (MeshRoleInfo) -> Void) {
        fetchTopology(port: port) { topo in completion(topo.roleInfo) }
    }
}
