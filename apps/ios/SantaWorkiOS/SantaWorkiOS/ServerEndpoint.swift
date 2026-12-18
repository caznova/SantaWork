import Foundation

/// A user-configured SantaWork dashboard server.
struct ServerEndpoint: Identifiable, Codable, Equatable {
    var id: UUID
    var name: String
    var baseURL: String
    var accessToken: String

    static let endpointsKey = "SantaWork.endpoints"
    static let selectedKey = "SantaWork.selectedEndpointId"
    static let sessionCookieName = "santawork_session"

    /// Fixed id so the selection of the seeded server survives relaunches.
    static let local = ServerEndpoint(
        id: UUID(uuidString: "00000000-0000-0000-0000-00000000C0DE")!,
        name: "Local / Tailscale",
        baseURL: "http://127.0.0.1:19898"
    )

    init(id: UUID = UUID(), name: String, baseURL: String, accessToken: String = "") {
        self.id = id
        self.name = name
        self.baseURL = baseURL
        self.accessToken = accessToken
    }

    // ponytail: access tokens live in UserDefaults (app-sandboxed, allowed by spec); move to Keychain when tokens must survive device backups unencrypted.

    static func load() -> [ServerEndpoint] {
        let saved = UserDefaults.standard.data(forKey: endpointsKey)
            .flatMap { try? JSONDecoder().decode([ServerEndpoint].self, from: $0) } ?? []
        return saved.isEmpty ? [.local] : saved
    }

    static func save(_ endpoints: [ServerEndpoint]) {
        UserDefaults.standard.set(try? JSONEncoder().encode(endpoints), forKey: endpointsKey)
    }

    static var rememberedSelection: UUID? {
        UserDefaults.standard.string(forKey: selectedKey).flatMap(UUID.init(uuidString:))
    }

    static func rememberSelection(_ id: UUID) {
        UserDefaults.standard.set(id.uuidString, forKey: selectedKey)
    }

    /// Validated `http`/`https` components; nil when the saved address is not a usable server URL.
    var components: URLComponents? {
        guard let comps = URLComponents(string: baseURL.trimmingCharacters(in: .whitespacesAndNewlines)),
              let scheme = comps.scheme?.lowercased(), ["http", "https"].contains(scheme),
              let host = comps.host, !host.isEmpty,
              comps.query == nil, comps.fragment == nil, comps.user == nil, comps.password == nil
        else { return nil }
        return comps
    }

    static func isValidAddress(_ baseURL: String) -> Bool {
        ServerEndpoint(name: "", baseURL: baseURL).components != nil
    }

    /// `scheme://host[:port]`, the value a browser would send as `Origin`.
    var origin: String {
        guard let comps = components else { return "" }
        let scheme = comps.scheme!.lowercased()
        let port = comps.port ?? (scheme == "https" ? 443 : 80)
        let suffix = port == (scheme == "https" ? 443 : 80) ? "" : ":\(port)"
        return "\(scheme)://\(comps.host!.lowercased())\(suffix)"
    }

    /// Absolute URL for a dashboard path appended to the server's base path.
    func url(path: String) -> URL? {
        guard var comps = components else { return nil }
        comps.path = Self.joined(comps.path, path)
        return comps.url
    }

    /// Builds the URL for the server's own dashboard (`/`) or a proxied mesh peer (`/mesh-node/<id>/`),
    /// preserving scheme, host, port and base path, plus any `#/...` tab route.
    static func targetURL(endpoint: ServerEndpoint, viewedNodeId: String?, gatewayNodeId: String?, routeHash: String = "") -> URL? {
        guard var comps = endpoint.components else { return nil }
        let node = viewedNodeId?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if node.isEmpty || node == (gatewayNodeId ?? "") {
            comps.percentEncodedPath = joined(comps.percentEncodedPath, "/")
        } else {
            comps.percentEncodedPath = joined(comps.percentEncodedPath, "/mesh-node/" + (node.addingPercentEncoding(withAllowedCharacters: Self.nodeAllowed) ?? node) + "/")
        }
        let hash = routeHash.trimmingCharacters(in: .whitespacesAndNewlines)
        let clean = hash.hasPrefix("#") ? String(hash.dropFirst()) : hash
        comps.percentEncodedFragment = clean.isEmpty ? nil : clean
        return comps.url
    }

    /// Extracts the remote mesh node ID when `url.path` is `/mesh-node/<id>[/...]`,
    /// or nil when viewing the server's own machine.
    static func viewedNodeId(from url: URL?, gatewayNodeId: String? = nil) -> String? {
        let parts = (url?.path ?? "").split(separator: "/").map(String.init)
        guard parts.count >= 2, parts[0] == "mesh-node", !parts[1].isEmpty, parts[1] != (gatewayNodeId ?? "") else { return nil }
        return parts[1]
    }

    /// Same scheme, host and effective port (default ports normalized), ignoring any path.
    static func sameOrigin(_ url: URL?, as endpoint: ServerEndpoint) -> Bool {
        guard let url, let scheme = url.scheme?.lowercased(), ["http", "https"].contains(scheme),
              let host = url.host?.lowercased(), !host.isEmpty, let other = endpoint.components,
              let otherScheme = other.scheme?.lowercased(), let otherHost = other.host?.lowercased()
        else { return false }
        let port = url.port ?? (scheme == "https" ? 443 : 80)
        let otherPort = other.port ?? (otherScheme == "https" ? 443 : 80)
        return scheme == otherScheme && host == otherHost && port == otherPort
    }

    private static let nodeAllowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "._-"))

    private static func joined(_ base: String, _ suffix: String) -> String {
        base.hasSuffix("/") ? String(base.dropLast()) + suffix : base + suffix
    }
}

