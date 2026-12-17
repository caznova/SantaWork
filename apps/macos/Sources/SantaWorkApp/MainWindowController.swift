import AppKit
import WebKit

/// Zoom / text-size stops shared by the command deck and the View menu.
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

/// Custom full-bleed obsidian command deck header that allows dragging the window from empty bar regions.
/// Positions its three clusters in `layout()` so child intrinsic widths never propagate horizontal constraints to `NSWindow`.
private final class CommandDeckBar: NSView {
    var leftCluster: NSView?
    var routeTrack: NSView?
    var rightCluster: NSView?
    var statusCapsule: NSView?
    var brandLabel: NSView?
    var zoomCapsule: NSView?

    override var mouseDownCanMoveWindow: Bool { true }

    override func layout() {
        super.layout()
        guard let left = leftCluster, let route = routeTrack, let right = rightCluster else { return }
        let width = bounds.width
        let height = bounds.height
        let leftInset: CGFloat = 80
        let rightInset: CGFloat = 14
        let gap: CGFloat = 10

        // Progressive responsive disclosure for narrow windows (< ~1260pt) so buttons/logo are never crushed.
        statusCapsule?.isHidden = false
        brandLabel?.isHidden = false
        zoomCapsule?.isHidden = false

        func totalRequired() -> (NSSize, NSSize, NSSize, CGFloat) {
            left.layoutSubtreeIfNeeded()
            route.layoutSubtreeIfNeeded()
            right.layoutSubtreeIfNeeded()
            let ls = left.fittingSize
            let cs = route.fittingSize
            let rs = right.fittingSize
            return (ls, cs, rs, leftInset + ls.width + gap + cs.width + gap + rs.width + rightInset)
        }

        var (ls, cs, rs, needed) = totalRequired()
        if needed > width, let statusCapsule, !statusCapsule.isHidden {
            statusCapsule.isHidden = true
            (ls, cs, rs, needed) = totalRequired()
        }
        if needed > width, let brandLabel, !brandLabel.isHidden {
            brandLabel.isHidden = true
            (ls, cs, rs, needed) = totalRequired()
        }
        if needed > width, let zoomCapsule, !zoomCapsule.isHidden {
            zoomCapsule.isHidden = true
            (ls, cs, rs, needed) = totalRequired()
        }

        let rx = max(leftInset, round(width - rightInset - rs.width))
        right.frame = NSRect(x: rx, y: round((height - rs.height) / 2), width: ceil(rs.width), height: ceil(rs.height))

        left.frame = NSRect(x: leftInset, y: round((height - ls.height) / 2), width: ceil(ls.width), height: ceil(ls.height))

        var cx = round((width - cs.width) / 2)
        cx = min(cx, round(rx - gap - cs.width))
        cx = max(cx, round(left.frame.maxX + gap))
        route.frame = NSRect(x: cx, y: round((height - cs.height) / 2), width: ceil(cs.width), height: ceil(cs.height))
    }

    override func draw(_ dirtyRect: NSRect) {
        NSColor(srgbRed: 19 / 255, green: 18 / 255, blue: 17 / 255, alpha: 1).setFill() // #131211
        bounds.fill()

        // Warm coral-umber hairline divider along the bottom edge (#2e211a)
        NSColor(srgbRed: 46 / 255, green: 33 / 255, blue: 26 / 255, alpha: 1).setFill()
        NSRect(x: 0, y: 0, width: bounds.width, height: 1).fill()
    }
}

/// Rounded capsule container used for telemetry status, mesh role, route switcher, and utility controls.
private final class CapsuleContainer: NSView {
    var fillColor: NSColor
    var borderColor: NSColor
    var cornerRadius: CGFloat

    init(fill: NSColor, border: NSColor, radius: CGFloat = 8) {
        self.fillColor = fill
        self.borderColor = border
        self.cornerRadius = radius
        super.init(frame: .zero)
        wantsLayer = true
    }

    required init?(coder: NSCoder) { nil }

    override func draw(_ dirtyRect: NSRect) {
        let inset = bounds.insetBy(dx: 0.5, dy: 0.5)
        let path = NSBezierPath(roundedRect: inset, xRadius: cornerRadius, yRadius: cornerRadius)
        fillColor.setFill()
        path.fill()
        borderColor.setStroke()
        path.lineWidth = 1.0
        path.stroke()
    }
}

/// Interactive pill button for the Center Quick-Jump Route Deck and Right Action Cluster.
private final class DeckPillButton: NSButton {
    var isActiveRoute = false { didSet { needsDisplay = true } }
    var isHovered = false { didSet { needsDisplay = true } }
    var outlined = false { didSet { needsDisplay = true } }
    private var tracking: NSTrackingArea?
    private let horizontalPadding: CGFloat
    private let symbolName: String?

    override var mouseDownCanMoveWindow: Bool { false }

    override var title: String {
        didSet {
            invalidateIntrinsicContentSize()
            needsDisplay = true
        }
    }

    init(title: String, symbol: String? = nil, compact: Bool = false, outlined: Bool = false, tooltip: String, target: AnyObject?, action: Selector) {
        self.horizontalPadding = compact ? 6.5 : (title.isEmpty ? 7.5 : 9.0)
        self.symbolName = symbol
        self.outlined = outlined
        super.init(frame: .zero)
        self.title = title
        self.toolTip = tooltip
        self.target = target
        self.action = action
        self.isBordered = false
        self.font = NSFont.systemFont(ofSize: 11.5, weight: .medium)
        if let symbol, let img = NSImage(systemSymbolName: symbol, accessibilityDescription: tooltip)?
            .withSymbolConfiguration(.init(pointSize: 11.5, weight: .medium)) {
            self.image = img
            self.imagePosition = title.isEmpty ? .imageOnly : .imageLeading
        } else {
            self.imagePosition = .noImage
        }
        self.sendAction(on: [.leftMouseUp])
        self.setContentHuggingPriority(.required, for: .horizontal)
        self.setContentCompressionResistancePriority(.required, for: .horizontal)
    }

