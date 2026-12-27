import Foundation
import UIKit
import VideoToolbox

/// What the app tells a PC about this iPad.
enum DeviceInfo {
    private static let nameKey = "deviceName"
    private static let idKey = "appID"

    static var appVersion: String {
        return (Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String) ?? "2.4.0"
    }

    /// A random id made at first start. The keychain keeps it when the app is installed again.
    static func appID() -> String {
        let defaults = UserDefaults.standard
        if let data = Keychain.load(service: "AirBridge", account: idKey), let text = String(data: data, encoding: .utf8),
           UUID(uuidString: text) != nil {
            return text
        }
        var id: String = defaults.string(forKey: idKey) ?? ""
        if UUID(uuidString: id) == nil {
            id = UUID().uuidString.lowercased()
            defaults.set(id, forKey: idKey)
        }
        _ = Keychain.save(Data(id.utf8), service: "AirBridge", account: idKey)
        return id
    }

    @MainActor static func savedName() -> String {
        let saved: String = UserDefaults.standard.string(forKey: nameKey) ?? ""
        return saved.isEmpty ? defaultName() : saved
    }

    static func saveName(_ name: String) {
        UserDefaults.standard.set(name, forKey: nameKey)
    }

    /// iPadOS 16 and later answer just "iPad" when an app asks for the iPad's name; the model says more.
    @MainActor static func defaultName() -> String {
        let name: String = UIDevice.current.name
        return name.isEmpty || name == "iPad" ? modelName(modelIdentifier) : name
    }

    /// Such as "iPad15,7".
    static let modelIdentifier: String = {
        if let simulated = ProcessInfo.processInfo.environment["SIMULATOR_MODEL_IDENTIFIER"] { return simulated }
        var size = 0
        guard sysctlbyname("hw.machine", nil, &size, nil, 0) == 0, size > 0 else { return "iPad" }
        var bytes = [CChar](repeating: 0, count: size)
        guard sysctlbyname("hw.machine", &bytes, &size, nil, 0) == 0 else { return "iPad" }
        return String(cString: bytes)
    }()

    static let supportsHEVC: Bool = VTIsHardwareDecodeSupported(kCMVideoCodecType_HEVC)

    static func modelName(_ identifier: String) -> String {
        return names[identifier] ?? "iPad"
    }

    private static let names: [String: String] = {
        let models: [(String, [String])] = [
            ("iPad (5th generation)", ["6,11", "6,12"]),
            ("iPad (6th generation)", ["7,5", "7,6"]),
            ("iPad (7th generation)", ["7,11", "7,12"]),
            ("iPad (8th generation)", ["11,6", "11,7"]),
            ("iPad (9th generation)", ["12,1", "12,2"]),
            ("iPad (10th generation)", ["13,18", "13,19"]),
            ("iPad (A16)", ["15,7", "15,8"]),
            ("iPad mini (5th generation)", ["11,1", "11,2"]),
            ("iPad mini (6th generation)", ["14,1", "14,2"]),
            ("iPad mini (A17 Pro)", ["16,1", "16,2"]),
            ("iPad Air (3rd generation)", ["11,3", "11,4"]),
            ("iPad Air (4th generation)", ["13,1", "13,2"]),
            ("iPad Air (5th generation)", ["13,16", "13,17"]),
            ("iPad Air 11-inch (M2)", ["14,8", "14,9"]),
            ("iPad Air 13-inch (M2)", ["14,10", "14,11"]),
            ("iPad Air 11-inch (M3)", ["15,3", "15,4"]),
            ("iPad Air 13-inch (M3)", ["15,5", "15,6"]),
            ("iPad Air 11-inch (M4)", ["16,8", "16,9"]),
            ("iPad Air 13-inch (M4)", ["16,10", "16,11"]),
            ("iPad Pro 9.7-inch", ["6,3", "6,4"]),
            ("iPad Pro 10.5-inch", ["7,3", "7,4"]),
            ("iPad Pro 12.9-inch", ["6,7", "6,8"]),
            ("iPad Pro 12.9-inch (2nd generation)", ["7,1", "7,2"]),
            ("iPad Pro 12.9-inch (3rd generation)", ["8,5", "8,6", "8,7", "8,8"]),
            ("iPad Pro 12.9-inch (4th generation)", ["8,11", "8,12"]),
            ("iPad Pro 12.9-inch (5th generation)", ["13,8", "13,9", "13,10", "13,11"]),
            ("iPad Pro 12.9-inch (6th generation)", ["14,5", "14,6"]),
            ("iPad Pro 11-inch", ["8,1", "8,2", "8,3", "8,4"]),
            ("iPad Pro 11-inch (2nd generation)", ["8,9", "8,10"]),
            ("iPad Pro 11-inch (3rd generation)", ["13,4", "13,5", "13,6", "13,7"]),
            ("iPad Pro 11-inch (4th generation)", ["14,3", "14,4"]),
            ("iPad Pro 11-inch (M4)", ["16,3", "16,4"]),
            ("iPad Pro 13-inch (M4)", ["16,5", "16,6"]),
            ("iPad Pro 11-inch (M5)", ["17,1", "17,2"]),
            ("iPad Pro 13-inch (M5)", ["17,3", "17,4"]),
        ]
        var table: [String: String] = [:]
        for (name, numbers) in models {
            for number in numbers { table["iPad" + number] = name }
        }
        return table
    }()

    /// This iPad's IPv4 address on Wi-Fi, or "".
    static func wifiAddress() -> String {
        var first: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&first) == 0 else { return "" }
        defer { freeifaddrs(first) }
        var next: UnsafeMutablePointer<ifaddrs>? = first
        while let entry = next?.pointee {
            next = entry.ifa_next
            guard let address = entry.ifa_addr, address.pointee.sa_family == sa_family_t(AF_INET),
                  String(cString: entry.ifa_name) == "en0" else { continue }
            let number: UInt32 = address.withMemoryRebound(to: sockaddr_in.self, capacity: 1) {
                (inet: UnsafeMutablePointer<sockaddr_in>) -> UInt32 in
                UInt32(bigEndian: inet.pointee.sin_addr.s_addr)
            }
            return "\(number >> 24).\((number >> 16) & 255).\((number >> 8) & 255).\(number & 255)"
        }
        return ""
    }
}