/// One machine discovered in the SantaWork Mesh via `/api/mesh/nodes`.
struct MeshMachine: Identifiable, Equatable {
    let nodeId: String
    let nodeName: String
    let role: String
    let isSelf: Bool
    let healthy: Bool?
    let latencyMs: Double?

    var id: String { nodeId }

    var displayName: String { nodeName.isEmpty ? nodeId : nodeName }

    var roleBadge: String {
        let lower = role.lowercased()
        if lower.contains("master") { return "MASTER" }
        if lower.contains("peer") { return "PEER" }
        return "LOCAL"
    }

    var roleSummary: String {
        let lower = role.lowercased()
        if lower.contains("master") { return "MASTER · Storage Host" }
        if lower.contains("peer") { return "PEER · Client" }
        return "LOCAL"
    }

    var menuLabel: String {
        var meta = [roleSummary]
        if !isSelf, let ms = latencyMs, healthy == true {
            meta.append("\(Int(ms.rounded())) ms")
        } else if healthy == false {
            meta.append("offline")
        }
        return "\(displayName)\(isSelf ? " (Gateway)" : "")  [\(meta.joined(separator: " · "))]"
    }
}

struct MeshNodesPayload: Equatable {
    let gatewayNodeId: String
    let gatewayNodeName: String
    let role: String
    let nodes: [MeshMachine]

    static func parse(data: Data) -> MeshNodesPayload? {
        guard let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        let gwId = ((json["node_id"] as? String) ?? "").trimmingCharacters(in: .whitespaces)
        let gwName = ((json["node_name"] as? String) ?? gwId).trimmingCharacters(in: .whitespaces)
        let role = ((json["role"] as? String) ?? "standalone").trimmingCharacters(in: .whitespaces)
        guard let rawNodes = json["nodes"] as? [[String: Any]] else { return nil }
        var machines: [MeshMachine] = []
        var seen = Set<String>()
        for entry in rawNodes {
            let nid = ((entry["node_id"] as? String) ?? "").trimmingCharacters(in: .whitespaces)
            guard !nid.isEmpty, !seen.contains(nid) else { continue }
            seen.insert(nid)
            let name = ((entry["node_name"] as? String) ?? nid).trimmingCharacters(in: .whitespaces)
            let nRole = ((entry["role"] as? String) ?? "peer").trimmingCharacters(in: .whitespaces)
            let isSelf = (entry["is_self"] as? Bool) ?? (!gwId.isEmpty && nid == gwId)
            let healthy = entry["healthy"] as? Bool
            let latency: Double?
            if let d = entry["latency_ms"] as? Double { latency = d }
            else if let i = entry["latency_ms"] as? Int { latency = Double(i) }
            else { latency = nil }
            machines.append(MeshMachine(
                nodeId: nid,
                nodeName: name,
                role: nRole,
                isSelf: isSelf,
                healthy: isSelf ? true : healthy,
                latencyMs: latency
            ))
        }
        return MeshNodesPayload(gatewayNodeId: gwId, gatewayNodeName: gwName, role: role, nodes: machines)
    }
}

/// Plain `URLSession` client for `/api/mesh/nodes` and `/api/app/auth`.
/// No custom session delegate: the server's own access token is the only credential ever offered.
final class MeshNodesClient {
    static let shared = MeshNodesClient()
    static let userAgent = "SantaWork-iOS/1.0"

    private func request(_ endpoint: ServerEndpoint, path: String) -> URLRequest? {
        guard let url = endpoint.url(path: path) else { return nil }
        var request = URLRequest(url: url)
        request.timeoutInterval = 8
        request.setValue(Self.userAgent, forHTTPHeaderField: "User-Agent")
        if !endpoint.accessToken.isEmpty {
            request.setValue("Bearer \(endpoint.accessToken)", forHTTPHeaderField: "Authorization")
        }
        return request
    }

    func fetchNodes(for endpoint: ServerEndpoint) async -> MeshNodesPayload? {
        guard let request = request(endpoint, path: "/api/mesh/nodes") else { return nil }
        guard let (data, response) = try? await URLSession.shared.data(for: request),
              (response as? HTTPURLResponse)?.statusCode == 200
        else { return nil }
        return MeshNodesPayload.parse(data: data)
    }

    enum AuthResult {
        /// The session cookie `POST /api/app/auth` sets for a valid token.
        case cookie(HTTPCookie)
        /// HTTP 401: the server rejected the saved access token.
        case rejected
        /// Could not verify (unreachable, unexpected status, no cookie); fall through to loading the page.
        case unavailable
    }

    /// Exchanges the saved access token for the dashboard session cookie, exactly like the built-in token login page.
    func authenticate(_ endpoint: ServerEndpoint) async -> AuthResult {
        guard !endpoint.accessToken.isEmpty, var request = request(endpoint, path: "/api/app/auth") else { return .unavailable }
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        // Mirrors the web view's Origin so the cookie's Secure flag matches the server's scheme.
        request.setValue(endpoint.origin, forHTTPHeaderField: "Origin")
        request.httpBody = (try? JSONSerialization.data(withJSONObject: ["token": endpoint.accessToken])) ?? Data()
        do {
            let (_, response) = try await URLSession.shared.data(for: request)
            guard let http = response as? HTTPURLResponse else { return .unavailable }
            guard http.statusCode == 200 else { return http.statusCode == 401 ? .rejected : .unavailable }
            guard let cookie = HTTPCookieStorage.shared.cookies(for: request.url!)?
                .first(where: { $0.name == ServerEndpoint.sessionCookieName }) else { return .unavailable }
            return .cookie(cookie)
        } catch {
            return .unavailable
        }
    }
}