    required init?(coder: NSCoder) { nil }

    override var intrinsicContentSize: NSSize {
        let measureFont = NSFont.systemFont(ofSize: 11.5, weight: .semibold)
        let textW = title.isEmpty ? 0 : ceil((title as NSString).size(withAttributes: [.font: measureFont]).width)
        let iconW: CGFloat = (image != nil && imagePosition != .noImage) ? (title.isEmpty ? 13 : 18) : 0
        return NSSize(width: iconW + textW + horizontalPadding * 2, height: 24)
    }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let tracking { removeTrackingArea(tracking) }
        let area = NSTrackingArea(rect: bounds, options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect], owner: self, userInfo: nil)
        addTrackingArea(area)
        tracking = area
    }

    override func mouseEntered(with event: NSEvent) { isHovered = true }
    override func mouseExited(with event: NSEvent) { isHovered = false }

    override func draw(_ dirtyRect: NSRect) {
        let rect = bounds.insetBy(dx: 0.5, dy: 0.5)
        let path = NSBezierPath(roundedRect: rect, xRadius: 6.5, yRadius: 6.5)
        if isActiveRoute {
            NSColor(srgbRed: 46 / 255, green: 27 / 255, blue: 21 / 255, alpha: 1).setFill() // coral-umber active fill
            path.fill()
            NSColor(srgbRed: 140 / 255, green: 73 / 255, blue: 52 / 255, alpha: 0.85).setStroke()
            path.lineWidth = 1
            path.stroke()
        } else if isHovered {
            NSColor(srgbRed: 36 / 255, green: 34 / 255, blue: 31 / 255, alpha: 1).setFill()
            path.fill()
            if outlined {
                NSColor(srgbRed: 72 / 255, green: 66 / 255, blue: 60 / 255, alpha: 1).setStroke()
                path.lineWidth = 1
                path.stroke()
            }
        } else if outlined {
            NSColor(srgbRed: 26 / 255, green: 25 / 255, blue: 23 / 255, alpha: 1).setFill()
            path.fill()
            NSColor(srgbRed: 52 / 255, green: 48 / 255, blue: 44 / 255, alpha: 1).setStroke()
            path.lineWidth = 1
            path.stroke()
        }

        let fg: NSColor
        if isActiveRoute {
            fg = NSColor(srgbRed: 245 / 255, green: 163 / 255, blue: 135 / 255, alpha: 1) // #f5a387 coral highlight
        } else if isHovered {
            fg = NSColor(srgbRed: 240 / 255, green: 237 / 255, blue: 231 / 255, alpha: 1)
        } else {
            fg = NSColor(srgbRed: 182 / 255, green: 177 / 255, blue: 170 / 255, alpha: 1)
        }

        let font = NSFont.systemFont(ofSize: 11.5, weight: isActiveRoute ? .semibold : .medium)
        var xOffset: CGFloat = 0
        if image != nil, imagePosition != .noImage {
            let imgSize = NSSize(width: 13, height: 13)
            let totalWidth = title.isEmpty ? imgSize.width : (imgSize.width + 5 + (title as NSString).size(withAttributes: [.font: font]).width)
            let startX = round((bounds.width - totalWidth) / 2)
            let imgRect = NSRect(x: startX, y: round((bounds.height - imgSize.height) / 2), width: imgSize.width, height: imgSize.height)
            if let symbolName,
               let baseSym = NSImage(systemSymbolName: symbolName, accessibilityDescription: nil)?
                .withSymbolConfiguration(NSImage.SymbolConfiguration(pointSize: 11, weight: .medium).applying(.init(paletteColors: [fg]))) {
                baseSym.draw(in: imgRect, from: .zero, operation: .sourceOver, fraction: 1.0, respectFlipped: true, hints: nil)
            } else if let img = image {
                let offscreen = NSImage(size: imgSize, flipped: false) { localRect in
                    img.draw(in: localRect, from: .zero, operation: .sourceOver, fraction: 1.0)
                    fg.set()
                    localRect.fill(using: .sourceAtop)
                    return true
                }
                offscreen.draw(in: imgRect)
            }
            xOffset = startX + imgSize.width + 5
        }

        if !title.isEmpty {
            let attrs: [NSAttributedString.Key: Any] = [.font: font, .foregroundColor: fg]
            let size = (title as NSString).size(withAttributes: attrs)
            let tx = xOffset > 0 ? round(xOffset) : round((bounds.width - size.width) / 2)
            let ty = round((bounds.height - size.height) / 2)
            (title as NSString).draw(at: NSPoint(x: tx, y: ty), withAttributes: attrs)
        }
    }
}

/// Interactive capsule button in the Command Deck that displays the active machine & mesh role and opens the Mesh Machine Switcher menu.
private final class NodeSwitcherButton: NSButton {
    var fillColor = NSColor(srgbRed: 28 / 255, green: 27 / 255, blue: 25 / 255, alpha: 1) { didSet { needsDisplay = true } }
    var borderColor = NSColor(srgbRed: 52 / 255, green: 48 / 255, blue: 44 / 255, alpha: 1) { didSet { needsDisplay = true } }
    var textColor = NSColor(srgbRed: 165 / 255, green: 161 / 255, blue: 154 / 255, alpha: 1) { didSet { needsDisplay = true } }
    var badgeText = "LOCAL ▾" {
        didSet {
            invalidateIntrinsicContentSize()
            needsDisplay = true
        }
    }
    private var isHovered = false { didSet { needsDisplay = true } }
    private var tracking: NSTrackingArea?

