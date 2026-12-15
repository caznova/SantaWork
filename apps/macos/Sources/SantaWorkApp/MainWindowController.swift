import AppKit
import WebKit

/// Zoom / text-size stops shared by the control bar and the View menu.
enum Steps {
    static let zoom: [Double] = [0.5, 0.67, 0.75, 0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0]
    static let text: [Double] = [0.75, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0]

    static func normalized(_ value: Double, in levels: [Double]) -> Double {
        guard value.isFinite, let first = levels.first, let last = levels.last, (first...last).contains(value) else { return 1.0 }
        return levels.min { abs($0 - value) < abs($1 - value) }!
    }

    static func step(_ value: Double, in levels: [Double], by delta: Int) -> Double {
        let index = levels.firstIndex(of: normalized(value, in: levels)) ?? 0
        return levels[max(0, min(levels.count - 1, index + delta))]
    }
}

/// Native "starting / failed" view drawn over the web view.
final class LoadingOverlay: NSView {
    var onRetry: (() -> Void)?
    private let spinner = NSProgressIndicator()
    private let message = NSTextField(wrappingLabelWithString: "")
    private let retry = NSButton(title: "Retry", target: nil, action: nil)

    init() {
        super.init(frame: .zero)
        spinner.style = .spinning
        spinner.controlSize = .small
        spinner.isDisplayedWhenStopped = false
        message.alignment = .center
        message.textColor = .secondaryLabelColor
        message.preferredMaxLayoutWidth = 380
        retry.bezelStyle = .rounded
        retry.target = self
        retry.action = #selector(retryClicked)
        let stack = NSStackView(views: [spinner, message, retry])
        stack.orientation = .vertical
        stack.spacing = 12
        stack.translatesAutoresizingMaskIntoConstraints = false
        addSubview(stack)
        NSLayoutConstraint.activate([
            stack.centerXAnchor.constraint(equalTo: centerXAnchor),
            stack.centerYAnchor.constraint(equalTo: centerYAnchor),
        ])
    }

    required init?(coder: NSCoder) { nil }

    func show(_ text: String, spinning: Bool, retry offered: Bool) {
        message.stringValue = text
        retry.isHidden = !offered
        if spinning { spinner.startAnimation(nil) } else { spinner.stopAnimation(nil) }
        isHidden = false
    }

    func hide() {
        spinner.stopAnimation(nil)
        isHidden = true
    }

    @objc private func retryClicked() { onRetry?() }
}

final class MainWindowController: NSObject, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler {
    let window: NSWindow
    var onRetry: (() -> Void)?
    var onCopyConnect: (() -> Void)?
    private let webView: WKWebView
    private let overlay = LoadingOverlay()
    private let statusLabel = NSTextField(labelWithString: "")
    private let zoomLabel = NSTextField(labelWithString: "")
    private var dashboardURL: URL
    private var hasLoaded = false
    private var lastLoadFailed = false
    private var statusText = NSAttributedString()
    private var flashWorkItem: DispatchWorkItem?
    private var zoom: Double
    private var textScale: Double

