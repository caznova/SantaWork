import SwiftUI
import UIKit
import WebKit

/// Weak proxy so `WKUserContentController` never retains `DashboardWebView.Coordinator`.
private final class WeakScriptMessageHandler: NSObject, WKScriptMessageHandler {
    weak var target: WKScriptMessageHandler?
    init(_ target: WKScriptMessageHandler) { self.target = target }
    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        target?.userContentController(userContentController, didReceive: message)
    }
}

@MainActor
@Observable
final class DashboardSession {
    var endpoints: [ServerEndpoint] {
        didSet { ServerEndpoint.save(endpoints) }
    }
    var selectedEndpoint: ServerEndpoint {
        didSet { ServerEndpoint.rememberSelection(selectedEndpoint.id) }
    }
    var showServerSheet = false
    private(set) var zoom: Double {
        didSet { PageZoom.remember(zoom) }
    }

    private(set) var scale: Double {
        didSet { TextScale.remember(scale) }
    }

    func scaleDown() { scale = TextScale.lower(scale) }
    func scaleUp() { scale = TextScale.higher(scale) }
    func resetScale() { scale = 1.0 }

    func zoomOut() { zoom = PageZoom.lower(zoom) }
    func zoomIn() { zoom = PageZoom.higher(zoom) }
    func resetZoom() { zoom = 1.0 }

    var loadError: String?
    var isLoading = false
    /// Bumped to ask the web view to reload the current target URL.
    var reloadToken = 0

    /// Mesh topology discovered from the selected server (`/api/mesh/nodes`).
    var gatewayNodeId: String?
    var gatewayNodeName: String = ""
    var meshNodes: [MeshMachine] = []
    /// Non-nil when viewing another machine in the mesh through `/mesh-node/<id>/`.
    var viewedNodeId: String?
    /// Current `#/...` tab route so switching machines or servers keeps the active tab.
    var activeRouteHash: String = ""
    /// Bumped when `jumpToRoute` requests an in-page hash jump.
    var routeJumpToken = 0

    init() {
        let saved = ServerEndpoint.load()
        endpoints = saved
        selectedEndpoint = saved.first { $0.id == ServerEndpoint.rememberedSelection } ?? saved[0]
        zoom = PageZoom.remembered
        scale = TextScale.remembered
    }

    var isViewingRemoteMeshNode: Bool {
        guard let v = viewedNodeId, !v.isEmpty else { return false }
        return v != (gatewayNodeId ?? "")
    }

    var activeMachineTitle: String {
        if isViewingRemoteMeshNode, let remoteId = viewedNodeId {
            return "⇄ \(meshNodes.first(where: { $0.nodeId == remoteId })?.displayName ?? remoteId)"
        }
        if let local = meshNodes.first(where: { $0.isSelf }) {
            return local.displayName
        }
        return selectedEndpoint.name
    }

    var currentTargetURL: URL? {
        ServerEndpoint.targetURL(
            endpoint: selectedEndpoint,
            viewedNodeId: viewedNodeId,
            gatewayNodeId: gatewayNodeId,
            routeHash: activeRouteHash
        )
    }

    func select(_ endpoint: ServerEndpoint) {
        if endpoint == selectedEndpoint && !isViewingRemoteMeshNode {
            reload()
            return
        }
        selectedEndpoint = endpoint
        viewedNodeId = nil
        gatewayNodeId = nil
        gatewayNodeName = ""
        meshNodes = []
        reloadToken += 1
    }

    /// Adds or updates a saved server and makes it the active one.
    func upsert(_ endpoint: ServerEndpoint) {
        if let index = endpoints.firstIndex(where: { $0.id == endpoint.id }) {
            endpoints[index] = endpoint
        } else {
            endpoints.append(endpoint)
        }
        select(endpoint)
    }

    func deleteEndpoints(at offsets: IndexSet) {
        endpoints.remove(atOffsets: offsets)
        if endpoints.isEmpty { endpoints = [.local] }
        if !endpoints.contains(where: { $0.id == selectedEndpoint.id }) {
            select(endpoints[0])
        }
    }

    /// Next saved server after the selected one, for the offline screen.
    var alternateEndpoint: ServerEndpoint? {
        guard endpoints.count > 1 else { return nil }
        let index = endpoints.firstIndex(of: selectedEndpoint) ?? 0
        return endpoints[(index + 1) % endpoints.count]
    }

    var gatewayTitle: String {
        gatewayNodeName.isEmpty ? selectedEndpoint.name : gatewayNodeName
    }

    func selectMeshMachine(_ nodeId: String?) {
        let trimmed = nodeId?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let next: String? = (trimmed.isEmpty || trimmed == (gatewayNodeId ?? "")) ? nil : trimmed
        if next == viewedNodeId {
            reload()
            return
        }
        viewedNodeId = next
        loadError = nil
        reloadToken += 1
    }