    override var mouseDownCanMoveWindow: Bool { false }

    override var title: String {
        didSet {
            invalidateIntrinsicContentSize()
            needsDisplay = true
        }
    }

    init(target: AnyObject?, action: Selector) {
        super.init(frame: .zero)
        self.title = ""
        self.isBordered = false
        self.target = target
        self.action = action
        self.toolTip = "Switch dashboard view between machines in your SantaWork mesh network"
        self.sendAction(on: [.leftMouseDown])
        self.setContentHuggingPriority(.required, for: .horizontal)
        self.setContentCompressionResistancePriority(.required, for: .horizontal)
    }

    required init?(coder: NSCoder) { nil }

    private var badgeFont: NSFont {
        NSFont.monospacedSystemFont(ofSize: 10.5, weight: .semibold)
    }

    override var intrinsicContentSize: NSSize {
        let size = (badgeText as NSString).size(withAttributes: [.font: badgeFont])
        return NSSize(width: ceil(size.width) + 18, height: 24)
    }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let tracking { removeTrackingArea(tracking) }
        let area = NSTrackingArea(rect: bounds, options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect], owner: self, userInfo: nil)
        addTrackingArea(area)
        tracking = area
    }

    override func mouseEntered(with event: NSEvent) { isHovered = true }
    override func mouseExited(with event: NSEvent) { isHovered = false }

    override func draw(_ dirtyRect: NSRect) {
        let inset = bounds.insetBy(dx: 0.5, dy: 0.5)
        let path = NSBezierPath(roundedRect: inset, xRadius: 6.5, yRadius: 6.5)
        let fill = isHovered ? (fillColor.blended(withFraction: 0.14, of: .white) ?? fillColor) : fillColor
        fill.setFill()
        path.fill()
        borderColor.setStroke()
        path.lineWidth = 1.0
        path.stroke()

        let attrs: [NSAttributedString.Key: Any] = [.font: badgeFont, .foregroundColor: textColor]
        let size = (badgeText as NSString).size(withAttributes: attrs)
        let pt = NSPoint(x: round((bounds.width - size.width) / 2), y: round((bounds.height - size.height) / 2))
        (badgeText as NSString).draw(at: pt, withAttributes: attrs)
    }
}

/// Native "starting / failed" view drawn over the web view in matching obsidian-coral styling.
final class LoadingOverlay: NSView {
    var onRetry: (() -> Void)?
    private let spinner = NSProgressIndicator()
    private let titleLabel = NSTextField(labelWithString: "SantaWork Mission Control")
    private let message = NSTextField(wrappingLabelWithString: "")
    private let retry = NSButton(title: "Retry Connection", target: nil, action: nil)

