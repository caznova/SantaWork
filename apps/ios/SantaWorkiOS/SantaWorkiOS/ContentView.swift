import SwiftUI

enum V3Theme {
    static let canvas = Color(red: 14.0 / 255.0, green: 14.0 / 255.0, blue: 13.0 / 255.0)
    static let uiCanvas = UIColor(red: 14.0 / 255.0, green: 14.0 / 255.0, blue: 13.0 / 255.0, alpha: 1.0)
    static let surface = Color(red: 22.0 / 255.0, green: 22.0 / 255.0, blue: 21.0 / 255.0)
    static let remoteSurface = Color(red: 52.0 / 255.0, green: 36.0 / 255.0, blue: 14.0 / 255.0)
    static let line = Color.white.opacity(0.09)
    static let remoteLine = Color(red: 245.0 / 255.0, green: 158.0 / 255.0, blue: 11.0 / 255.0).opacity(0.75)
    static let text = Color(red: 243.0 / 255.0, green: 243.0 / 255.0, blue: 239.0 / 255.0)
    static let remoteText = Color(red: 253.0 / 255.0, green: 213.0 / 255.0, blue: 118.0 / 255.0)
    static let text2 = Color(red: 166.0 / 255.0, green: 166.0 / 255.0, blue: 158.0 / 255.0)
    static let accent = Color(red: 217.0 / 255.0, green: 119.0 / 255.0, blue: 87.0 / 255.0)
    static let controlRadius: CGFloat = 6
}

struct ContentView: View {
    @Bindable var session: DashboardSession
    @Environment(\.horizontalSizeClass) private var horizontalSizeClass
    @Environment(\.verticalSizeClass) private var verticalSizeClass

    private static let quickRoutes: [(title: String, icon: String, hash: String)] = [
        ("Overview", "gauge.with.dots.needle.bottom.50percent", "#/overview"),
        ("Chat", "bubble.left.and.bubble.right", "#/chat"),
        ("Agents", "envelope.badge", "#/agents"),
        ("Swarm", "point.3.connected.trianglepath.dotted", "#/swarm"),
        ("Models", "square.stack.3d.up", "#/pool"),
        ("Proxy Pool", "arrow.triangle.branch", "#/proxies"),
        ("Memory", "brain", "#/memory"),
        ("Knowledge", "book.closed", "#/knowledge"),
        ("Skills", "sparkles", "#/skills"),
        ("Code Index", "doc.text.magnifyingglass", "#/codeindex"),
        ("Network & Master", "network", "#/mesh"),
        ("Settings", "gearshape", "#/settings"),
    ]

    var body: some View {
        VStack(spacing: 0) {
            // Reserve a row so native controls never cover dashboard controls.
            nativeControls
                .padding(.horizontal, 8)
                .padding(.top, 2)
                .padding(.bottom, 4)

            ZStack {
                DashboardWebView(
                    session: session,
                    endpoint: session.selectedEndpoint,
                    viewedNodeId: session.viewedNodeId,
                    zoom: session.zoom,
                    scale: session.scale,
                    reloadToken: session.reloadToken,
                    routeJumpToken: session.routeJumpToken
                )

                if let loadError = session.loadError {
                    errorView(loadError)
                }
            }
        }
        // Only the background extends under the island and home indicator.
        .background {
            VStack(spacing: 0) {
                V3Theme.canvas
                if horizontalSizeClass == .compact && verticalSizeClass == .regular {
                    V3Theme.surface.frame(height: 60)
                }
            }
            .ignoresSafeArea()
        }
        .preferredColorScheme(.dark)
        .refreshable {
            session.reload()
        }
        .sheet(isPresented: $session.showServerSheet) {
            ServersSheet(session: session)
        }
    }