    func jumpToRoute(_ hash: String) {
        activeRouteHash = hash.hasPrefix("#") ? hash : ("#" + hash)
        routeJumpToken += 1
    }

    func reload() {
        loadError = nil
        reloadToken += 1
    }

    func refreshMeshNodes() {
        let target = selectedEndpoint
        Task { @MainActor [weak self] in
            guard let payload = await MeshNodesClient.shared.fetchNodes(for: target) else { return }
            guard let self, self.selectedEndpoint == target else { return }
            self.gatewayNodeId = payload.gatewayNodeId
            self.gatewayNodeName = payload.gatewayNodeName
            self.meshNodes = payload.nodes
            if self.viewedNodeId == payload.gatewayNodeId {
                self.viewedNodeId = nil
            }
        }
    }

    func noteFailure(_ message: String) {
        loadError = message
        isLoading = false
    }
}

struct DashboardWebView: UIViewRepresentable {
    var session: DashboardSession
    /// Explicit value inputs so SwiftUI always calls `updateUIView` whenever server, node, zoom, scale, or tokens change.
    var endpoint: ServerEndpoint
    var viewedNodeId: String?
    var zoom: Double
    var scale: Double
    var reloadToken: Int
    var routeJumpToken: Int = 0

    func makeCoordinator() -> Coordinator {
        Coordinator(session: session)
    }

    func makeUIView(context: Context) -> WKWebView {
        let configuration = WKWebViewConfiguration()
        configuration.defaultWebpagePreferences.allowsContentJavaScript = true
        // Disable WebKit's mobile text autosizing so it does not inflate fonts under CSS zoom < 1.
        let preferences = configuration.preferences
        if preferences.responds(to: NSSelectorFromString("_setTextAutosizingEnabled:")) {
            preferences.setValue(false, forKey: "textAutosizingEnabled")
        }
        let proxy = WeakScriptMessageHandler(context.coordinator)
        for name in ["santaworkClipboard", "santaworkNode", "santaworkRoute"] {
            configuration.userContentController.add(proxy, name: name)
        }
        configuration.userContentController.addUserScript(
            WKUserScript(source: Self.routeSyncScript, injectionTime: .atDocumentEnd, forMainFrameOnly: true)
        )

        let webView = WKWebView(frame: .zero, configuration: configuration)
        webView.customUserAgent = MeshNodesClient.userAgent
        webView.navigationDelegate = context.coordinator
        webView.uiDelegate = context.coordinator
        webView.allowsBackForwardNavigationGestures = true
        webView.scrollView.bounces = true
        // SwiftUI owns safe-area layout; WebKit must not inset it a second time.
        webView.scrollView.contentInsetAdjustmentBehavior = .never
        webView.isOpaque = false
        webView.backgroundColor = V3Theme.uiCanvas
        webView.scrollView.backgroundColor = V3Theme.uiCanvas
        let refresh = UIRefreshControl()
        refresh.addTarget(
            context.coordinator,
            action: #selector(Coordinator.didPullToRefresh(_:)),
            for: .valueChanged
        )
        webView.scrollView.refreshControl = refresh
        context.coordinator.webView = webView
        context.coordinator.applySizing(to: webView, zoom: zoom, scale: scale, force: true)
        context.coordinator.load(url: session.currentTargetURL, endpoint: endpoint, viewedNode: viewedNodeId, token: reloadToken)
        return webView
    }

    func updateUIView(_ webView: WKWebView, context: Context) {
        context.coordinator.session = session
        context.coordinator.applySizing(to: webView, zoom: zoom, scale: scale)
        if context.coordinator.loadedEndpoint != endpoint
            || context.coordinator.loadedViewedNode != viewedNodeId
            || context.coordinator.appliedReloadToken != reloadToken
        {
            context.coordinator.load(url: session.currentTargetURL, endpoint: endpoint, viewedNode: viewedNodeId, token: reloadToken)
        } else if context.coordinator.appliedRouteJumpToken != routeJumpToken {
            context.coordinator.appliedRouteJumpToken = routeJumpToken
            let escaped = session.activeRouteHash.replacingOccurrences(of: "'", with: "")
            if !escaped.isEmpty {
                webView.evaluateJavaScript("window.location.hash = '\(escaped)';", completionHandler: nil)
            }
        }
    }

    /// Keeps `session.activeRouteHash` current while the dashboard router changes tabs in-page.
    static let routeSyncScript = """
    (function() {
      function notifyRoute() {
        try { window.webkit.messageHandlers.santaworkRoute.postMessage(window.location.hash || ''); } catch (e) {}
      }
      window.addEventListener('hashchange', notifyRoute);
      notifyRoute();
    })();
    """

