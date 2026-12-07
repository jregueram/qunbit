import Foundation
import Security

struct Installation: Codable {
    enum Phase: String, Codable { case active, enrolling, revoking }
    var phase: Phase
    let credential: String
    var device: String? = nil

    static func new() throws -> Installation {
        var bytes = [UInt8](repeating: 0, count: 32)
        let status = bytes.withUnsafeMutableBytes { buffer in
            SecRandomCopyBytes(kSecRandomDefault, buffer.count, buffer.baseAddress!)
        }
        guard status == errSecSuccess else { throw ClientError.vault }
        return Installation(phase: .enrolling, credential: bytes.map { String(format: "%02x", $0) }.joined())
    }
}

enum DeviceVault {
    // Keep the legacy Keychain record intact, but never send its secret
    // to a newly configured host. Enrollment requires fresh consent.
    private static var key: [String: Any]? {
        guard let host = Portal.origin?.host else { return nil }
        return [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: "ch.qunbit.contribution",
                kSecAttrAccount as String: "installation@" + host]
    }
    static func read() throws -> Installation? {
        guard var query = key else { return nil }
        query[kSecReturnData as String] = true
        var item: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &item)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess, let data = item as? Data else { throw ClientError.vault }
        return try JSONDecoder().decode(Installation.self, from: data)
    }
    static func write(_ item: Installation) throws {
        guard let key = key else { throw ClientError.vault }
        let data = try JSONEncoder().encode(item)
        let update = [kSecValueData as String: data]
        let status = SecItemUpdate(key as CFDictionary, update as CFDictionary)
        if status == errSecItemNotFound {
            var fields = key
            fields[kSecValueData as String] = data
            fields[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
            guard SecItemAdd(fields as CFDictionary, nil) == errSecSuccess else { throw ClientError.vault }
        } else if status != errSecSuccess { throw ClientError.vault }
    }
    static func clear() throws {
        guard let key = key else { throw ClientError.vault }
        let status = SecItemDelete(key as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else { throw ClientError.vault }
    }
}