    init() {
        super.init(frame: .zero)
        wantsLayer = true
        layer?.backgroundColor = NSColor(srgbRed: 14 / 255, green: 14 / 255, blue: 13 / 255, alpha: 1).cgColor
        spinner.style = .spinning
        spinner.controlSize = .regular
        spinner.isDisplayedWhenStopped = false
        titleLabel.font = NSFont.systemFont(ofSize: 15, weight: .semibold)
        titleLabel.textColor = NSColor(srgbRed: 240 / 255, green: 237 / 255, blue: 231 / 255, alpha: 1)
        titleLabel.alignment = .center
        message.alignment = .center
        message.textColor = .secondaryLabelColor
        message.preferredMaxLayoutWidth = 420
        retry.bezelStyle = .rounded
        retry.target = self
        retry.action = #selector(retryClicked)
        let stack = NSStackView(views: [spinner, titleLabel, message, retry])
        stack.orientation = .vertical
        stack.alignment = .centerX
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
    var onTopologyChanged: ((MeshTopology, String?) -> Void)?
    private let webView: WKWebView
    private let overlay = LoadingOverlay()
    private let statusLabel = NSTextField(labelWithString: "")
    private var deckBar: CommandDeckBar!
    private(set) var leftClusterView: NSView!
    private(set) var routeTrackView: NSView!
    private(set) var rightClusterView: NSView!
    private(set) var emblemImageView: NSImageView!
    private var nodeSwitcherButton: NodeSwitcherButton!
    private var localReturnButton: DeckPillButton!
    private var zoomResetButton: DeckPillButton!
    private var textResetButton: DeckPillButton!
    private var routeButtons: [(hash: String, button: DeckPillButton)] = []
    private var dashboardURL: URL
    private(set) var currentTopology: MeshTopology = .empty
    private(set) var viewedNodeId: String?
    private var activeRouteHash = "#/overview"
    private var hasLoaded = false
    private var lastLoadFailed = false
    private var statusText = NSAttributedString()
    private var flashWorkItem: DispatchWorkItem?
    private var meshTimer: Timer?
    private var currentState: ServerSupervisor.State = .idle
    private var zoom: Double
    private var textScale: Double

    var activeDashboardURL: URL {
        MeshTopology.dashboardURL(baseURL: dashboardURL, targetNodeId: viewedNodeId, currentHash: activeRouteHash)
    }

    private static let deckRoutes: [(title: String, hash: String)] = [
        ("Overview", "#/overview"),
        ("Swarm", "#/swarm"),
        ("Chat", "#/chat"),
        ("Agents", "#/agents"),
        ("Pools", "#/pool"),
        ("Settings", "#/settings"),
    ]

    init(dashboardURL: URL, appIcon: NSImage? = nil) {
        self.dashboardURL = dashboardURL
        zoom = Steps.normalized(UserDefaults.standard.double(forKey: "santawork.pageZoom"), in: Steps.zoom)
        textScale = Steps.normalized(UserDefaults.standard.double(forKey: "santawork.textScale"), in: Steps.text)

        let configuration = WKWebViewConfiguration()
        let preferences = configuration.preferences
        if preferences.responds(to: NSSelectorFromString("_setTextAutosizingEnabled:")) {
            preferences.setValue(false, forKey: "textAutosizingEnabled")
        }
        configuration.userContentController.addUserScript(WKUserScript(source: Self.routeSyncScript, injectionTime: .atDocumentEnd, forMainFrameOnly: true))
        webView = WKWebView(frame: .zero, configuration: configuration)
        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1400, height: 880),
            styleMask: [.titled, .closable, .resizable, .miniaturizable, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        super.init()

        window.title = "SantaWork"
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        window.minSize = NSSize(width: 980, height: 620)
        window.isReleasedWhenClosed = false
        window.appearance = NSAppearance(named: .darkAqua)
        window.backgroundColor = NSColor(srgbRed: 14 / 255, green: 14 / 255, blue: 13 / 255, alpha: 1) // #0e0e0d
        window.center()

        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.configuration.userContentController.add(self, name: "santaworkClipboard")
        webView.configuration.userContentController.add(self, name: "santaworkRoute")
        webView.configuration.userContentController.add(self, name: "santaworkNode")
        webView.underPageBackgroundColor = window.backgroundColor
        webView.pageZoom = zoom
        webView.allowsBackForwardNavigationGestures = true
        applyTextScale()

        let bar = CommandDeckBar()
        bar.wantsLayer = true
        bar.layer?.masksToBounds = true
        deckBar = bar

        // --- Left Cluster: App Emblem + Brand Title + Interactive Machine Switcher Pill + Local Return + Server Telemetry Pill ---
        let emblemView = NSImageView()
        if let rawIcon = (appIcon ?? NSApp.applicationIconImage)?.copy() as? NSImage {
            rawIcon.size = NSSize(width: 22, height: 22)
            emblemView.image = rawIcon
        }
        emblemView.imageScaling = .scaleProportionallyUpOrDown
        emblemView.wantsLayer = true
        emblemView.layer?.cornerRadius = 5.5
        emblemView.layer?.masksToBounds = true
        emblemView.setContentHuggingPriority(.required, for: .horizontal)
        emblemView.setContentCompressionResistancePriority(.required, for: .horizontal)
        emblemView.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            emblemView.widthAnchor.constraint(equalToConstant: 22),
            emblemView.heightAnchor.constraint(equalToConstant: 22),
        ])
        emblemImageView = emblemView

        let brandLabel = NSTextField(labelWithString: "SantaWork")
        brandLabel.font = NSFont.systemFont(ofSize: 13, weight: .semibold)
        brandLabel.textColor = NSColor(srgbRed: 242 / 255, green: 239 / 255, blue: 233 / 255, alpha: 1)
        brandLabel.setContentHuggingPriority(.required, for: .horizontal)
        brandLabel.setContentCompressionResistancePriority(.required, for: .horizontal)

