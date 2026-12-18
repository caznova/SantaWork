import Foundation

/// Browser page-zoom stops, shared by native controls and saved preferences.
enum PageZoom {
    static let defaultsKey = "SantaWork.pageZoom"
    static let levels: [Double] = [0.5, 0.67, 0.75, 0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0]

    static func normalized(_ value: Double) -> Double {
        guard value.isFinite, (levels.first!...levels.last!).contains(value) else { return 1.0 }
        return levels.min { abs($0 - value) < abs($1 - value) }!
    }

    static func lower(_ value: Double) -> Double {
        let index = levels.firstIndex(of: normalized(value))!
        return levels[max(0, index - 1)]
    }

    static func higher(_ value: Double) -> Double {
        let index = levels.firstIndex(of: normalized(value))!
        return levels[min(levels.count - 1, index + 1)]
    }

    static var remembered: Double {
        normalized(UserDefaults.standard.double(forKey: defaultsKey))
    }

    static func remember(_ value: Double) {
        UserDefaults.standard.set(value, forKey: defaultsKey)
    }
}
