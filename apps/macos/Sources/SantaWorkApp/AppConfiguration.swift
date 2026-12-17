import Foundation

/// `~/.santawork/desktop.json`.
struct DesktopConfig: Codable, Equatable {
    static let defaultPort = 19898
    static let defaultHost = "127.0.0.1"

    var port: Int
    var host: String
    var remoteURL: String
    var autoStartServer: Bool
    var repoRoot: String

    init(port: Int = defaultPort, host: String = defaultHost, remoteURL: String = "", autoStartServer: Bool = true, repoRoot: String = "") {
        self.port = port
        self.host = host
        self.remoteURL = remoteURL
        self.autoStartServer = autoStartServer
        self.repoRoot = repoRoot
    }

    enum CodingKeys: String, CodingKey {
        case port, host
        case remoteURL = "remote_url"
        case autoStartServer = "auto_start_server"
        case repoRoot = "repo_root"
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        port = Self.validPort(try container.decodeIfPresent(Int.self, forKey: .port)) ?? Self.defaultPort
        host = try container.decodeIfPresent(String.self, forKey: .host) ?? Self.defaultHost
        remoteURL = try container.decodeIfPresent(String.self, forKey: .remoteURL) ?? ""
        autoStartServer = try container.decodeIfPresent(Bool.self, forKey: .autoStartServer) ?? true
        repoRoot = try container.decodeIfPresent(String.self, forKey: .repoRoot) ?? ""
    }

    static func validPort(_ value: Int?) -> Int? {
        (1...65535).contains(value ?? 0) ? value : nil
    }

    /// The web view always talks to loopback, even when the server binds 0.0.0.0 for LAN/Funnel.
    var dashboardURL: URL { URL(string: "http://127.0.0.1:\(port)/")! }
}

final class AppConfiguration {
    let configURL: URL
    /// Values as stored on disk; what the Configure sheet edits and `save()` writes.
    private(set) var stored: DesktopConfig
    private let environment: [String: String]
    let repoRoot: URL?
    /// `[python, dashboard/server.py]`, nil when no checkout could be located.
    let serverCommand: [String]?

    var logsDirectory: URL { configURL.deletingLastPathComponent().appendingPathComponent("logs", isDirectory: true) }
    var dashboardURL: URL { effective.dashboardURL }

    /// `stored` plus the `SANTAWORK_PORT` / `SANTA_DASHBOARD_PORT` and `SANTAWORK_HOST` env overrides; what the supervisor and web view use.
    var effective: DesktopConfig {
        var value = stored
        let rawPort = environment["SANTAWORK_PORT"] ?? environment["SANTA_DASHBOARD_PORT"]
        if let port = DesktopConfig.validPort(rawPort.flatMap { Int($0) }) { value.port = port }
        if let host = environment["SANTAWORK_HOST"], !host.isEmpty { value.host = host }
        return value
    }

    init(configURL: URL, environment: [String: String] = ProcessInfo.processInfo.environment) {
        self.configURL = configURL
        self.environment = environment
        let existing = try? Self.load(from: configURL)
        let root = Self.resolveRepoRoot(environment: environment, configured: existing?.repoRoot ?? "")
        if let existing {
            stored = existing
        } else {
            stored = DesktopConfig(repoRoot: root?.path ?? "")
            // Only a missing file is written; an unparseable one is left for the user to inspect.
            if !FileManager.default.fileExists(atPath: configURL.path) { Self.createDefaults(stored, at: configURL) }
        }
        repoRoot = root
        serverCommand = root.map { [Self.python(in: $0).path, $0.appendingPathComponent("dashboard/server.py").path] }
    }

    func save(_ new: DesktopConfig) throws {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes]
        try encoder.encode(new).write(to: configURL, options: .atomic)
        stored = new
    }

    /// Re-read desktop.json from disk; server/tunnel_manager writes to remote_url show up immediately.
    func reload() {
        if let existing = try? Self.load(from: configURL) { stored = existing }
    }

    // MARK: - Resolution

    static func defaultConfigURL(environment: [String: String] = ProcessInfo.processInfo.environment) -> URL {
        if let customHome = environment["SANTAWORK_HOME"], !customHome.isEmpty {
            return URL(fileURLWithPath: customHome, isDirectory: true).appendingPathComponent("desktop.json")
        }
        return homeDirectory(environment).appendingPathComponent(".santawork/desktop.json")
    }

    static func homeDirectory(_ environment: [String: String]) -> URL {
        if let home = environment["HOME"], !home.isEmpty { return URL(fileURLWithPath: home, isDirectory: true) }
        return FileManager.default.homeDirectoryForCurrentUser
    }

    private static func load(from url: URL) throws -> DesktopConfig {
        try JSONDecoder().decode(DesktopConfig.self, from: Data(contentsOf: url))
    }

    private static func createDefaults(_ config: DesktopConfig, at url: URL) {
        do {
            try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            let encoder = JSONEncoder()
            encoder.outputFormatting = [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes]
            try encoder.encode(config).write(to: url, options: .atomic)
        } catch {
            NSLog("SantaWork: could not write default config %@: %@", url.path, error.localizedDescription)
        }
    }

    /// First directory that contains `dashboard/server.py`: SANTAWORK_ROOT, the app bundle's ancestors, the configured repo_root, ~/projects/SantaWork.
    static func resolveRepoRoot(environment: [String: String], configured: String) -> URL? {
        var candidates: [URL] = []
        if let root = environment["SANTAWORK_ROOT"], !root.isEmpty { candidates.append(URL(fileURLWithPath: root, isDirectory: true)) }
        var ancestor = Bundle.main.bundleURL
        while ancestor.path != "/" {
            candidates.append(ancestor)
            ancestor = ancestor.deletingLastPathComponent()
        }
        if !configured.isEmpty { candidates.append(URL(fileURLWithPath: configured, isDirectory: true)) }
        candidates.append(homeDirectory(environment).appendingPathComponent("projects/SantaWork", isDirectory: true))
        return candidates.first { FileManager.default.fileExists(atPath: $0.appendingPathComponent("dashboard/server.py").path) }
    }

    private static func python(in root: URL) -> URL {
        [root.appendingPathComponent(".venv/bin/python"), URL(fileURLWithPath: "/opt/homebrew/bin/python3"), URL(fileURLWithPath: "/usr/bin/python3")]
            .first { FileManager.default.isExecutableFile(atPath: $0.path) } ?? URL(fileURLWithPath: "/usr/bin/python3")
    }
}
