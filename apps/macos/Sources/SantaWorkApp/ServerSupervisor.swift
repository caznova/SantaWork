import Foundation

/// Owns the background `dashboard/server.py` child: attach-or-spawn, probe until ready, restart with backoff, stop on quit.
final class ServerSupervisor {
    enum State: Equatable {
        case idle, starting, running, stopping
        case crashed(String)
    }

    var port: Int
    var host: String
    let command: [String]
    let autoStart: Bool
    var onStateChange: ((State) -> Void)?

    private(set) var state: State = .idle {
        didSet { if oldValue != state { onStateChange?(state) } }
    }
    /// PID of the child this instance launched; nil while attached to a server somebody else started (never killed on quit).
    private(set) var childPID: Int32?
    private var process: Process?
    private var output: Pipe?
    private var generation = 0
    private var restarts = 0
    private var pendingReason: String?
    private let log: RotatingLog

    init(command: [String], port: Int, host: String, logDirectory: URL, autoStart: Bool = true) {
        self.command = command
        self.port = port
        self.host = host
        self.autoStart = autoStart
        log = RotatingLog(url: logDirectory.appendingPathComponent("desktop-server.log"))
    }

    // MARK: - Health

    static func statusURL(port: Int) -> URL { URL(string: "http://127.0.0.1:\(port)/api/status")! }

    static func isHealthy(port: Int) -> Bool {
        var request = URLRequest(url: statusURL(port: port))
        request.timeoutInterval = 1.5
        let semaphore = DispatchSemaphore(value: 0)
        var healthy = false
        URLSession.shared.dataTask(with: request) { _, response, _ in
            healthy = (response as? HTTPURLResponse)?.statusCode == 200
            semaphore.signal()
        }.resume()
        _ = semaphore.wait(timeout: .now() + 2)
        return healthy
    }

    var isHealthy: Bool { Self.isHealthy(port: port) }

    // MARK: - Lifecycle (main thread only; the self-test pumps the run loop while waiting)

    func start() {
        guard process == nil else { return }
        if isHealthy {
            state = .running
            return
        }
        guard autoStart, !command.isEmpty else { return }
        launch()
    }

    func stop() {
        generation += 1
        guard let child = process else {
            state = .idle
            return
        }
        state = .stopping
        terminate(child)
        childDidExit(child)
    }

    func restart() {
        stop()
        start()
    }

    func waitForReady(timeout: TimeInterval) -> Bool {
        Self.wait(until: { self.state == .running }, timeout: timeout)
        return state == .running
    }

