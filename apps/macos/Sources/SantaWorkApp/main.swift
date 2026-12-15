import AppKit
import Foundation

signal(SIGPIPE, SIG_IGN)

let arguments = CommandLine.arguments

func optionValue(_ flag: String) -> String? {
    guard let index = arguments.firstIndex(of: flag), index + 1 < arguments.count else { return nil }
    return arguments[index + 1]
}

if let port = optionValue("--mock-server").flatMap({ Int($0) }) {
    exit(MockServer.run(port: port))
}
if arguments.contains("--self-test") {
    exit(SelfTest.run(configPath: optionValue("--config"), attachPort: optionValue("--attach").flatMap { Int($0) }))
}

let application = NSApplication.shared
let delegate = SantaWorkAppDelegate(configuration: AppConfiguration(configURL: AppConfiguration.defaultConfigURL()))
application.delegate = delegate
application.run()