    @MainActor
    final class Coordinator: NSObject, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler {
        var session: DashboardSession
        weak var webView: WKWebView?
        var loadedEndpoint: ServerEndpoint?
        var loadedViewedNode: String?
        var appliedReloadToken = -1
        var appliedRouteJumpToken = 0
        /// Increments per load so a slow token exchange never loads a server the user already left.
        private var loadGeneration = 0
        private var appliedScale: Double = -1
        private var appliedSizingScript: String?

        init(session: DashboardSession) {
            self.session = session
        }

        func load(url: URL?, endpoint: ServerEndpoint, viewedNode: String?, token: Int) {
            loadedEndpoint = endpoint
            loadedViewedNode = viewedNode
            appliedReloadToken = token
            loadGeneration += 1
            let generation = loadGeneration
            guard let url else {
                session.noteFailure("\(endpoint.name) needs an http:// or https:// server address. Fix it under Manage Servers.")
                return
            }
            session.isLoading = true
            session.loadError = nil
            var request = URLRequest(url: url)
            if !endpoint.accessToken.isEmpty {
                request.setValue("Bearer \(endpoint.accessToken)", forHTTPHeaderField: "Authorization")
            }
            guard !endpoint.accessToken.isEmpty else {
                webView?.load(request)
                return
            }
            Task { @MainActor [weak self] in
                guard let self else { return }
                let outcome = await MeshNodesClient.shared.authenticate(endpoint)
                guard generation == self.loadGeneration else { return }
                if case .rejected = outcome {
                    self.session.noteFailure("\(endpoint.name) rejected the access token (HTTP 401). Fix it under Manage Servers.")
                    return
                }
                if case .cookie(let cookie) = outcome, let webView = self.webView {
                    await webView.configuration.websiteDataStore.httpCookieStore.setCookie(cookie)
                    guard generation == self.loadGeneration else { return }
                }
                self.webView?.load(request)
            }
        }

        /// CSS zoom changes element sizes, not the viewport. Text zoom is independent.
        func applySizing(to webView: WKWebView, zoom: Double? = nil, scale: Double? = nil, force: Bool = false) {
            let effectiveZoom = zoom ?? session.zoom
            let effectiveScale = scale ?? session.scale
            let hasTextZoom = webView.responds(to: NSSelectorFromString("_setTextZoomFactor:"))
            if hasTextZoom && (appliedScale != effectiveScale || force) {
                // KVC resolves textZoomFactor to _setTextZoomFactor:. The underscored
                // key instead looks for set_textZoomFactor: and raises NSUnknownKeyException.
                webView.setValue(effectiveScale, forKey: "textZoomFactor")
                appliedScale = effectiveScale
            }
            var script = effectiveZoom == 1
                ? "document.documentElement.style.removeProperty('zoom');"
                : "document.documentElement.style.zoom = '\(effectiveZoom)';"
            if !hasTextZoom {
                script += effectiveScale == 1
                    ? "document.documentElement.style.removeProperty('-webkit-text-size-adjust');"
                    : "document.documentElement.style.webkitTextSizeAdjust = '\(effectiveScale * 100)%';"
            }
            let changed = appliedSizingScript != script
            guard changed || force else { return }
            appliedSizingScript = script
            webView.evaluateJavaScript(script) { _, error in
                if let error { NSLog("SantaWork sizing update failed: %@", error.localizedDescription) }
            }
        }

        @objc func didPullToRefresh(_ control: UIRefreshControl) {
            session.reload()
            control.endRefreshing()
        }

        private func syncStateFromURL(_ url: URL?) {
            guard let url, session.endpoints.contains(where: { ServerEndpoint.sameOrigin(url, as: $0) }) else { return }
            let detected = ServerEndpoint.viewedNodeId(from: url, gatewayNodeId: session.gatewayNodeId)
            if detected != session.viewedNodeId {
                session.viewedNodeId = detected
                loadedViewedNode = detected
            }
            if let fragment = url.fragment, !fragment.isEmpty {
                session.activeRouteHash = "#" + fragment
            }
        }

        func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
            session.isLoading = true
        }

