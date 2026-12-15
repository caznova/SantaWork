// swift-tools-version:5.9
import PackageDescription

let package = Package(
    name: "SantaWorkApp",
    platforms: [.macOS(.v12)],
    targets: [
        .executableTarget(name: "SantaWorkApp", path: "Sources/SantaWorkApp")
    ]
)
