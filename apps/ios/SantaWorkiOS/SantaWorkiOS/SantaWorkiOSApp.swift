import SwiftUI

@main
struct SantaWorkApp: App {
    @State private var session = DashboardSession()

    var body: some Scene {
        WindowGroup {
            ContentView(session: session)
        }
        .commands {
            CommandMenu("View") {
                Button("Zoom Out") { session.zoomOut() }
                    .keyboardShortcut("-", modifiers: .command)
                    .disabled(session.zoom == PageZoom.levels.first)
                Button("Zoom In") { session.zoomIn() }
                    .keyboardShortcut("=", modifiers: .command)
                    .disabled(session.zoom == PageZoom.levels.last)
                Button("Actual Size") { session.resetZoom() }
                    .keyboardShortcut("0", modifiers: .command)
                Divider()
                Button("Text Smaller") { session.scaleDown() }
                    .keyboardShortcut("-", modifiers: [.command, .option])
                    .disabled(session.scale == TextScale.levels.first)
                Button("Text Larger") { session.scaleUp() }
                    .keyboardShortcut("=", modifiers: [.command, .option])
                    .disabled(session.scale == TextScale.levels.last)
                Button("Actual Text Size") { session.resetScale() }
                    .keyboardShortcut("0", modifiers: [.command, .option])
            }
            CommandMenu("Server") {
                ForEach(Array(session.endpoints.prefix(9).enumerated()), id: \.element.id) { index, endpoint in
                    Button(endpoint.name) { session.select(endpoint) }
                        .keyboardShortcut(KeyEquivalent(Character("\(index + 1)")), modifiers: .command)
                }

                Button("Add / Edit Server…") { session.showServerSheet = true }
                    .keyboardShortcut(",", modifiers: .command)

                if !session.meshNodes.isEmpty {
                    Divider()
                    ForEach(session.meshNodes) { machine in
                        Button("View \(machine.menuLabel)") {
                            session.selectMeshMachine(machine.isSelf ? nil : machine.nodeId)
                        }
                    }
                    if session.isViewingRemoteMeshNode {
                        Button("Return to \(session.gatewayTitle) Host") {
                            session.selectMeshMachine(nil)
                        }
                        .keyboardShortcut("0", modifiers: [.command, .control])
                    }
                }

                Divider()

                Button("Refresh Machine List") {
                    session.refreshMeshNodes()
                }
                .keyboardShortcut("r", modifiers: [.command, .shift])

                Button("Reload") {
                    session.reload()
                }
                .keyboardShortcut("r", modifiers: .command)
            }
        }
    }
}
