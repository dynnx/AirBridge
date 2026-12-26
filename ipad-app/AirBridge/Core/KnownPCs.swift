import Foundation
import Security

/// A PC that may show its picture here.
struct KnownPC {
    let id: String                                  // 32 hex digits
    var name: String
    var secret: Data
}

/// The paired PCs, one entry each in this iPad's keychain.
enum KnownPCs {
    private static let service = "AirBridge.PCs"

    static func load() -> [KnownPC] {
        var query: [CFString: Any] = [kSecClass: kSecClassGenericPassword, kSecAttrService: service]
        query[kSecMatchLimit] = kSecMatchLimitAll
        query[kSecReturnAttributes] = true
        query[kSecReturnData] = true
        var result: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &result) == errSecSuccess,
              let items = result as? [[String: Any]] else { return [] }
        var found: [KnownPC] = []
        for item in items {
            guard let id = item[kSecAttrAccount as String] as? String,
                  let data = item[kSecValueData as String] as? Data,
                  let value = (try? JSONSerialization.jsonObject(with: data)) as? [String: String],
                  let secret = Data(base64Encoded: value["secret"] ?? ""), secret.count == 32 else { continue }
            found.append(KnownPC(id: id, name: value["name"] ?? "PC", secret: secret))
        }
        return found
    }

    static func save(_ pc: KnownPC) -> Bool {
        let value: [String: String] = ["name": pc.name, "secret": pc.secret.base64EncodedString()]
        guard let data = try? JSONSerialization.data(withJSONObject: value) else { return false }
        return Keychain.save(data, service: service, account: pc.id)
    }

    static func remove(_ id: String) {
        Keychain.remove(service: service, account: id)
    }

    /// Up to version 1.3 there was room for one PC, and it had no id.
    static func removeOldEntry() {
        Keychain.remove(service: "AirBridge", account: "pc")
    }
}

/// Small items that stay on this iPad.
enum Keychain {
    private static func item(_ service: String, _ account: String) -> [CFString: Any] {
        return [kSecClass: kSecClassGenericPassword, kSecAttrService: service, kSecAttrAccount: account]
    }

    static func load(service: String, account: String) -> Data? {
        var query = item(service, account)
        query[kSecReturnData] = true
        var result: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &result) == errSecSuccess else { return nil }
        return result as? Data
    }

    static func save(_ data: Data, service: String, account: String) -> Bool {
        let query = item(service, account)
        let change: [CFString: Any] = [kSecValueData: data]
        let status: OSStatus = SecItemUpdate(query as CFDictionary, change as CFDictionary)
        if status == errSecSuccess { return true }
        guard status == errSecItemNotFound else { return false }
        var entry = query
        entry[kSecValueData] = data
        entry[kSecAttrAccessible] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        return SecItemAdd(entry as CFDictionary, nil) == errSecSuccess
    }

    static func remove(service: String, account: String) {
        SecItemDelete(item(service, account) as CFDictionary)
    }
}