        func webView(_ webView: WKWebView, didCommit navigation: WKNavigation!) {
            applySizing(to: webView, force: true)
            syncStateFromURL(webView.url)
        }

        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
            applySizing(to: webView, force: true)
            syncStateFromURL(webView.url)
            session.isLoading = false
            session.loadError = nil
            session.refreshMeshNodes()
        }

        func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
            webView.reload()
        }

        func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
            report(error)
        }

        func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
            report(error)
        }

        func webView(
            _ webView: WKWebView,
            decidePolicyFor navigationAction: WKNavigationAction,
            decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
        ) {
            decisionHandler(allows(navigationAction.request.url) ? .allow : .cancel)
        }

        func webView(
            _ webView: WKWebView,
            decidePolicyFor navigationResponse: WKNavigationResponse,
            decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
        ) {
            if navigationResponse.isForMainFrame,
               let http = navigationResponse.response as? HTTPURLResponse,
               [502, 503, 504, 521, 522, 523, 524, 530].contains(http.statusCode) {
                let path = http.url?.path ?? "/"
                // Let `/mesh-node/<id>/` render SantaWork's own dark peer-offline card;
                // intercept server-level gateway errors so the user can switch servers in one tap.
                if !path.hasPrefix("/mesh-node/") {
                    session.noteFailure("\(session.selectedEndpoint.name) returned HTTP \(http.statusCode). The server may be offline or sleeping.")
                    decisionHandler(.cancel)
                    return
                }
            }
            decisionHandler(.allow)
        }

        func webView(
            _ webView: WKWebView,
            createWebViewWith configuration: WKWebViewConfiguration,
            for navigationAction: WKNavigationAction,
            windowFeatures: WKWindowFeatures
        ) -> WKWebView? {
            // No popups: dashboard pages stay in this view, anything else goes to the system browser.
            if let url = navigationAction.request.url {
                if allows(url) {
                    webView.load(navigationAction.request)
                } else {
                    openExternally(url)
                }
            }
            return nil
        }

        /// Only saved servers (and any mesh peer they proxy) render in-app; other links leave the app.
        private func allows(_ url: URL?) -> Bool {
            guard let url, let scheme = url.scheme?.lowercased() else { return false }
            if ["about", "blob", "data"].contains(scheme) { return true }
            return session.endpoints.contains { ServerEndpoint.sameOrigin(url, as: $0) }
        }

        private func openExternally(_ url: URL) {
            guard let scheme = url.scheme?.lowercased(), ["http", "https"].contains(scheme) else { return }
            UIApplication.shared.open(url)
        }

        func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
            if message.name == "santaworkClipboard", let text = message.body as? String {
                UIPasteboard.general.string = text
                UIImpactFeedbackGenerator(style: .light).impactOccurred()
            } else if message.name == "santaworkNode", let nodeId = message.body as? String {
                let trimmed = nodeId.trimmingCharacters(in: .whitespacesAndNewlines)
                // The page navigates itself right after posting; only mirror its target so native controls agree.
                let next: String? = (trimmed.isEmpty || trimmed == (session.gatewayNodeId ?? "")) ? nil : trimmed
                session.viewedNodeId = next
                loadedViewedNode = next
            } else if message.name == "santaworkRoute", let hash = message.body as? String {
                session.activeRouteHash = hash.isEmpty ? "" : (hash.hasPrefix("#") ? hash : ("#" + hash))
            }
        }

        // MARK: - Native JavaScript Alert / Confirm / Prompt Dialogs

        private func topViewController() -> UIViewController? {
            let scenes = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }
            let keyWindow = scenes.flatMap(\.windows).first(where: \.isKeyWindow) ?? scenes.flatMap(\.windows).first
            var top = keyWindow?.rootViewController
            while let presented = top?.presentedViewController { top = presented }
            return top
        }

        func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
            guard let presenter = topViewController() else { completionHandler(); return }
            let alert = UIAlertController(title: nil, message: message, preferredStyle: .alert)
            alert.addAction(UIAlertAction(title: "OK", style: .default) { _ in completionHandler() })
            presenter.present(alert, animated: true)
        }

        func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
            guard let presenter = topViewController() else { completionHandler(false); return }
            let alert = UIAlertController(title: nil, message: message, preferredStyle: .alert)
            alert.addAction(UIAlertAction(title: "Cancel", style: .cancel) { _ in completionHandler(false) })
            alert.addAction(UIAlertAction(title: "OK", style: .default) { _ in completionHandler(true) })
            presenter.present(alert, animated: true)
        }

        func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String, defaultText: String?, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (String?) -> Void) {
            guard let presenter = topViewController() else { completionHandler(nil); return }
            let alert = UIAlertController(title: prompt, message: nil, preferredStyle: .alert)
            alert.addTextField { $0.text = defaultText }
            alert.addAction(UIAlertAction(title: "Cancel", style: .cancel) { _ in completionHandler(nil) })
            alert.addAction(UIAlertAction(title: "OK", style: .default) { _ in completionHandler(alert.textFields?.first?.text) })
            presenter.present(alert, animated: true)
        }

        private func report(_ error: Error) {
            let nsError = error as NSError
            // A cancelled load (server switch, reload) is not a failure to show.
            if nsError.domain == NSURLErrorDomain && nsError.code == NSURLErrorCancelled { return }
            session.noteFailure(error.localizedDescription)
        }
    }
}