    /// Runs the current run loop until `condition` holds or `timeout` passes (queued main-thread blocks keep executing).
    static func wait(until condition: () -> Bool, timeout: TimeInterval) {
        let deadline = Date().addingTimeInterval(timeout)
        let keepAlive = Timer(timeInterval: 0.05, repeats: true) { _ in }
        RunLoop.current.add(keepAlive, forMode: .default)
        while !condition(), Date() < deadline {
            RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.05))
        }
        keepAlive.invalidate()
    }

    // MARK: - Child management

    static func enrichedPath(current: String?, home: String) -> String {
        let preferred = [
            "\(home)/.local/bin",
            "\(home)/.bun/bin",
            "\(home)/.cargo/bin",
            "/opt/homebrew/bin",
            "/opt/homebrew/sbin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ]
        var seen = Set<String>()
        var parts: [String] = []
        for entry in preferred + (current ?? "").split(separator: ":").map(String.init) where !entry.isEmpty {
            if seen.insert(entry).inserted { parts.append(entry) }
        }
        return parts.joined(separator: ":")
    }

    private func launch() {
        generation += 1
        let gen = generation
        state = .starting
        let child = Process()
        child.executableURL = URL(fileURLWithPath: command[0])
        child.arguments = Array(command.dropFirst())
        var environment = ProcessInfo.processInfo.environment
        for key in ["SANTACLAUDE_ROOT", "SANTA_STUDIO_HOST", "NINEROUTER_URL", "NINEROUTER_KEY"] {
            environment.removeValue(forKey: key)
        }
        let home = environment["HOME"] ?? NSHomeDirectory()
        environment["PATH"] = Self.enrichedPath(current: environment["PATH"], home: home)
        if (environment["SANTAWORK_HOME"] ?? "").isEmpty {
            environment["SANTAWORK_HOME"] = home + "/.santawork"
        }
        environment["SANTAWORK_PORT"] = String(port)
        environment["SANTA_DASHBOARD_PORT"] = String(port)
        environment["SANTAWORK_HOST"] = host
        child.environment = environment
        let pipe = Pipe()
        child.standardOutput = pipe
        child.standardError = pipe
        child.standardInput = FileHandle.nullDevice
        log.open()
        pipe.fileHandleForReading.readabilityHandler = { [weak self] handle in self?.log.write(handle.availableData) }
        child.terminationHandler = { [weak self] exited in
            DispatchQueue.main.async { self?.childDidExit(exited) }
        }
        do {
            try child.run()
        } catch {
            pipe.fileHandleForReading.readabilityHandler = nil
            state = .crashed("could not start server: \(error.localizedDescription)")
            return
        }
        process = child
        output = pipe
        childPID = child.processIdentifier
        let launchedAt = Date()
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) { [weak self] in self?.probe(gen, launchedAt: launchedAt) }
    }

    private func probe(_ gen: Int, launchedAt: Date) {
        guard gen == generation, let child = process else { return }
        if isHealthy {
            restarts = 0
            state = .running
        } else if Date().timeIntervalSince(launchedAt) > Self.startupTimeout {
            // ponytail: 35s startup deadline; make configurable if slow checkouts need more.
            generation += 1
            pendingReason = "no answer on port \(port) within \(Int(Self.startupTimeout))s"
            terminate(child)
            childDidExit(child)
        } else if child.isRunning {
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) { [weak self] in self?.probe(gen, launchedAt: launchedAt) }
        }
    }

    private func childDidExit(_ child: Process) {
        guard process === child else { return }
        output?.fileHandleForReading.readabilityHandler = nil
        try? output?.fileHandleForReading.close()
        output = nil
        process = nil
        childPID = nil
        log.close()
        guard state != .stopping else {
            state = .idle
            return
        }
        let delay = Self.backoff(restarts)
        restarts += 1
        state = .crashed(pendingReason ?? "server exited (code \(child.terminationStatus)); restarting in \(Int(delay))s")
        pendingReason = nil
        let gen = generation
        DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
            guard let self, gen == self.generation, self.process == nil else { return }
            self.launch()
        }
    }

    /// SIGTERM -> wait -> SIGKILL.
    private func terminate(_ child: Process) {
        guard child.isRunning else { return }
        child.terminate()
        Self.wait(until: { !child.isRunning }, timeout: 5)
        guard child.isRunning else { return }
        kill(child.processIdentifier, SIGKILL)
        Self.wait(until: { !child.isRunning }, timeout: 3)
    }

    static let startupTimeout: TimeInterval = 35

    /// 1, 2, 4, ... capped at 30s; reset once the server is healthy.
    static func backoff(_ restarts: Int) -> TimeInterval { min(30, pow(2, Double(restarts))) }
}

/// Appends child output to `desktop-server.log`, rolling it to `desktop-server.log.1` past 1 MB.
private final class RotatingLog {
    let url: URL
    private let maxBytes: UInt64 = 1_048_576
    private let queue = DispatchQueue(label: "santawork.serverlog")
    private var handle: FileHandle?

    init(url: URL) {
        self.url = url
    }

    func open() {
        queue.sync {
            try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            _ = FileManager.default.createFile(atPath: url.path, contents: nil)
            rotateIfOversized()
            handle = try? FileHandle(forWritingTo: url)
            _ = try? handle?.seekToEnd()
        }
    }

    func write(_ data: Data) {
        guard !data.isEmpty else { return }
        queue.async {
            self.handle?.write(data)
            self.rotateIfOversized()
        }
    }

    func close() {
        queue.sync {
            try? self.handle?.close()
            self.handle = nil
        }
    }

    private func rotateIfOversized() {
        let size = (try? FileManager.default.attributesOfItem(atPath: url.path))?[.size] as? UInt64 ?? 0
        guard size > maxBytes else { return }
        try? handle?.close()
        let rolled = url.appendingPathExtension("1")
        try? FileManager.default.removeItem(at: rolled)
        try? FileManager.default.moveItem(at: url, to: rolled)
        _ = FileManager.default.createFile(atPath: url.path, contents: nil)
        handle = try? FileHandle(forWritingTo: url)
    }
}