        nodeSwitcherButton = NodeSwitcherButton(target: self, action: #selector(showNodeSwitcherMenu(_:)))
        localReturnButton = DeckPillButton(
            title: "Local",
            symbol: "arrow.uturn.backward",
            compact: true,
            outlined: true,
            tooltip: "Return to This Mac's Dashboard (⌃⌘0)",
            target: self,
            action: #selector(returnToLocalNode)
        )
        localReturnButton.isHidden = true

        let statusCapsule = CapsuleContainer(
            fill: NSColor(srgbRed: 26 / 255, green: 25 / 255, blue: 23 / 255, alpha: 1),
            border: NSColor(srgbRed: 44 / 255, green: 41 / 255, blue: 38 / 255, alpha: 1),
            radius: 6.5
        )
        statusLabel.font = NSFont.monospacedDigitSystemFont(ofSize: 11.5, weight: .medium)
        statusLabel.lineBreakMode = .byTruncatingTail
        statusLabel.maximumNumberOfLines = 1
        statusLabel.setContentHuggingPriority(.required, for: .horizontal)
        statusLabel.setContentCompressionResistancePriority(.required, for: .horizontal)
        statusLabel.translatesAutoresizingMaskIntoConstraints = false
        statusCapsule.addSubview(statusLabel)
        NSLayoutConstraint.activate([
            statusLabel.leadingAnchor.constraint(equalTo: statusCapsule.leadingAnchor, constant: 9),
            statusLabel.trailingAnchor.constraint(equalTo: statusCapsule.trailingAnchor, constant: -9),
            statusLabel.centerYAnchor.constraint(equalTo: statusCapsule.centerYAnchor),
            statusCapsule.heightAnchor.constraint(equalToConstant: 24),
        ])

        let leftCluster = NSStackView(views: [emblemView, brandLabel, nodeSwitcherButton, localReturnButton, statusCapsule])
        leftCluster.orientation = .horizontal
        leftCluster.alignment = .centerY
        leftCluster.spacing = 8
        leftClusterView = leftCluster

        // --- Center Cluster: Quick-Jump Segmented Route Deck ---
        let routeTrack = CapsuleContainer(
            fill: NSColor(srgbRed: 11 / 255, green: 11 / 255, blue: 10 / 255, alpha: 1),
            border: NSColor(srgbRed: 39 / 255, green: 36 / 255, blue: 33 / 255, alpha: 1),
            radius: 9
        )
        var routeViews: [NSView] = []
        for (idx, item) in Self.deckRoutes.enumerated() {
            let btn = DeckPillButton(title: item.title, tooltip: "Jump to \(item.title) (\(item.hash))", target: self, action: #selector(routeButtonClicked(_:)))
            btn.tag = idx
            if idx == 0 { btn.isActiveRoute = true }
            routeButtons.append((hash: item.hash, button: btn))
            routeViews.append(btn)
        }
        let routeStack = NSStackView(views: routeViews)
        routeStack.orientation = .horizontal
        routeStack.spacing = 2
        routeStack.translatesAutoresizingMaskIntoConstraints = false
        routeTrack.addSubview(routeStack)
        NSLayoutConstraint.activate([
            routeStack.leadingAnchor.constraint(equalTo: routeTrack.leadingAnchor, constant: 3),
            routeStack.trailingAnchor.constraint(equalTo: routeTrack.trailingAnchor, constant: -3),
            routeStack.topAnchor.constraint(equalTo: routeTrack.topAnchor, constant: 3),
            routeStack.bottomAnchor.constraint(equalTo: routeTrack.bottomAnchor, constant: -3),
        ])
        routeTrackView = routeTrack

        // --- Right Cluster: Zoom/Typography Pill + Utility Capsule Actions ---
        let zoomCapsule = CapsuleContainer(
            fill: NSColor(srgbRed: 24 / 255, green: 23 / 255, blue: 21 / 255, alpha: 1),
            border: NSColor(srgbRed: 43 / 255, green: 40 / 255, blue: 36 / 255, alpha: 1),
            radius: 8
        )
        zoomResetButton = DeckPillButton(title: "100%", compact: true, tooltip: "Reset Page Zoom to 100% (⌘0)", target: self, action: #selector(actualSize))
        textResetButton = DeckPillButton(title: "100%", compact: true, tooltip: "Reset Text Size to 100% (⌥⌘0)", target: self, action: #selector(actualTextSize))

        let divider = NSView()
        divider.wantsLayer = true
        divider.layer?.backgroundColor = NSColor(srgbRed: 55 / 255, green: 51 / 255, blue: 46 / 255, alpha: 1).cgColor
        divider.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            divider.widthAnchor.constraint(equalToConstant: 1),
            divider.heightAnchor.constraint(equalToConstant: 14),
        ])

        let zoomStack = NSStackView(views: [
            DeckPillButton(title: "", symbol: "minus.magnifyingglass", compact: true, tooltip: "Zoom Out (⌘−)", target: self, action: #selector(zoomOut)),
            zoomResetButton,
            DeckPillButton(title: "", symbol: "plus.magnifyingglass", compact: true, tooltip: "Zoom In (⌘=)", target: self, action: #selector(zoomIn)),
            divider,
            DeckPillButton(title: "A−", compact: true, tooltip: "Smaller Text (⌥⌘−)", target: self, action: #selector(textSmaller)),
            textResetButton,
            DeckPillButton(title: "A+", compact: true, tooltip: "Larger Text (⌥⌘=)", target: self, action: #selector(textLarger)),
        ])
        zoomStack.orientation = .horizontal
        zoomStack.alignment = .centerY
        zoomStack.spacing = 1
        zoomStack.translatesAutoresizingMaskIntoConstraints = false
        zoomCapsule.addSubview(zoomStack)
        NSLayoutConstraint.activate([
            zoomStack.leadingAnchor.constraint(equalTo: zoomCapsule.leadingAnchor, constant: 3),
            zoomStack.trailingAnchor.constraint(equalTo: zoomCapsule.trailingAnchor, constant: -3),
            zoomStack.topAnchor.constraint(equalTo: zoomCapsule.topAnchor, constant: 2),
            zoomStack.bottomAnchor.constraint(equalTo: zoomCapsule.bottomAnchor, constant: -2),
        ])

        let actionCapsule = CapsuleContainer(
            fill: NSColor(srgbRed: 24 / 255, green: 23 / 255, blue: 21 / 255, alpha: 1),
            border: NSColor(srgbRed: 43 / 255, green: 40 / 255, blue: 36 / 255, alpha: 1),
            radius: 8
        )
        let actionStack = NSStackView(views: [
            DeckPillButton(title: "URL", symbol: "doc.on.doc", compact: true, tooltip: "Copy Mod Connect URL", target: self, action: #selector(copyConnectURL)),
            DeckPillButton(title: "", symbol: "arrow.up.forward.app", compact: true, tooltip: "Open in Default Browser", target: self, action: #selector(openInBrowser)),
            DeckPillButton(title: "", symbol: "arrow.clockwise", compact: true, tooltip: "Reload Mission Control (⌘R)", target: self, action: #selector(reloadPage)),
        ])
        actionStack.orientation = .horizontal
        actionStack.alignment = .centerY
        actionStack.spacing = 2
        actionStack.translatesAutoresizingMaskIntoConstraints = false
        actionCapsule.addSubview(actionStack)
        NSLayoutConstraint.activate([
            actionStack.leadingAnchor.constraint(equalTo: actionCapsule.leadingAnchor, constant: 3),
            actionStack.trailingAnchor.constraint(equalTo: actionCapsule.trailingAnchor, constant: -3),
            actionStack.topAnchor.constraint(equalTo: actionCapsule.topAnchor, constant: 2),
            actionStack.bottomAnchor.constraint(equalTo: actionCapsule.bottomAnchor, constant: -2),
        ])

        let rightCluster = NSStackView(views: [zoomCapsule, actionCapsule])
        rightCluster.orientation = .horizontal
        rightCluster.alignment = .centerY
        rightCluster.spacing = 8
        rightClusterView = rightCluster

        bar.leftCluster = leftCluster
        bar.routeTrack = routeTrack
        bar.rightCluster = rightCluster
        bar.statusCapsule = statusCapsule
        bar.brandLabel = brandLabel
        bar.zoomCapsule = zoomCapsule
        for v in [leftCluster, routeTrack, rightCluster] as [NSView] {
            bar.addSubview(v)
        }

        let root = NSView()
        window.contentView = root
        root.addSubview(bar)
        root.addSubview(webView)
        root.addSubview(overlay)
        for view in [bar, webView, overlay] as [NSView] { view.translatesAutoresizingMaskIntoConstraints = false }

        NSLayoutConstraint.activate([
            bar.topAnchor.constraint(equalTo: root.topAnchor),
            bar.leadingAnchor.constraint(equalTo: root.leadingAnchor),
            bar.trailingAnchor.constraint(equalTo: root.trailingAnchor),
            bar.heightAnchor.constraint(equalToConstant: 50),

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
        startMeshPolling()
    }

    deinit {
        meshTimer?.invalidate()
    }

    func showWindow() {
        window.makeKeyAndOrderFront(nil)
    }

    // MARK: - Mesh Topology & Machine Switcher

    private func startMeshPolling() {
        meshTimer = Timer.scheduledTimer(withTimeInterval: 10.0, repeats: true) { [weak self] _ in
            self?.refreshMeshRole()
        }
    }

    func refreshMeshRole() {
        guard currentState == .running, let port = dashboardURL.port else { return }
        MeshRole.fetchTopology(port: port) { [weak self] topo in
            guard let self else { return }
            self.currentTopology = topo
            self.syncViewedNodeFromWebView()
            self.applyMeshBadge()
            self.onTopologyChanged?(topo, self.viewedNodeId)
        }
    }

    private func syncViewedNodeFromWebView() {
        guard let url = webView.url else { return }
        let detected = MeshTopology.viewedNodeId(from: url, selfNodeId: currentTopology.selfNodeId)
        if detected != viewedNodeId {
            viewedNodeId = detected
        }
    }

    func injectTopologyForTesting(_ topology: MeshTopology, viewedNodeId: String?) {
        currentTopology = topology
        self.viewedNodeId = viewedNodeId
        applyMeshBadge()
    }

    var nodeSwitcherFrameForTesting: NSRect { nodeSwitcherButton.frame }

    func renderDeckSnapshot(to url: URL) {
        guard let bar = deckBar else { return }
        bar.needsLayout = true
        bar.layoutSubtreeIfNeeded()
        guard let rep = bar.bitmapImageRepForCachingDisplay(in: bar.bounds) else { return }
        bar.cacheDisplay(in: bar.bounds, to: rep)
        if let png = rep.representation(using: .png, properties: [:]) {
            try? png.write(to: url)
        }
    }

    func clampFullScreenFrameIfNeeded() {
        guard window.styleMask.contains(.fullScreen), let screenFrame = window.screen?.frame else { return }
        if window.frame.width > screenFrame.width + 0.5 || window.frame.maxX > screenFrame.maxX + 0.5 || window.frame.minX < screenFrame.minX - 0.5 {
            window.setFrame(screenFrame, display: true)
        }
    }

    private func relayoutDeckBar() {
        deckBar?.needsLayout = true
        deckBar?.layoutSubtreeIfNeeded()
        clampFullScreenFrameIfNeeded()
    }

    private func applyMeshBadge() {
        defer { relayoutDeckBar() }
        if let remoteId = viewedNodeId {
            let remoteNode = currentTopology.nodes.first { $0.nodeId == remoteId }
            let rawName = (remoteNode?.displayName ?? remoteId).uppercased()
            let name = rawName.count > 18 ? String(rawName.prefix(17)) + "…" : rawName
            let role = remoteNode?.roleBadge ?? "REMOTE"
            nodeSwitcherButton.badgeText = "⇄ \(name) · \(role) ▾"
            nodeSwitcherButton.fillColor = NSColor(srgbRed: 52 / 255, green: 36 / 255, blue: 14 / 255, alpha: 1)
            nodeSwitcherButton.borderColor = NSColor(srgbRed: 245 / 255, green: 158 / 255, blue: 11 / 255, alpha: 0.78)
            nodeSwitcherButton.textColor = NSColor(srgbRed: 253 / 255, green: 213 / 255, blue: 118 / 255, alpha: 1)
            localReturnButton.isHidden = false
            window.title = "SantaWork — Viewing \(remoteNode?.displayName ?? remoteId)"
            return
        }

        localReturnButton.isHidden = true
        window.title = "SantaWork"
        let info = currentTopology.roleInfo
        let hasPeers = currentTopology.nodes.count > 1
        let chevron = hasPeers ? " ▾" : " ▾"
        nodeSwitcherButton.badgeText = info.badgeText + chevron
        switch info.kind {
        case .master:
            nodeSwitcherButton.fillColor = NSColor(srgbRed: 45 / 255, green: 25 / 255, blue: 19 / 255, alpha: 1)
            nodeSwitcherButton.borderColor = NSColor(srgbRed: 217 / 255, green: 119 / 255, blue: 87 / 255, alpha: 0.65)
            nodeSwitcherButton.textColor = NSColor(srgbRed: 245 / 255, green: 163 / 255, blue: 135 / 255, alpha: 1)
        case .peer:
            nodeSwitcherButton.fillColor = NSColor(srgbRed: 18 / 255, green: 34 / 255, blue: 44 / 255, alpha: 1)
            nodeSwitcherButton.borderColor = NSColor(srgbRed: 56 / 255, green: 189 / 255, blue: 248 / 255, alpha: 0.55)
            nodeSwitcherButton.textColor = NSColor(srgbRed: 125 / 255, green: 211 / 255, blue: 252 / 255, alpha: 1)
        case .standalone:
            nodeSwitcherButton.fillColor = NSColor(srgbRed: 28 / 255, green: 27 / 255, blue: 25 / 255, alpha: 1)
            nodeSwitcherButton.borderColor = NSColor(srgbRed: 52 / 255, green: 48 / 255, blue: 44 / 255, alpha: 1)
            nodeSwitcherButton.textColor = NSColor(srgbRed: 165 / 255, green: 161 / 255, blue: 154 / 255, alpha: 1)
        }
    }

    @objc private func showNodeSwitcherMenu(_ sender: NSButton) {
        let menu = NSMenu(title: "Switch Machine")
        let header = NSMenuItem(title: "Switch Dashboard View", action: nil, keyEquivalent: "")
        header.isEnabled = false
        menu.addItem(header)

        let nodes = currentTopology.nodes
        let activeId = viewedNodeId ?? currentTopology.selfNodeId
        if nodes.isEmpty {
            let localItem = NSMenuItem(title: "This Mac (Local)", action: #selector(nodeMenuItemSelected(_:)), keyEquivalent: "")
            localItem.target = self
            localItem.representedObject = ""
            localItem.state = viewedNodeId == nil ? .on : .off
            menu.addItem(localItem)
        } else {
            for (idx, node) in nodes.enumerated() {
                let key = idx < 9 ? "\(idx + 1)" : ""
                let item = NSMenuItem(title: node.menuTitle, action: #selector(nodeMenuItemSelected(_:)), keyEquivalent: key)
                if !key.isEmpty { item.keyEquivalentModifierMask = [.command, .control] }
                item.target = self
                item.representedObject = node.isSelf ? "" : node.nodeId
                let isCurrent = (node.isSelf && viewedNodeId == nil) || (!node.isSelf && node.nodeId == activeId)
                item.state = isCurrent ? .on : .off
                item.image = node.statusDotImage()
                menu.addItem(item)
            }
            if nodes.count == 1 {
                let hint = NSMenuItem(title: "No other machines joined yet", action: nil, keyEquivalent: "")
                hint.isEnabled = false
                menu.addItem(hint)
            }
        }

        menu.addItem(.separator())
        if viewedNodeId != nil {
            let back = NSMenuItem(title: "Return to This Mac", action: #selector(returnToLocalNode), keyEquivalent: "0")
            back.keyEquivalentModifierMask = [.command, .control]
            back.target = self
            menu.addItem(back)
        }
        let meshTab = NSMenuItem(title: "Network & Master Settings…", action: #selector(openMeshSettingsTab), keyEquivalent: "")
        meshTab.target = self
        menu.addItem(meshTab)

        let refresh = NSMenuItem(title: "Refresh Machine List", action: #selector(refreshMachinesClicked), keyEquivalent: "")
        refresh.target = self
        menu.addItem(refresh)

        menu.popUp(positioning: nil, at: NSPoint(x: 0, y: sender.bounds.height + 4), in: sender)
    }

    @objc private func nodeMenuItemSelected(_ sender: NSMenuItem) {
        let raw = (sender.representedObject as? String) ?? ""
        switchToNode(raw.isEmpty ? nil : raw)
    }

    @objc func returnToLocalNode() {
        switchToNode(nil)
    }

    @objc func openMeshSettingsTab() {
        highlightRoute("#/mesh")
        activeRouteHash = "#/mesh"
        webView.evaluateJavaScript("window.location.hash = '#/mesh';", completionHandler: nil)
    }

    @objc private func refreshMachinesClicked() {
        refreshMeshRole()
    }

    func switchToNode(_ nodeId: String?) {
        let trimmed = nodeId?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let normalized: String? = (trimmed.isEmpty || (!currentTopology.selfNodeId.isEmpty && trimmed == currentTopology.selfNodeId)) ? nil : trimmed
        viewedNodeId = normalized
        applyMeshBadge()
        onTopologyChanged?(currentTopology, viewedNodeId)
        load()
    }

    // MARK: - Route Quick-Jump

    @objc private func routeButtonClicked(_ sender: DeckPillButton) {
        guard sender.tag >= 0, sender.tag < routeButtons.count else { return }
        let targetHash = routeButtons[sender.tag].hash
        highlightRoute(targetHash)
        let escaped = targetHash.replacingOccurrences(of: "'", with: "")
        webView.evaluateJavaScript("window.location.hash = '\(escaped)';", completionHandler: nil)
    }

    private func highlightRoute(_ rawHash: String) {
        if !rawHash.isEmpty {
            activeRouteHash = rawHash.hasPrefix("#") ? rawHash : ("#" + rawHash)
        }
        let clean = rawHash.split(separator: "?").first.map(String.init) ?? rawHash
        let normalized = clean.isEmpty || clean == "#" || clean == "#/" ? "#/overview" : clean.lowercased()
        for entry in routeButtons {
            entry.button.isActiveRoute = normalized == entry.hash || normalized.hasPrefix(entry.hash + "/")
        }
    }

    // MARK: - Server state

    func apply(_ state: ServerSupervisor.State) {
        currentState = state
        statusText = NSAttributedString(
            string: "● \(Self.statusWord(state)) · :\(dashboardURL.port ?? 0)",
            attributes: [.foregroundColor: Self.statusColor(state), .font: NSFont.monospacedDigitSystemFont(ofSize: 11.5, weight: .medium)]
        )
        statusLabel.attributedStringValue = statusText
        relayoutDeckBar()
        switch state {
        case .running:
            refreshMeshRole()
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
        let targetURL = activeDashboardURL
        if let remoteId = viewedNodeId {
            let label = currentTopology.nodes.first(where: { $0.nodeId == remoteId })?.displayName ?? remoteId
            overlay.show("Connecting to \(label) Mission Control…", spinning: true, retry: false)
        } else {
            overlay.show("Loading Mission Control…", spinning: true, retry: false)
        }
        webView.load(URLRequest(url: targetURL))
    }

    @objc func reloadPage() {
        if webView.url == nil { load() } else { webView.reload() }
    }

    @objc func openInBrowser() {
        NSWorkspace.shared.open(activeDashboardURL)
    }

    @objc func copyConnectURL() {
        onCopyConnect?()
    }

    func flashCopied(_ text: String) {
        flashWorkItem?.cancel()
        let short = text.count > 24 ? String(text.prefix(24)) + "…" : text
        statusLabel.attributedStringValue = NSAttributedString(
            string: "● Copied \(short)",
            attributes: [.foregroundColor: NSColor(srgbRed: 245 / 255, green: 163 / 255, blue: 135 / 255, alpha: 1), .font: NSFont.monospacedDigitSystemFont(ofSize: 11.5, weight: .medium)]
        )
        relayoutDeckBar()
        let work = DispatchWorkItem { [weak self] in
            if let self {
                self.statusLabel.attributedStringValue = self.statusText
                self.relayoutDeckBar()
            }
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
    @objc func actualTextSize() { setTextScale(1) }

    private func setZoom(_ value: Double) {
        zoom = value
        UserDefaults.standard.set(value, forKey: "santawork.pageZoom")
        webView.pageZoom = value
        updateZoomLabels()
    }

    private func setTextScale(_ value: Double) {
        textScale = value
        UserDefaults.standard.set(value, forKey: "santawork.textScale")
        applyTextScale()
        updateZoomLabels()
    }

    private func applyTextScale() {
        if webView.responds(to: NSSelectorFromString("_setTextZoomFactor:")) {
            // KVC resolves `textZoomFactor` to WebKit's `_setTextZoomFactor:`, scaling text & line-height independently of layout viewport.
            webView.setValue(textScale, forKey: "textZoomFactor")
        } else {
            let script = textScale == 1
                ? "document.documentElement.style.removeProperty('-webkit-text-size-adjust');"
                : "document.documentElement.style.webkitTextSizeAdjust = '\(Int((textScale * 100).rounded()))%';"
            webView.evaluateJavaScript(script, completionHandler: nil)
        }
    }

    private func updateZoomLabels() {
        let zPct = Int((zoom * 100).rounded())
        let tPct = Int((textScale * 100).rounded())
        zoomResetButton?.title = "\(zPct)%"
        zoomResetButton?.toolTip = "Page zoom \(zPct)% — click to reset to 100% (⌘0)"
        textResetButton?.title = "\(tPct)%"
        textResetButton?.toolTip = "Text size \(tPct)% — click to reset to 100% (⌥⌘0)"
        relayoutDeckBar()
    }

    private static let routeSyncScript = """
    (function() {
      function notifyRoute() {
        try {
          if (window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.santaworkRoute) {
            window.webkit.messageHandlers.santaworkRoute.postMessage(window.location.hash || '#/overview');
          }
        } catch (_) {}
      }
      window.addEventListener('hashchange', notifyRoute);
      notifyRoute();
    })();
    """

    // MARK: - WKNavigationDelegate & Script Messages

    func webView(_ webView: WKWebView, didCommit navigation: WKNavigation!) {
        applyTextScale()
        syncViewedNodeFromWebView()
        applyMeshBadge()
        onTopologyChanged?(currentTopology, viewedNodeId)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        lastLoadFailed = false
        overlay.hide()
        applyTextScale()
        syncViewedNodeFromWebView()
        applyMeshBadge()
        refreshMeshRole()
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { fail(error) }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) { fail(error) }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        webView.reload()
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        if message.name == "santaworkClipboard", let text = message.body as? String {
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(text, forType: .string)
            flashCopied(String(text.prefix(60)))
        } else if message.name == "santaworkRoute", let routeHash = message.body as? String {
            highlightRoute(routeHash)
        } else if message.name == "santaworkNode", let nodeId = message.body as? String {
            let trimmed = nodeId.trimmingCharacters(in: .whitespacesAndNewlines)
            viewedNodeId = (trimmed.isEmpty || trimmed == currentTopology.selfNodeId) ? nil : trimmed
            applyMeshBadge()
            onTopologyChanged?(currentTopology, viewedNodeId)
        }
    }

    private func fail(_ error: Error) {
        let error = error as NSError
        guard error.code != NSURLErrorCancelled else { return }
        lastLoadFailed = true
        overlay.show("Can't reach SantaWork at \(activeDashboardURL.absoluteString)\n\(error.localizedDescription)", spinning: false, retry: true)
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
