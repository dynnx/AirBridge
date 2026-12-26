import CryptoKit
import Foundation

// The key agreements and the record encryption of docs/APP-PROTOCOL.md. Only Foundation and CryptoKit
// here: ipad-app/Tests/VectorCheck compiles this file on a Mac and checks it against the PC's numbers.

/// The two keys of a connection.
struct SessionKeys {
    let pcToApp: Data
    let appToPC: Data
}

enum Handshake {
    static func derive(_ secret: Data, salt: Data, info: String, count: Int = 32) -> Data {
        let key: SymmetricKey = HKDF<SHA256>.deriveKey(inputKeyMaterial: SymmetricKey(data: secret), salt: salt,
                                                       info: Data(info.utf8), outputByteCount: count)
        return key.withUnsafeBytes { (bytes: UnsafeRawBufferPointer) -> Data in Data(bytes) }
    }

    static func random(_ count: Int) -> Data {
        var generator = SystemRandomNumberGenerator()
        var bytes: [UInt8] = []
        bytes.reserveCapacity(count)
        for _ in 0..<count { bytes.append(UInt8.random(in: UInt8.min...UInt8.max, using: &generator)) }
        return Data(bytes)
    }
}

/// An X25519 key pair that is used for one connection only.
struct OneTimeKey {
    private let key: Curve25519.KeyAgreement.PrivateKey

    init() { key = Curve25519.KeyAgreement.PrivateKey() }

    /// Only for the test.
    init?(raw: Data) {
        guard let made = try? Curve25519.KeyAgreement.PrivateKey(rawRepresentation: raw) else { return nil }
        key = made
    }

    var publicKey: Data { key.publicKey.rawRepresentation }

    /// What both sides can work out, or nil if the other key is unusable.
    func agree(with other: Data) -> Data? {
        guard other.count == 32, let theirs = try? Curve25519.KeyAgreement.PublicKey(rawRepresentation: other),
              let agreed = try? key.sharedSecretFromKeyAgreement(with: theirs) else { return nil }
        let shared: Data = agreed.withUnsafeBytes { (bytes: UnsafeRawBufferPointer) -> Data in Data(bytes) }
        return shared.contains(where: { $0 != 0 }) ? shared : nil
    }
}

/// "ABW2": a PC that is already paired. New keys each time, so that a secret that leaks later opens nothing old.
struct SessionHandshake {
    let publicKey: Data
    let keys: SessionKeys

    init?(pcKey: Data, secret: Data, key: OneTimeKey = OneTimeKey()) {
        guard let shared = key.agree(with: pcKey) else { return nil }
        publicKey = key.publicKey
        var material = Data()
        material.append(shared)
        material.append(secret)
        var salt = Data()
        salt.append(pcKey)
        salt.append(key.publicKey)
        keys = SessionKeys(pcToApp: Handshake.derive(material, salt: salt, info: "airbridge 2 pc to app"),
                           appToPC: Handshake.derive(material, salt: salt, info: "airbridge 2 app to pc"))
    }
}

/// "ABP2": pairing with a code that this iPad invents. The app's side of one attempt.
///
/// In 20 rounds, one for each bit of the code, both sides commit to the bit and then open the commitment.
/// Whoever does not know the code is found out before learning anything about the bits that are left.
struct PairingHandshake {
    static let rounds = 20

    let publicKey: Data
    let code: String                                // six digits
    let secret: Data
    let keys: SessionKeys
    private let pcKey: Data
    private let number: Int

