import Foundation

// Run: swiftc -o /tmp/sw-ios-test tests/EndpointAndLayoutTests.swift SantaWorkiOS/ServerEndpoint.swift SantaWorkiOS/PageZoom.swift SantaWorkiOS/TextScale.swift && /tmp/sw-ios-test
@main
enum EndpointAndLayoutTests {
    static func check(_ ok: Bool, _ msg: String, line: Int = #line) {
        if !ok { print("FAIL line \(line): \(msg)"); exit(1) }
    }

    static func main() {
        let plain = ServerEndpoint(name: "A", baseURL: "http://100.64.0.5:19898")
        let based = ServerEndpoint(name: "B", baseURL: " https://example.test/sw/ ")

        // targetURL
        check(ServerEndpoint.targetURL(endpoint: plain, viewedNodeId: nil, gatewayNodeId: "gw")?.absoluteString == "http://100.64.0.5:19898/", "own dashboard")
        check(ServerEndpoint.targetURL(endpoint: plain, viewedNodeId: "gw", gatewayNodeId: "gw")?.absoluteString == "http://100.64.0.5:19898/", "gateway node is own dashboard")
        check(ServerEndpoint.targetURL(endpoint: plain, viewedNodeId: "peer-1", gatewayNodeId: "gw", routeHash: "#/tasks")?.absoluteString == "http://100.64.0.5:19898/mesh-node/peer-1/#/tasks", "peer + hash")
        check(ServerEndpoint.targetURL(endpoint: based, viewedNodeId: "a b", gatewayNodeId: nil)?.absoluteString == "https://example.test/sw/mesh-node/a%20b/", "base path + encoding")
        check(ServerEndpoint.targetURL(endpoint: ServerEndpoint(name: "x", baseURL: "ftp://h"), viewedNodeId: nil, gatewayNodeId: nil) == nil, "rejects non-http")
        check(!ServerEndpoint.isValidAddress("not a url") && !ServerEndpoint.isValidAddress("http://h/?q=1") && ServerEndpoint.isValidAddress("https://h"), "isValidAddress")

        // viewedNodeId
        check(ServerEndpoint.viewedNodeId(from: URL(string: "http://h/mesh-node/peer-1/x")) == "peer-1", "peer id")
        check(ServerEndpoint.viewedNodeId(from: URL(string: "http://h/mesh-node/gw/"), gatewayNodeId: "gw") == nil, "gateway id is nil")
        check(ServerEndpoint.viewedNodeId(from: URL(string: "http://h/")) == nil, "root is nil")
        check(ServerEndpoint.viewedNodeId(from: nil) == nil, "nil url")

        // sameOrigin
        check(ServerEndpoint.sameOrigin(URL(string: "http://100.64.0.5:19898/mesh-node/x/"), as: plain), "same origin")
        check(ServerEndpoint.sameOrigin(URL(string: "https://EXAMPLE.test:443/other"), as: based), "default port + case")
        check(!ServerEndpoint.sameOrigin(URL(string: "http://example.test/sw/"), as: based), "scheme differs")
        check(!ServerEndpoint.sameOrigin(URL(string: "http://100.64.0.5:1/"), as: plain), "port differs")
        check(based.origin == "https://example.test" && plain.origin == "http://100.64.0.5:19898", "origin")

        // MeshNodesPayload.parse
        let json = #"{"node_id":"gw","node_name":"Gateway","role":"master","nodes":[{"node_id":"gw","node_name":"Gateway","role":"master"},{"node_id":"p1","role":"peer","healthy":true,"latency_ms":12},{"node_id":"p1"},{"node_id":""},{"node_id":"p2","healthy":false,"latency_ms":3.5}]}"#
        guard let payload = MeshNodesPayload.parse(data: Data(json.utf8)) else { return check(false, "parse") }
        check(payload.gatewayNodeId == "gw" && payload.role == "master", "gateway fields")
        check(payload.nodes.map(\.nodeId) == ["gw", "p1", "p2"], "dedupe + skip empty")
        check(payload.nodes[0].isSelf && payload.nodes[0].healthy == true && payload.nodes[0].roleBadge == "MASTER", "self node")
        check(payload.nodes[1].latencyMs == 12 && payload.nodes[1].displayName == "p1" && payload.nodes[1].menuLabel.contains("12 ms"), "int latency")
        check(payload.nodes[2].latencyMs == 3.5 && payload.nodes[2].menuLabel.contains("offline"), "offline peer")
        check(MeshNodesPayload.parse(data: Data("{}".utf8)) == nil && MeshNodesPayload.parse(data: Data("x".utf8)) == nil, "invalid payloads")

        // PageZoom
        check(PageZoom.normalized(.nan) == 1.0 && PageZoom.normalized(9) == 1.0 && PageZoom.normalized(1.12) == 1.1, "zoom normalize")
        check(PageZoom.lower(0.5) == 0.5 && PageZoom.higher(2.0) == 2.0 && PageZoom.higher(1.0) == 1.1 && PageZoom.lower(1.0) == 0.9, "zoom steps")

        // TextScale
        check(TextScale.normalized(0) == 1.0 && TextScale.normalized(1.3) == 1.25, "scale normalize")
        check(TextScale.lower(0.75) == 0.75 && TextScale.higher(2.0) == 2.0 && TextScale.higher(1.0) == 1.1, "scale steps")

        print("OK")
    }
}