    private var nativeControls: some View {
        ViewThatFits(in: .horizontal) {
            HStack(spacing: 8) {
                Spacer(minLength: 0)
                controls(horizontalPadding: 10)
                zoomControls(buttonWidth: 44, valueWidth: 44)
                scaleControls(buttonWidth: 44, valueWidth: 44)
            }
            .fixedSize(horizontal: true, vertical: false)
            HStack(spacing: 6) {
                Spacer(minLength: 0)
                controls(horizontalPadding: 8)
                zoomControls(buttonWidth: 34, valueWidth: 40)
                scaleControls(buttonWidth: 34, valueWidth: 40)
            }
            .fixedSize(horizontal: true, vertical: false)
            VStack(alignment: .trailing, spacing: 8) {
                HStack(spacing: 0) {
                    Spacer(minLength: 0)
                    controls(horizontalPadding: 10)
                }
                HStack(spacing: 8) {
                    Spacer(minLength: 0)
                    zoomControls(buttonWidth: 44, valueWidth: 44)
                    scaleControls(buttonWidth: 44, valueWidth: 44)
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .trailing)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("nativeControls")
    }

    private func controls(horizontalPadding: CGFloat) -> some View {
        let isRemote = session.isViewingRemoteMeshNode
        return Menu {
            if !session.meshNodes.isEmpty {
                Section("Machines in Network") {
                    ForEach(session.meshNodes) { machine in
                        let isSelected = (machine.isSelf && !isRemote) || (!machine.isSelf && session.viewedNodeId == machine.nodeId)
                        Button {
                            session.selectMeshMachine(machine.isSelf ? nil : machine.nodeId)
                        } label: {
                            Label(machine.menuLabel, systemImage: isSelected ? "checkmark.circle.fill" : "desktopcomputer")
                        }
                    }
                    if isRemote {
                        Button("Return to \(session.gatewayTitle) Host", systemImage: "arrow.uturn.backward") {
                            session.selectMeshMachine(nil)
                        }
                    }
                }
            }

            Section("Saved Servers") {
                Picker("Server", selection: serverSelection) {
                    ForEach(session.endpoints) { endpoint in
                        Text(endpoint.name).tag(endpoint.id)
                    }
                }
                Button("Manage Servers…", systemImage: "server.rack") {
                    session.showServerSheet = true
                }
            }

            Menu("Jump to Section", systemImage: "rectangle.grid.2x2") {
                ForEach(Self.quickRoutes, id: \.hash) { item in
                    Button(item.title, systemImage: item.icon) {
                        session.jumpToRoute(item.hash)
                    }
                }
            }

            Divider()
            Button("Reload Dashboard", systemImage: "arrow.clockwise") {
                session.reload()
            }
            Button("Refresh Machine List", systemImage: "network") {
                session.refreshMeshNodes()
            }
            Divider()
            Button("Zoom Out", systemImage: "minus.magnifyingglass") {
                session.zoomOut()
            }
            .disabled(session.zoom == PageZoom.levels.first)
            Button("Actual Size (100%)") {
                session.resetZoom()
            }
            Button("Zoom In", systemImage: "plus.magnifyingglass") {
                session.zoomIn()
            }
            .disabled(session.zoom == PageZoom.levels.last)
            Divider()
            Button("Scale Down", systemImage: "textformat.size.smaller") {
                session.scaleDown()
            }
            .disabled(session.scale == TextScale.levels.first)
            Button("Actual Text Size (100%)") {
                session.resetScale()
            }
            Button("Scale Up", systemImage: "textformat.size.larger") {
                session.scaleUp()
            }
            .disabled(session.scale == TextScale.levels.last)
        } label: {
            Label(
                session.activeMachineTitle,
                systemImage: isRemote ? "arrow.left.arrow.right.circle.fill" : "ellipsis.circle"
            )
            .labelStyle(.titleAndIcon)
            .font(.footnote.weight(.semibold))
            .foregroundStyle(isRemote ? V3Theme.remoteText : V3Theme.text)
            .lineLimit(1)
            .fixedSize(horizontal: true, vertical: false)
            .padding(.horizontal, horizontalPadding)
            .frame(minHeight: 44)
        }
        .accessibilityLabel("Server, \(session.activeMachineTitle)")
        .environment(\.colorScheme, .dark)
        .frame(minHeight: 44)
        .background(
            isRemote ? V3Theme.remoteSurface : V3Theme.surface,
            in: RoundedRectangle(cornerRadius: V3Theme.controlRadius, style: .continuous)
        )
        .overlay {
            RoundedRectangle(cornerRadius: V3Theme.controlRadius, style: .continuous)
                .strokeBorder(isRemote ? V3Theme.remoteLine : V3Theme.line, lineWidth: 1)
                .allowsHitTesting(false)
        }
    }

    private var serverSelection: Binding<UUID> {
        Binding(
            get: { session.selectedEndpoint.id },
            set: { id in
                if let endpoint = session.endpoints.first(where: { $0.id == id }) {
                    session.select(endpoint)
                }
            }
        )
    }

    private func zoomControls(buttonWidth: CGFloat, valueWidth: CGFloat) -> some View {
        HStack(spacing: 0) {
            Button {
                session.zoomOut()
            } label: {
                Image(systemName: "minus.magnifyingglass")
                    .frame(minWidth: buttonWidth, minHeight: 44)
                    .contentShape(Rectangle())
            }
            .accessibilityLabel("Zoom Out")
            .accessibilityIdentifier("zoomOutButton")
            .disabled(session.zoom == PageZoom.levels.first)

            Button {
                session.resetZoom()
            } label: {
                Text("\(Int((session.zoom * 100).rounded()))%")
                    .monospacedDigit()
                    .lineLimit(1)
                    .fixedSize(horizontal: true, vertical: false)
                    .frame(minWidth: valueWidth, minHeight: 44)
                    .contentShape(Rectangle())
            }
            .accessibilityLabel("Actual Size, reset zoom to 100 percent")
            .accessibilityValue("\(Int((session.zoom * 100).rounded())) percent")
            .accessibilityIdentifier("zoomResetButton")

            Button {
                session.zoomIn()
            } label: {
                Image(systemName: "plus.magnifyingglass")
                    .frame(minWidth: buttonWidth, minHeight: 44)
                    .contentShape(Rectangle())
            }
            .accessibilityLabel("Zoom In")
            .accessibilityIdentifier("zoomInButton")
            .disabled(session.zoom == PageZoom.levels.last)
        }
        .buttonStyle(.plain)
        .font(.footnote.weight(.semibold))
        .foregroundStyle(V3Theme.text)
        .background(V3Theme.surface, in: RoundedRectangle(cornerRadius: V3Theme.controlRadius, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: V3Theme.controlRadius, style: .continuous)
                .strokeBorder(V3Theme.line, lineWidth: 1)
                .allowsHitTesting(false)
        }
        .environment(\.colorScheme, .dark)
    }

    private func scaleControls(buttonWidth: CGFloat, valueWidth: CGFloat) -> some View {
        let percent = Int((session.scale * 100).rounded())
        return HStack(spacing: 0) {
            Button {
                session.scaleDown()
            } label: {
                Image(systemName: "textformat.size.smaller")
                    .frame(minWidth: buttonWidth, minHeight: 44)
                    .contentShape(Rectangle())
            }
            .accessibilityLabel("Scale Down")
            .accessibilityIdentifier("scaleDownButton")
            .disabled(session.scale == TextScale.levels.first)

            Button {
                session.resetScale()
            } label: {
                Text("\(percent)%")
                    .monospacedDigit()
                    .lineLimit(1)
                    .fixedSize(horizontal: true, vertical: false)
                    .frame(minWidth: valueWidth, minHeight: 44)
                    .contentShape(Rectangle())
            }
            .accessibilityLabel("Actual Text Size, reset to 100 percent")
            .accessibilityValue("\(percent) percent")
            .accessibilityIdentifier("scaleResetButton")

            Button {
                session.scaleUp()
            } label: {
                Image(systemName: "textformat.size.larger")
                    .frame(minWidth: buttonWidth, minHeight: 44)
                    .contentShape(Rectangle())
            }
            .accessibilityLabel("Scale Up")
            .accessibilityIdentifier("scaleUpButton")
            .disabled(session.scale == TextScale.levels.last)
        }
        .buttonStyle(.plain)
        .font(.footnote.weight(.semibold))
        .foregroundStyle(V3Theme.text)
        .background(V3Theme.surface, in: RoundedRectangle(cornerRadius: V3Theme.controlRadius, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: V3Theme.controlRadius, style: .continuous)
                .strokeBorder(V3Theme.line, lineWidth: 1)
                .allowsHitTesting(false)
        }
        .environment(\.colorScheme, .dark)
    }

    private func errorView(_ message: String) -> some View {
        VStack(spacing: 16) {
            Image(systemName: "wifi.exclamationmark")
                .font(.largeTitle)
                .foregroundStyle(V3Theme.accent)
            Text("Couldn't open \(session.activeMachineTitle)")
                .font(.headline)
            Text(session.selectedEndpoint.baseURL)
                .font(.subheadline)
                .foregroundStyle(V3Theme.text2)
                .multilineTextAlignment(.center)
            Text(message)
                .font(.callout)
                .multilineTextAlignment(.center)
                .foregroundStyle(V3Theme.text2)
            Button("Retry") {
                session.reload()
            }
            .buttonStyle(.borderedProminent)
            .tint(V3Theme.accent)
            HStack(spacing: 12) {
                Button("Edit Server") {
                    session.showServerSheet = true
                }
                if let alternate = session.alternateEndpoint {
                    Button("Switch to \(alternate.name)") {
                        session.select(alternate)
                    }
                }
            }
            .buttonStyle(.bordered)
            .tint(V3Theme.text)
        }
        .padding(28)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(V3Theme.canvas.opacity(0.96))
        .foregroundStyle(V3Theme.text)
    }
}

/// Add, edit, delete or pick a saved server.
struct ServersSheet: View {
    @Environment(\.dismiss) private var dismiss
    var session: DashboardSession

    var body: some View {
        NavigationStack {
            List {
                ForEach(session.endpoints) { endpoint in
                    NavigationLink {
                        ServerEditor(session: session, endpoint: endpoint)
                    } label: {
                        let isSelected = endpoint.id == session.selectedEndpoint.id
                        HStack(spacing: 10) {
                            Image(systemName: isSelected ? "checkmark.circle.fill" : "circle")
                                .foregroundStyle(isSelected ? V3Theme.accent : V3Theme.text2)
                            VStack(alignment: .leading, spacing: 2) {
                                Text(endpoint.name).foregroundStyle(V3Theme.text)
                                Text(endpoint.components?.host ?? endpoint.baseURL)
                                    .font(.footnote)
                                    .foregroundStyle(V3Theme.text2)
                            }
                        }
                    }
                }
                .onDelete { offsets in
                    session.deleteEndpoints(at: offsets)
                }

                NavigationLink {
                    ServerEditor(session: session, endpoint: nil)
                } label: {
                    Label("Add Server…", systemImage: "plus")
                }
            }
            .navigationTitle("Servers")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                }
                ToolbarItem(placement: .topBarLeading) { EditButton() }
            }
        }
        .preferredColorScheme(.dark)
    }
}