    /// `key` and `number` are given only by the test.
    init?(pcKey: Data, key: OneTimeKey = OneTimeKey(), number: Int? = nil) {
        guard let shared = key.agree(with: pcKey) else { return nil }
        var generator = SystemRandomNumberGenerator()
        let chosen: Int = number ?? Int.random(in: 0...999_999, using: &generator)
        let digits = String(chosen)
        guard chosen >= 0, digits.count <= 6 else { return nil }
        self.number = chosen
        self.pcKey = pcKey
        publicKey = key.publicKey
        code = String(repeating: "0", count: 6 - digits.count) + digits
        var transcript = Data("ABP2".utf8)
        transcript.append(pcKey)
        transcript.append(key.publicKey)
        let salt = Data(SHA256.hash(data: transcript))
        secret = Handshake.derive(shared, salt: salt, info: "airbridge 2 pair secret")
        keys = SessionKeys(pcToApp: Handshake.derive(shared, salt: salt, info: "airbridge 2 pair pc to app"),
                           appToPC: Handshake.derive(shared, salt: salt, info: "airbridge 2 pair app to pc"))
    }

    /// The app's commitment for a round (0...19); `nonce` opens it.
    func commitment(round: Int, nonce: Data) -> Data {
        return Data(HMAC<SHA256>.authenticationCode(for: statement("ABP2 app", round),
                                                    using: SymmetricKey(data: nonce)))
    }

    /// Whether the PC committed to the right bit. Takes the same time however wrong it is.
    func accepts(_ commitment: Data, round: Int, nonce: Data) -> Bool {
        return HMAC<SHA256>.isValidAuthenticationCode(commitment, authenticating: statement("ABP2 pc", round),
                                                      using: SymmetricKey(data: nonce))
    }

    private func statement(_ side: String, _ round: Int) -> Data {
        var data = Data(side.utf8)
        data.append(pcKey)
        data.append(publicKey)
        data.append(UInt8(round))
        data.append(UInt8((number >> round) & 1))
        return data
    }
}

/// Encrypts or opens the records of one direction; the record counter is the nonce.
struct RecordCipher {
    static let tagSize = 16
    private let key: SymmetricKey
    private var counter: UInt64 = 0

    init(key: Data) {
        self.key = SymmetricKey(data: key)
    }

    /// The largest record to take next. Whoever has not yet proved that they know the secret could else make
    /// the iPad hold 16 MB for them, on each connection.
    var maxRecord: Int { counter == 0 ? 64 << 10 : 16 << 20 }

    /// The whole record, with its length in front.
    mutating func seal(_ message: Data) -> Data? {
        var record = Data(littleEndian: UInt32(message.count + RecordCipher.tagSize))
        guard let nonce = nextNonce(),
              let box = try? ChaChaPoly.seal(message, using: key, nonce: nonce, authenticating: record)
        else { return nil }
        record.append(box.ciphertext)
        record.append(box.tag)
        return record
    }

    /// `length` is the four bytes that came in front of `body`.
    mutating func open(length: Data, body: Data) -> Data? {
        guard body.count >= RecordCipher.tagSize, let nonce = nextNonce(),
              let box = try? ChaChaPoly.SealedBox(nonce: nonce,
                                                  ciphertext: body.dropLast(RecordCipher.tagSize),
                                                  tag: body.suffix(RecordCipher.tagSize)),
              let message = try? ChaChaPoly.open(box, using: key, authenticating: length)
        else { return nil }
        return message
    }

    private mutating func nextNonce() -> ChaChaPoly.Nonce? {
        var bytes = Data(count: 4)
        bytes.append(Data(littleEndian: counter))
        counter += 1
        return try? ChaChaPoly.Nonce(data: bytes)
    }
}

extension Data {
    init<T: FixedWidthInteger>(littleEndian value: T) {
        self = Swift.withUnsafeBytes(of: value.littleEndian) { (bytes: UnsafeRawBufferPointer) -> Data in
            Data(bytes)
        }
    }

    /// Little-endian integer `offset` bytes after the start.
    func integer(at offset: Int, bytes: Int) -> UInt64 {
        var value: UInt64 = 0
        for index in 0..<bytes { value |= UInt64(self[startIndex + offset + index]) << UInt64(8 * index) }
        return value
    }
}