    init(dashboardURL: URL) {
        self.dashboardURL = dashboardURL
        zoom = Steps.normalized(UserDefaults.standard.double(forKey: "santawork.pageZoom"), in: Steps.zoom)
        textScale = Steps.normalized(UserDefaults.standard.double(forKey: "santawork.textScale"), in: Steps.text)
        let configuration = WKWebViewConfiguration()
        configuration.userContentController.addUserScript(WKUserScript(source: Self.textScript(textScale), injectionTime: .atDocumentEnd, forMainFrameOnly: false))
        webView = WKWebView(frame: .zero, configuration: configuration)
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1360, height: 860), styleMask: [.titled, .closable, .resizable, .miniaturizable], backing: .buffered, defer: false)
        super.init()

        window.title = "SantaWork"
        window.minSize = NSSize(width: 900, height: 600)
        window.isReleasedWhenClosed = false
        window.appearance = NSAppearance(named: .darkAqua)
        window.backgroundColor = NSColor(srgbRed: 14 / 255, green: 14 / 255, blue: 13 / 255, alpha: 1) // Mission Control #0e0e0d
        window.center()
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.configuration.userContentController.add(self, name: "santaworkClipboard")
        webView.underPageBackgroundColor = window.backgroundColor
        webView.pageZoom = zoom
        webView.allowsBackForwardNavigationGestures = true

        let spacer = NSView()
        spacer.setContentHuggingPriority(NSLayoutConstraint.Priority(1), for: .horizontal)
        let stack = NSStackView(views: [
            statusLabel,
            spacer,
            symbolButton("arrow.clockwise", "Reload", "Reload", #selector(reloadPage)),
            symbolButton("minus.magnifyingglass", "Zoom Out", "−", #selector(zoomOut)),
            zoomLabel,
            symbolButton("plus.magnifyingglass", "Zoom In", "+", #selector(zoomIn)),
            symbolButton("textformat.size.smaller", "Smaller Text", "A−", #selector(textSmaller)),
            symbolButton("textformat.size.larger", "Larger Text", "A+", #selector(textLarger)),
            symbolButton("doc.on.doc", "Copy Mod Connect URL", "⧉", #selector(copyConnectURL)),
            symbolButton("arrow.up.forward.app", "Open in Browser", "↗", #selector(openInBrowser)),
        ])
        stack.orientation = .horizontal
        stack.spacing = 10
        stack.edgeInsets = NSEdgeInsets(top: 0, left: 16, bottom: 0, right: 16)
        statusLabel.font = NSFont.systemFont(ofSize: 12, weight: .medium)
        zoomLabel.font = NSFont.monospacedDigitSystemFont(ofSize: 11, weight: .regular)
        zoomLabel.alignment = .center
        zoomLabel.setContentCompressionResistancePriority(.required, for: .horizontal)
        for view in stack.arrangedSubviews where view !== spacer {
            view.setContentHuggingPriority(.defaultHigh, for: .horizontal)
        }
        let bar = NSVisualEffectView()
        bar.material = .headerView
        bar.state = .active
        bar.blendingMode = .behindWindow
        bar.addSubview(stack)

        let root = NSView()
        window.contentView = root
        root.addSubview(bar)
        root.addSubview(webView)
        root.addSubview(overlay)
        for view in [bar, stack, webView, overlay] as [NSView] { view.translatesAutoresizingMaskIntoConstraints = false }
        NSLayoutConstraint.activate([
            bar.topAnchor.constraint(equalTo: root.topAnchor),
            bar.leadingAnchor.constraint(equalTo: root.leadingAnchor),
            bar.trailingAnchor.constraint(equalTo: root.trailingAnchor),
            bar.heightAnchor.constraint(equalToConstant: 44),
            stack.leadingAnchor.constraint(equalTo: bar.leadingAnchor),
            stack.trailingAnchor.constraint(equalTo: bar.trailingAnchor),
            stack.centerYAnchor.constraint(equalTo: bar.centerYAnchor),
            webView.topAnchor.constraint(equalTo: bar.bottomAnchor),
            webView.leadingAnchor.constraint(equalTo: root.leadingAnchor),
            webView.trailingAnchor.constraint(equalTo: root.trailingAnchor),
            webView.bottomAnchor.constraint(equalTo: root.bottomAnchor),
            overlay.topAnchor.constraint(equalTo: webView.topAnchor),
            overlay.leadingAnchor.constraint(equalTo: webView.leadingAnchor),
            overlay.trailingAnchor.constraint(equalTo: webView.trailingAnchor),
            overlay.bottomAnchor.constraint(equalTo: webView.bottomAnchor),
        ])
        overlay.isHidden = true
        overlay.onRetry = { [weak self] in self?.onRetry?() }
        updateZoomLabels()
    }

    func showWindow() {
        window.makeKeyAndOrderFront(nil)
    }

    // MARK: - Server state

    func apply(_ state: ServerSupervisor.State) {
        statusText = NSAttributedString(
            string: "● \(Self.statusWord(state))  :\(dashboardURL.port ?? 0)",
            attributes: [.foregroundColor: Self.statusColor(state), .font: NSFont.systemFont(ofSize: 12, weight: .medium)]
        )
        statusLabel.attributedStringValue = statusText
        switch state {
        case .running:
            if !hasLoaded || lastLoadFailed {
                load()
            } else if !overlay.isHidden {
                reloadPage()
            }
        case .starting:
            overlay.show("Starting the SantaWork server on port \(dashboardURL.port ?? 0)…", spinning: true, retry: false)
        case .crashed(let reason):
            overlay.show("SantaWork server stopped: \(reason)", spinning: false, retry: true)
        case .idle, .stopping:
            overlay.show("SantaWork server is stopped.", spinning: false, retry: true)
        }
    }

    func update(url: URL) {
        dashboardURL = url
        load()
    }

    func load() {
        hasLoaded = true
        lastLoadFailed = false
        overlay.show("Loading Mission Control…", spinning: true, retry: false)
        webView.load(URLRequest(url: dashboardURL))
    }

    @objc func reloadPage() {
        if webView.url == nil { load() } else { webView.reload() }
    }

    @objc func openInBrowser() {
        NSWorkspace.shared.open(dashboardURL)
    }

    @objc func copyConnectURL() {
        onCopyConnect?()
    }

    func flashCopied(_ text: String) {
        flashWorkItem?.cancel()
        statusLabel.attributedStringValue = NSAttributedString(
            string: "● Copied \(text)",
            attributes: [.foregroundColor: NSColor.systemGreen, .font: NSFont.systemFont(ofSize: 12, weight: .medium)]
        )
        let work = DispatchWorkItem { [weak self] in
            if let self { self.statusLabel.attributedStringValue = self.statusText }
        }
        flashWorkItem = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 2, execute: work)
    }

    // MARK: - Zoom & text scale

    @objc func zoomIn() { setZoom(Steps.step(zoom, in: Steps.zoom, by: 1)) }
    @objc func zoomOut() { setZoom(Steps.step(zoom, in: Steps.zoom, by: -1)) }
    @objc func actualSize() { setZoom(1) }

    @objc func textLarger() { setTextScale(Steps.step(textScale, in: Steps.text, by: 1)) }
    @objc func textSmaller() { setTextScale(Steps.step(textScale, in: Steps.text, by: -1)) }

    private func setZoom(_ value: Double) {
        zoom = value
        UserDefaults.standard.set(value, forKey: "santawork.pageZoom")
        webView.pageZoom = value
        updateZoomLabels()
    }

    private func setTextScale(_ value: Double) {
        textScale = value
        UserDefaults.standard.set(value, forKey: "santawork.textScale")
        webView.configuration.userContentController.removeAllUserScripts()
        webView.configuration.userContentController.addUserScript(WKUserScript(source: Self.textScript(value), injectionTime: .atDocumentEnd, forMainFrameOnly: false))
        webView.evaluateJavaScript(Self.textScript(value), completionHandler: nil)
    }

    private func updateZoomLabels() {
        zoomLabel.stringValue = "\(Int((zoom * 100).rounded()))%"
        zoomLabel.toolTip = "Page zoom \(Int((textScale * 100).rounded()))% text"
    }

    /// Independent of page zoom: only changes text size, never the viewport.
    static func textScript(_ scale: Double) -> String {
        "document.documentElement.style.webkitTextSizeAdjust = '\(Int(scale * 100))%';"
    }

    // MARK: - WKNavigationDelegate

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        lastLoadFailed = false
        overlay.hide()
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { fail(error) }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) { fail(error) }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        webView.reload()
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == "santaworkClipboard", let text = message.body as? String else { return }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(text, forType: .string)
        flashCopied(String(text.prefix(60)))
    }

    private func fail(_ error: Error) {
        let error = error as NSError
        guard error.code != NSURLErrorCancelled else { return }
        lastLoadFailed = true
        overlay.show("Can't reach SantaWork at \(dashboardURL.absoluteString)\n\(error.localizedDescription)", spinning: false, retry: true)
    }

    // MARK: - WKUIDelegate: uploads, confirm/prompt/alert dialogs, popups

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = navigationAction.request.url { NSWorkspace.shared.open(url) }
        return nil
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.canChooseFiles = true
        panel.canChooseDirectories = parameters.allowsDirectories
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.beginSheetModal(for: window) { response in completionHandler(response == .OK ? panel.urls : nil) }
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        alert(message).beginSheetModal(for: window) { _ in completionHandler() }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        alert(message, cancel: true).beginSheetModal(for: window) { completionHandler($0 == .alertFirstButtonReturn) }
    }

    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String, defaultText: String?, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (String?) -> Void) {
        let input = NSTextField(string: defaultText ?? "")
        input.frame = NSRect(x: 0, y: 0, width: 260, height: 24)
        let panel = alert(prompt, cancel: true)
        panel.accessoryView = input
        panel.beginSheetModal(for: window) { response in completionHandler(response == .alertFirstButtonReturn ? input.stringValue : nil) }
    }

    private func alert(_ text: String, cancel: Bool = false) -> NSAlert {
        let alert = NSAlert()
        alert.messageText = text
        alert.alertStyle = .informational
        alert.addButton(withTitle: "OK")
        if cancel { alert.addButton(withTitle: "Cancel") }
        return alert
    }

    // MARK: - Helpers

    private func symbolButton(_ symbol: String, _ tooltip: String, _ fallback: String, _ action: Selector) -> NSButton {
        let image = NSImage(systemSymbolName: symbol, accessibilityDescription: tooltip)?.withSymbolConfiguration(.init(pointSize: 14, weight: .regular))
        let button = NSButton(image: image ?? NSImage(), target: self, action: action)
        button.isBordered = false
        button.toolTip = tooltip
        if image == nil { button.title = fallback; button.imagePosition = .noImage }
        button.sendAction(on: [.leftMouseUp])
        return button
    }

    private static func statusWord(_ state: ServerSupervisor.State) -> String {
        switch state {
        case .running: return "Running"
        case .starting: return "Starting…"
        case .stopping: return "Stopping…"
        case .crashed: return "Stopped"
        case .idle: return "Idle"
        }
    }

    private static func statusColor(_ state: ServerSupervisor.State) -> NSColor {
        switch state {
        case .running: return .systemGreen
        case .starting: return .systemOrange
        case .stopping, .idle: return .systemGray
        case .crashed: return .systemRed
        }
    }
}
