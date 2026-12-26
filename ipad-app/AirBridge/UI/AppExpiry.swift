import Foundation

/// An app installed without the App Store stops opening after some days (7 with a free Apple account).
/// The date is in the profile inside the app, so people can be told before it happens.
enum AppExpiry {
    static let date: Date? = read()

    /// Whole days left, or nil when there is no such date.
    static var daysLeft: Int? {
        guard let date = date else { return nil }
        return max(0, Int(date.timeIntervalSinceNow / 86_400))
    }

    private static func read() -> Date? {
        guard let url = Bundle.main.url(forResource: "embedded", withExtension: "mobileprovision"),
              let data = try? Data(contentsOf: url),
              let start = data.range(of: Data("<?xml".utf8)),
              let end = data.range(of: Data("</plist>".utf8)),
              start.lowerBound < end.upperBound else { return nil }
        let body = data.subdata(in: start.lowerBound..<end.upperBound)
        let plist = try? PropertyListSerialization.propertyList(from: body, options: [], format: nil)
        guard let values = plist as? [String: Any] else { return nil }
        return values["ExpirationDate"] as? Date
    }
}