/// Draft editor for one server; pass `endpoint: nil` to add.
struct ServerEditor: View {
    var session: DashboardSession
    let endpoint: ServerEndpoint?
    @Environment(\.dismiss) private var dismiss
    @State private var name: String
    @State private var baseURL: String
    @State private var accessToken: String

    init(session: DashboardSession, endpoint: ServerEndpoint?) {
        self.session = session
        self.endpoint = endpoint
        _name = State(initialValue: endpoint?.name ?? "")
        _baseURL = State(initialValue: endpoint?.baseURL ?? "")
        _accessToken = State(initialValue: endpoint?.accessToken ?? "")
    }

    private var trimmedBase: String { baseURL.trimmingCharacters(in: .whitespacesAndNewlines) }
    private var isValid: Bool { ServerEndpoint.isValidAddress(trimmedBase) }

    var body: some View {
        Form {
            Section {
                TextField("Name", text: $name, prompt: Text("My Server"))
                TextField("Server URL", text: $baseURL, prompt: Text("http://100.64.0.1:19898 or https://example.trycloudflare.com"))
                    .keyboardType(.URL)
                    .textContentType(.URL)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                if !trimmedBase.isEmpty && !isValid {
                    Text("Enter an http:// or https:// address.")
                        .font(.footnote)
                        .foregroundStyle(V3Theme.accent)
                }
            } header: {
                Text("Server")
            } footer: {
                Text("Saving makes this the active server. Swipe left in Servers to delete.")
            }

            Section {
                SecureField("Remote Access Token (optional)", text: $accessToken)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
            } header: {
                Text("Remote Access")
            } footer: {
                Text("Paste the Remote Access Token from the server's Settings tab. Leave empty for servers that do not require one.")
            }
        }
        .navigationTitle(endpoint == nil ? "Add Server" : "Edit Server")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .cancellationAction) {
                Button("Cancel") { dismiss() }
            }
            ToolbarItem(placement: .confirmationAction) {
                Button("Save") {
                    let fallbackName = ServerEndpoint(name: "", baseURL: trimmedBase).components?.host ?? trimmedBase
                    let trimmedName = name.trimmingCharacters(in: .whitespacesAndNewlines)
                    session.upsert(ServerEndpoint(
                        id: endpoint?.id ?? UUID(),
                        name: trimmedName.isEmpty ? fallbackName : trimmedName,
                        baseURL: trimmedBase,
                        accessToken: accessToken.trimmingCharacters(in: .whitespacesAndNewlines)
                    ))
                    dismiss()
                }
                .disabled(!isValid)
            }
        }
    }
}
