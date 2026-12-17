import AppKit
import WebKit

/// What the red close button / Cmd+W does.
enum CloseAction: Equatable { case hideToTray, quit }

enum ClosePolicy {
    /// The window only closes for real while the app is quitting; otherwise it hides to the menu bar tray and the server keeps running.
    static func action(isQuitting: Bool) -> CloseAction { isQuitting ? .quit : .hideToTray }
}

final class SantaWorkAppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private let configuration: AppConfiguration
    private let supervisor: ServerSupervisor
    private var windowController: MainWindowController!
    private var tray: TrayController!
    private let machinesMenu = NSMenu(title: "Machines")
    private(set) var isQuitting = false

    var currentTopology: MeshTopology { windowController?.currentTopology ?? .empty }
    var currentViewedNodeId: String? { windowController?.viewedNodeId }

    init(configuration: AppConfiguration) {
        self.configuration = configuration
        let effective = configuration.effective
        supervisor = ServerSupervisor(
            command: configuration.serverCommand ?? [],
            port: effective.port,
            host: effective.host,
            logDirectory: configuration.logsDirectory,
            autoStart: effective.autoStartServer
        )
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        var resolvedIcon: NSImage?
        if let iconURL = Bundle.main.url(forResource: "AppIcon", withExtension: "icns")
            ?? configuration.repoRoot?.appendingPathComponent("apps/macos/Resources/AppIcon.icns"),
           let icon = NSImage(contentsOf: iconURL) {
            NSApp.applicationIconImage = icon
            resolvedIcon = icon
        }
        buildMainMenu()
        NSApp.setActivationPolicy(.regular)
        let controller = MainWindowController(dashboardURL: configuration.effective.dashboardURL, appIcon: resolvedIcon)
        windowController = controller
        controller.window.delegate = self
        controller.onCopyConnect = { [weak self] in self?.copyConnectURL() }
        controller.onTopologyChanged = { [weak self] _, _ in self?.rebuildMachinesMenu() }
        controller.onRetry = { [weak self] in
            guard let self else { return }
            if self.supervisor.state == .running { self.windowController.reloadPage() } else { self.supervisor.restart() }
        }
        rebuildMachinesMenu()
        tray = TrayController(
            app: self,
            state: { [weak self] in self?.supervisor.state ?? .idle },
            port: { [weak self] in self?.configuration.effective.port ?? 0 },
            remoteURL: { [weak self] in self?.configuration.stored.remoteURL ?? "" }
        )
        supervisor.onStateChange = { [weak self] state in self?.windowController.apply(state) }
        controller.showWindow()
        if configuration.serverCommand == nil {
            controller.apply(.crashed("dashboard/server.py not found. Set SANTAWORK_ROOT or repo_root in \(configuration.configURL.path)."))
        } else {
            supervisor.start()
        }
    }

    // MARK: - Close-to-tray

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        switch ClosePolicy.action(isQuitting: isQuitting) {
        case .hideToTray:
            sender.orderOut(nil)
            NSApp.setActivationPolicy(.accessory)
            return false
        case .quit:
            return true
        }
    }

    func window(_ window: NSWindow, willUseFullScreenContentSize proposedSize: NSSize) -> NSSize {
        if let screenSize = window.screen?.frame.size {
            return NSSize(width: min(proposedSize.width, screenSize.width), height: min(proposedSize.height, screenSize.height))
        }
        return proposedSize
    }

    func windowDidEnterFullScreen(_ notification: Notification) {
        windowController?.clampFullScreenFrameIfNeeded()
    }

    func windowDidResize(_ notification: Notification) {
        windowController?.clampFullScreenFrameIfNeeded()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showMissionControl()
        return false
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        isQuitting = true
        return .terminateNow
    }

    func applicationWillTerminate(_ notification: Notification) {
        isQuitting = true
        supervisor.stop()
    }

    func showMissionControl() {
        NSApp.setActivationPolicy(.regular)
        windowController.window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func quit() {
        isQuitting = true
        supervisor.stop()
        NSApp.terminate(nil)
    }

    // MARK: - Tray & Machine Switcher actions

    func openInBrowser() { NSWorkspace.shared.open(windowController?.activeDashboardURL ?? configuration.effective.dashboardURL) }

    func copyConnectURL() { copy((windowController?.activeDashboardURL ?? configuration.effective.dashboardURL).absoluteString) }

    func copyRemoteURL() { copy(configuration.stored.remoteURL) }

    func switchMachine(nodeId: String?) {
        showMissionControl()
        windowController?.switchToNode(nodeId)
    }

    func configurePortAndRemote() {
        guard let updated = TrayController.askForConfiguration(configuration.stored, configPath: configuration.configURL.path) else { return }
        let effective = configuration.effective
        let connectionChanged = updated.port != effective.port || updated.host != effective.host
        do {
            try configuration.save(updated)
        } catch {
            NSAlert(error: error).runModal()
            return
        }
        guard connectionChanged else { return }
        supervisor.stop()
        supervisor.port = configuration.effective.port
        supervisor.host = configuration.effective.host
        windowController.update(url: configuration.effective.dashboardURL)
        supervisor.start()
    }

    func restartServer() { supervisor.restart() }

    func reloadConfiguration() { configuration.reload() }

    // MARK: - Menu & shortcuts

    private func buildMainMenu() {
        let main = NSMenu()
        main.addItem(submenu("SantaWork", [
            item("Open Mission Control", "o", #selector(openMissionControl)),
            .separator(),
            item("Quit SantaWork", "q", #selector(quitAction)),
        ]))
        main.addItem(submenu("File", [
            item("Close Window", "w", #selector(NSWindow.performClose(_:))),
            item("Reload", "r", #selector(reloadAction)),
        ]))
        let editItems = [
            item("Undo", "z", Selector(("undo:"))),
            item("Redo", "Z", Selector(("redo:"))),
            .separator(),
            item("Cut", "x", #selector(NSText.cut(_:))),
            item("Copy", "c", #selector(NSText.copy(_:))),
            item("Paste", "v", #selector(NSText.paste(_:))),
            .separator(),
            item("Select All", "a", #selector(NSText.selectAll(_:))),
        ]
        for editItem in editItems { editItem.target = nil } // first responder: makes ⌘C/⌘V/⌘X/⌘A work in WKWebView
        main.addItem(submenu("Edit", editItems))
        main.addItem(submenu("View", [
            item("Zoom In", "=", #selector(zoomInAction)),
            item("Zoom Out", "-", #selector(zoomOutAction)),
            item("Actual Size", "0", #selector(actualSizeAction)),
            .separator(),
            item("Larger Text", "=", #selector(textLargerAction), modifiers: [.command, .option]),
            item("Smaller Text", "-", #selector(textSmallerAction), modifiers: [.command, .option]),
            item("Actual Text Size", "0", #selector(actualTextSizeAction), modifiers: [.command, .option]),
        ]))
        let machinesHolder = NSMenuItem()
        machinesHolder.submenu = machinesMenu
        main.addItem(machinesHolder)
        NSApp.mainMenu = main
    }

    private func rebuildMachinesMenu() {
        machinesMenu.removeAllItems()
        let topo = currentTopology
        let activeId = currentViewedNodeId ?? topo.selfNodeId
        if topo.nodes.isEmpty {
            let localItem = NSMenuItem(title: "This Mac (Local)", action: #selector(machineMenuSelected(_:)), keyEquivalent: "1")
            localItem.keyEquivalentModifierMask = [.command, .control]
            localItem.target = self
            localItem.representedObject = ""
            localItem.state = currentViewedNodeId == nil ? .on : .off
            machinesMenu.addItem(localItem)
        } else {
            for (idx, node) in topo.nodes.enumerated() {
                let key = idx < 9 ? "\(idx + 1)" : ""
                let mItem = NSMenuItem(title: node.menuTitle, action: #selector(machineMenuSelected(_:)), keyEquivalent: key)
                if !key.isEmpty { mItem.keyEquivalentModifierMask = [.command, .control] }
                mItem.target = self
                mItem.representedObject = node.isSelf ? "" : node.nodeId
                let isCurrent = (node.isSelf && currentViewedNodeId == nil) || (!node.isSelf && node.nodeId == activeId)
                mItem.state = isCurrent ? .on : .off
                mItem.image = node.statusDotImage()
                machinesMenu.addItem(mItem)
            }
        }
        machinesMenu.addItem(.separator())
        let backItem = NSMenuItem(title: "Return to This Mac", action: #selector(returnLocalAction), keyEquivalent: "0")
        backItem.keyEquivalentModifierMask = [.command, .control]
        backItem.target = self
        backItem.isEnabled = currentViewedNodeId != nil
        machinesMenu.addItem(backItem)

        let meshSettings = NSMenuItem(title: "Network & Master Settings…", action: #selector(openMeshTabAction), keyEquivalent: "")
        meshSettings.target = self
        machinesMenu.addItem(meshSettings)

        let refreshItem = NSMenuItem(title: "Refresh Machine List", action: #selector(refreshMachinesAction), keyEquivalent: "")
        refreshItem.target = self
        machinesMenu.addItem(refreshItem)
    }

    private func submenu(_ title: String, _ items: [NSMenuItem]) -> NSMenuItem {
        let menu = NSMenu(title: title)
        for item in items { menu.addItem(item) }
        let holder = NSMenuItem()
        holder.submenu = menu
        return holder
    }

    private func item(_ title: String, _ key: String, _ action: Selector, modifiers: NSEvent.ModifierFlags = [.command]) -> NSMenuItem {
        let item = NSMenuItem(title: title, action: action, keyEquivalent: key)
        item.keyEquivalentModifierMask = modifiers
        item.target = action == #selector(NSWindow.performClose(_:)) ? nil : self
        return item
    }

    @objc private func openMissionControl() { showMissionControl() }
    @objc private func quitAction() { quit() }
    @objc private func reloadAction() { windowController?.reloadPage() }
    @objc private func zoomInAction() { windowController?.zoomIn() }
    @objc private func zoomOutAction() { windowController?.zoomOut() }
    @objc private func actualSizeAction() { windowController?.actualSize() }
    @objc private func textLargerAction() { windowController?.textLarger() }
    @objc private func textSmallerAction() { windowController?.textSmaller() }
    @objc private func actualTextSizeAction() { windowController?.actualTextSize() }
    @objc private func machineMenuSelected(_ sender: NSMenuItem) {
        let raw = (sender.representedObject as? String) ?? ""
        switchMachine(nodeId: raw.isEmpty ? nil : raw)
    }
    @objc private func returnLocalAction() { switchMachine(nodeId: nil) }
    @objc private func openMeshTabAction() {
        showMissionControl()
        windowController?.openMeshSettingsTab()
    }
    @objc private func refreshMachinesAction() { windowController?.refreshMeshRole() }

    private func copy(_ text: String) {
        let pasteboard = NSPasteboard.general
        pasteboard.clearContents()
        pasteboard.setString(text, forType: .string)
        if pasteboard.string(forType: .string) != text {
            let task = Process()
            task.executableURL = URL(fileURLWithPath: "/usr/bin/pbcopy")
            let input = Pipe()
            task.standardInput = input
            try? task.run()
            try? input.fileHandleForWriting.write(contentsOf: Data(text.utf8))
            try? input.fileHandleForWriting.close()
            task.waitUntilExit()
        }
        windowController?.flashCopied(text)
    }
}

// MARK: - Headless verification (`SantaWork --self-test`), no WindowServer needed

enum SelfTest {
    static var executablePath: String? {
        let argument = CommandLine.arguments.first ?? ""
        let candidates = [argument.hasPrefix("/") ? argument : FileManager.default.currentDirectoryPath + "/" + argument, Bundle.main.executablePath ?? ""]
        return candidates.first { FileManager.default.isExecutableFile(atPath: $0) }
    }

    static func run(configPath: String?, attachPort: Int?) -> Int32 {
        var failures = 0
        func check(_ name: String, _ condition: Bool, _ detail: String = "") {
            if condition { print("PASS \(name)") } else { failures += 1; print("FAIL \(name)\(detail.isEmpty ? "" : " — " + detail)") }
        }
        func wait(_ name: String, timeout: TimeInterval, _ condition: () -> Bool) {
            ServerSupervisor.wait(until: condition, timeout: timeout)
            check(name, condition())
        }
        let files = FileManager.default
        let scratch = files.temporaryDirectory.appendingPathComponent("santawork-self-test-\(UUID().uuidString)", isDirectory: true)
        try? files.createDirectory(at: scratch, withIntermediateDirectories: true)
        let configURL = configPath.map { URL(fileURLWithPath: $0) } ?? scratch.appendingPathComponent("desktop.json")
        print("self-test: scratch \(scratch.path)")

        // Config loading, env overrides, persistence.
        let defaultsURL = scratch.appendingPathComponent("defaults.json")
        let defaults = AppConfiguration(configURL: defaultsURL, environment: [:])
        check("config-defaults", defaults.effective == DesktopConfig(repoRoot: defaults.repoRoot?.path ?? ""), "\(defaults.effective)")
        check("config-default-port-19898", DesktopConfig.defaultPort == 19898 && DesktopConfig.defaultHost == "127.0.0.1")
        check("config-home-respected", AppConfiguration.defaultConfigURL(environment: ["SANTAWORK_HOME": scratch.path]).path == scratch.appendingPathComponent("desktop.json").path)
        check("config-file-created", files.fileExists(atPath: defaultsURL.path))
        let overridden = AppConfiguration(configURL: defaultsURL, environment: ["SANTAWORK_PORT": "20481", "SANTAWORK_HOST": "0.0.0.0"])
        check("config-env-overrides", overridden.effective.port == 20481 && overridden.effective.host == "0.0.0.0")
        check("config-env-not-persisted", overridden.stored.port == DesktopConfig.defaultPort && overridden.stored.host == DesktopConfig.defaultHost)
        check("config-invalid-env-ignored", AppConfiguration(configURL: defaultsURL, environment: ["SANTAWORK_PORT": "nope"]).effective.port == DesktopConfig.defaultPort)
        let corruptURL = scratch.appendingPathComponent("corrupt.json")
        try? "{ not json".write(to: corruptURL, atomically: true, encoding: .utf8)
        check("config-corrupt-falls-back", AppConfiguration(configURL: corruptURL, environment: [:]).effective.port == DesktopConfig.defaultPort)
        check("config-corrupt-file-kept", (try? String(contentsOf: corruptURL, encoding: .utf8)) == "{ not json")
        let fromFile = AppConfiguration(configURL: configURL, environment: [:]).stored
        check("config-default-file", files.fileExists(atPath: configURL.path) && fromFile.port == DesktopConfig.defaultPort && fromFile.host == DesktopConfig.defaultHost && fromFile.autoStartServer && fromFile.remoteURL.isEmpty, "\(fromFile)")
        let roundtripURL = scratch.appendingPathComponent("roundtrip.json")
        let roundtrip = AppConfiguration(configURL: roundtripURL, environment: [:])
        var edited = roundtrip.stored
        edited.port = 20482
        edited.remoteURL = "https://santa.example"
        edited.autoStartServer = false
        do { try roundtrip.save(edited) } catch { check("config-roundtrip", false, "\(error)") }
        let reloaded = AppConfiguration(configURL: roundtripURL, environment: [:])
        check("config-roundtrip", reloaded.stored == edited, "\(reloaded.stored)")
        let json = (try? Data(contentsOf: roundtripURL)).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
        check("config-json-keys", json?["port"] as? Int == 20482 && json?["remote_url"] as? String == "https://santa.example" && json?["auto_start_server"] as? Bool == false && json?["repo_root"] is String)

        // Server + python resolution and URL generation.
        let fakeRoot = scratch.appendingPathComponent("fakeroot", isDirectory: true)
        for path in ["dashboard", ".venv/bin"] { try? files.createDirectory(at: fakeRoot.appendingPathComponent(path), withIntermediateDirectories: true) }
        files.createFile(atPath: fakeRoot.appendingPathComponent("dashboard/server.py").path, contents: nil)
        files.createFile(atPath: fakeRoot.appendingPathComponent(".venv/bin/python").path, contents: nil)
        try? files.setAttributes([.posixPermissions: 0o755], ofItemAtPath: fakeRoot.appendingPathComponent(".venv/bin/python").path)
        let fake = AppConfiguration(configURL: scratch.appendingPathComponent("fake.json"), environment: ["SANTAWORK_ROOT": fakeRoot.path])
        let fakePython = fakeRoot.appendingPathComponent(".venv/bin/python").path
        check("repo-root-env-venv-python", fake.serverCommand == [fakePython, fakeRoot.appendingPathComponent("dashboard/server.py").path], "\(String(describing: fake.serverCommand))")
        let ancestor = exeRoot()
        check("repo-root-bundle-walk", ancestor == nil || defaults.repoRoot?.path == ancestor, "\(String(describing: defaults.repoRoot))")
        check("url-status", ServerSupervisor.statusURL(port: 20481).absoluteString == "http://127.0.0.1:20481/api/status")
        check("url-dashboard", overridden.dashboardURL.absoluteString == "http://127.0.0.1:20481/")
        check("backoff", ServerSupervisor.backoff(0) == 1 && ServerSupervisor.backoff(3) == 8 && ServerSupervisor.backoff(9) == 30)
        check("enriched-path", ServerSupervisor.enrichedPath(current: "/usr/bin", home: "/Users/test").contains("/Users/test/.local/bin"))

        // Close-to-tray state machine (pure part).
        check("close-policy", ClosePolicy.action(isQuitting: false) == .hideToTray && ClosePolicy.action(isQuitting: true) == .quit)
        check("webkit-text-zoom-factor", WKWebView.instancesRespond(to: NSSelectorFromString("_setTextZoomFactor:")) && Steps.step(1.0, in: Steps.text, by: 1) == 1.1 && Steps.step(1.0, in: Steps.text, by: -1) == 0.9)

        // Mesh topology parsing & cross-machine dashboard URL routing.
        let sampleMesh: [String: Any] = [
            "node_id": "mac",
            "node_name": "Mac",
            "role": "peer",
            "master_node_id": "studio",
            "master_healthy": true,
            "master_latency_ms": 12.4,
            "nodes": [
                ["node_id": "mac", "node_name": "Mac", "role": "peer", "url": "http://100.117.59.73:19898", "is_self": true, "healthy": true],
                ["node_id": "studio", "node_name": "Mac Studio", "role": "master", "url": "http://100.123.79.42:19898", "is_self": false, "healthy": true, "latency_ms": 12.4],
            ],
        ]
        let parsedTopo = MeshTopology.parse(json: sampleMesh)
        check("mesh-topology-parse", parsedTopo.selfNodeId == "mac" && parsedTopo.nodes.count == 2 && parsedTopo.nodes[1].nodeId == "studio" && parsedTopo.nodes[1].role == .master)
        let baseDash = URL(string: "http://127.0.0.1:19898/")!
        let remoteDash = MeshTopology.dashboardURL(baseURL: baseDash, targetNodeId: "studio", currentHash: "#/swarm")
        let localDash = MeshTopology.dashboardURL(baseURL: baseDash, targetNodeId: nil, currentHash: "#/swarm")
        check("mesh-remote-url", remoteDash.absoluteString == "http://127.0.0.1:19898/mesh-node/studio/#/swarm", remoteDash.absoluteString)
        check("mesh-local-url", localDash.absoluteString == "http://127.0.0.1:19898/#/swarm", localDash.absoluteString)
        check("mesh-viewed-node-detect", MeshTopology.viewedNodeId(from: remoteDash, selfNodeId: "mac") == "studio" && MeshTopology.viewedNodeId(from: localDash, selfNodeId: "mac") == nil)

        // Regression: switching host in Full Screen (e.g. 1470pt Retina screen or 980pt minSize) with a real 512x512 AppIcon
        // must NEVER stretch the logo, crush the machine switcher, or force NSWindow wider than its frame.
        let realIconURL = URL(fileURLWithPath: FileManager.default.currentDirectoryPath).appendingPathComponent("apps/macos/Resources/AppIcon.icns")
        let testIcon = NSImage(contentsOf: realIconURL) ?? NSImage(size: NSSize(width: 512, height: 512))
        let deckWC = MainWindowController(dashboardURL: baseDash, appIcon: testIcon)
        deckWC.apply(.running)
        deckWC.window.setFrame(NSRect(x: 0, y: 0, width: 1470, height: 956), display: false)
        deckWC.injectTopologyForTesting(parsedTopo, viewedNodeId: nil)
        deckWC.window.contentView?.layoutSubtreeIfNeeded()
        if let snapDir = ProcessInfo.processInfo.environment["SANTAWORK_DECK_SNAPSHOT_DIR"] {
            let dir = URL(fileURLWithPath: snapDir, isDirectory: true)
            try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            deckWC.renderDeckSnapshot(to: dir.appendingPathComponent("deck-1470-local.png"))
        }
        deckWC.injectTopologyForTesting(parsedTopo, viewedNodeId: "studio")
        deckWC.window.contentView?.layoutSubtreeIfNeeded()
        if let snapDir = ProcessInfo.processInfo.environment["SANTAWORK_DECK_SNAPSHOT_DIR"] {
            deckWC.renderDeckSnapshot(to: URL(fileURLWithPath: snapDir).appendingPathComponent("deck-1470-remote.png"))
        }
        let w1470 = deckWC.window.frame.width
        let logoSize = deckWC.emblemImageView.frame.size
        let switcherSize = deckWC.nodeSwitcherFrameForTesting.size
        let leftMaxX = deckWC.leftClusterView.frame.maxX
        let routeMinX = deckWC.routeTrackView.frame.minX
        let routeMaxX = deckWC.routeTrackView.frame.maxX
        let rightMinX = deckWC.rightClusterView.frame.minX
        let rightMaxX = deckWC.rightClusterView.frame.maxX
        deckWC.window.setFrame(NSRect(x: 0, y: 0, width: 980, height: 620), display: false)
        deckWC.injectTopologyForTesting(parsedTopo, viewedNodeId: "studio")
        deckWC.window.contentView?.layoutSubtreeIfNeeded()
        if let snapDir = ProcessInfo.processInfo.environment["SANTAWORK_DECK_SNAPSHOT_DIR"] {
            deckWC.renderDeckSnapshot(to: URL(fileURLWithPath: snapDir).appendingPathComponent("deck-980-compact.png"))
        }
        let w980 = deckWC.window.frame.width
        let logo980 = deckWC.emblemImageView.frame.size
        let switcher980 = deckWC.nodeSwitcherFrameForTesting.size
        check(
            "command-deck-no-window-expansion",
            abs(w1470 - 1470) < 0.5 && abs(w980 - 980) < 0.5
                && abs(logoSize.width - 22) < 0.5 && abs(logoSize.height - 22) < 0.5
                && abs(logo980.width - 22) < 0.5 && switcherSize.width >= 140 && switcher980.width >= 140
                && leftMaxX <= routeMinX + 0.5 && routeMaxX <= rightMinX + 0.5 && rightMaxX <= 1470.5,
            "w1470=\(w1470) w980=\(w980) logo=\(logoSize) switcher=\(switcherSize) left=\(leftMaxX) route=\(routeMinX)..\(routeMaxX) right=\(rightMinX)..\(rightMaxX)"
        )

        // Supervisor lifecycle against an ephemeral port; this binary doubles as the mock server.
        guard let executable = executablePath, let port = Sockets.freePort() else {
            print("FAIL harness — no executable or free port")
            return 1
        }
        let logs = scratch.appendingPathComponent("logs", isDirectory: true)
        let supervisor = ServerSupervisor(command: [executable, "--mock-server", String(port)], port: port, host: "127.0.0.1", logDirectory: logs)
        var states: [ServerSupervisor.State] = []
        supervisor.onStateChange = { states.append($0) }
        supervisor.start()
        guard let firstPID = supervisor.childPID else {
            print("FAIL spawn-child — \(supervisor.state)")
            return 1
        }
        check("spawn-child", kill(firstPID, 0) == 0, "pid \(firstPID)")
        check("state-starting-first", states.first == .starting, "\(states)")
        wait("probe-ready", timeout: 10) { supervisor.state == .running }
        check("probe-healthy", ServerSupervisor.isHealthy(port: port))
        let logText = (try? String(contentsOf: logs.appendingPathComponent("desktop-server.log"), encoding: .utf8)) ?? ""
        check("log-captured", logText.contains("mock-server listening on :\(port)"), logText)

        // Close button while not quitting: hide to tray, server keeps running.
        check("close-to-tray-keeps-server", ClosePolicy.action(isQuitting: false) == .hideToTray && supervisor.state == .running && supervisor.childPID == firstPID && ServerSupervisor.isHealthy(port: port))

        // Crash while open: detected, restarted with backoff.
        kill(firstPID, SIGKILL)
        wait("crash-detected", timeout: 5) { states.contains { if case .crashed = $0 { return true }; return false } }
        wait("auto-restart", timeout: 15) { supervisor.state == .running && (supervisor.childPID ?? 0) > 0 && supervisor.childPID != firstPID }
        check("restarted-healthy", ServerSupervisor.isHealthy(port: port))

        // Quit while not running our own child must never touch somebody else's server.
        supervisor.stop()
        check("quit-stops-server", ClosePolicy.action(isQuitting: true) == .quit && supervisor.state == .idle && supervisor.childPID == nil && !ServerSupervisor.isHealthy(port: port))
        supervisor.stop()
        check("stop-idempotent", supervisor.state == .idle)

        let attached = ServerSupervisor(command: [], port: attachPort ?? 0, host: "127.0.0.1", logDirectory: logs)
        let external = attachPort ?? Sockets.freePort() ?? 0
        var externalProcess: Process?
        if attachPort == nil, external > 0 {
            externalProcess = Process()
            externalProcess?.executableURL = URL(fileURLWithPath: executable)
            externalProcess?.arguments = ["--mock-server", String(external)]
            try? externalProcess?.run()
            attached.port = external
            ServerSupervisor.wait(until: { ServerSupervisor.isHealthy(port: external) }, timeout: 10)
        }
        attached.start()
        check("attach-no-spawn", attached.state == .running && attached.childPID == nil, "\(attached.state)")
        attached.stop()
        check("attach-stop-keeps-external", ServerSupervisor.isHealthy(port: external))
        if let externalProcess {
            externalProcess.terminate()
            ServerSupervisor.wait(until: { externalProcess.isRunning != true }, timeout: 5)
        }

        let lazy = ServerSupervisor(command: [executable, "--mock-server", String(Sockets.freePort() ?? 1)], port: Sockets.freePort() ?? 1, host: "127.0.0.1", logDirectory: logs, autoStart: false)
        lazy.start()
        check("autostart-off-idle", lazy.state == .idle && lazy.childPID == nil)

        try? files.removeItem(at: scratch)
        print(failures == 0 ? "self-test: OK" : "self-test: FAILED (\(failures))")
        return failures == 0 ? 0 : 1
    }

    private static func exeRoot() -> String? {
        var url = URL(fileURLWithPath: executablePath ?? "").deletingLastPathComponent()
        while url.path != "/" {
            if FileManager.default.fileExists(atPath: url.appendingPathComponent("dashboard/server.py").path) { return url.path }
            url = url.deletingLastPathComponent()
        }
        return nil
    }
}

/// Loopback HTTP responder standing in for `dashboard/server.py` during `--self-test`.
enum MockServer {
    static func run(port: Int) -> Int32 {
        usleep(400_000)
        guard let server = Sockets.listen(port: UInt16(clamping: port), address: "127.0.0.1") else { return 2 }
        FileHandle.standardOutput.write(Data("mock-server listening on :\(port)\n".utf8))
        while true {
            let client = accept(server, nil, nil)
            guard client >= 0 else { break }
            var buffer = [UInt8](repeating: 0, count: 4096)
            _ = read(client, &buffer, buffer.count)
            let body = "{\"status\":\"ok\",\"mock\":true}"
            let response = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: \(body.utf8.count)\r\nConnection: close\r\n\r\n\(body)"
            _ = response.withCString { write(client, $0, strlen($0)) }
            close(client)
        }
        return 0
    }
}

enum Sockets {
    private static let size = socklen_t(MemoryLayout<sockaddr_in>.size)

    static func listen(port: UInt16, address: String) -> Int32? {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return nil }
        var reuse: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &reuse, socklen_t(MemoryLayout<Int32>.size))
        var host = sockaddr_in()
        host.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        host.sin_family = sa_family_t(AF_INET)
        host.sin_port = port.bigEndian
        guard inet_pton(AF_INET, address, &host.sin_addr) == 1 else {
            close(fd)
            return nil
        }
        let bound = withUnsafePointer(to: &host) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { Darwin.bind(fd, $0, size) }
        }
        guard bound == 0, Darwin.listen(fd, 16) == 0 else {
            close(fd)
            return nil
        }
        return fd
    }

    static func freePort() -> Int? {
        guard let fd = listen(port: 0, address: "127.0.0.1") else { return nil }
        defer { close(fd) }
        var host = sockaddr_in()
        var length = size
        let named = withUnsafeMutablePointer(to: &host) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { getsockname(fd, $0, &length) }
        }
        guard named == 0 else { return nil }
        return Int(UInt16(bigEndian: host.sin_port))
    }
}
