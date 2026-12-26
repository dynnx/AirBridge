// Checks the app's cryptography against the numbers that the PC side made. On a Mac, in the repository:
//   swiftc ipad-app/AirBridge/Core/Crypto.swift ipad-app/Tests/VectorCheck/main.swift -o /tmp/vectorcheck
//   /tmp/vectorcheck docs/protocol-vectors.json
import Foundation

var failures = 0

func check(_ what: String, _ right: Bool) {
    print((right ? "ok      " : "FAILED  ") + what)
    if !right { failures += 1 }
}

func stop(_ why: String) -> Never {
    print(why)
    exit(2)
}

func bytes(_ values: [String: Any], _ name: String) -> Data {
    guard let text = values[name] as? String, text.utf8.count % 2 == 0 else { stop("no usable value: \(name)") }
    var data = Data()
    var at: String.Index = text.startIndex
    while at < text.endIndex {
        let next: String.Index = text.index(at, offsetBy: 2)
        guard let byte = UInt8(text[at..<next], radix: 16) else { stop("not hexadecimal: \(name)") }
        data.append(byte)
        at = next
    }
    return data
}

func section(_ values: [String: Any], _ name: String) -> [String: Any] {
    guard let found = values[name] as? [String: Any] else { stop("no section: \(name)") }
    return found
}

/// Each direction both ways: what the PC sealed must open, and sealing must give the same bytes.
func checkRecords(_ values: [String: Any], _ name: String, key: Data, _ title: String) {
    guard let records = values[name] as? [[String: Any]], !records.isEmpty else { stop("no records: \(name)") }
    var sealer = RecordCipher(key: key)
    var opener = RecordCipher(key: key)
    for (index, record) in records.enumerated() {
        let message: Data = bytes(record, "message")
        let sealed: Data = bytes(record, "record")
        check("\(title) \(name) \(index) seal", sealer.seal(message) == sealed)
        let opened: Data? = opener.open(length: Data(sealed.prefix(4)), body: Data(sealed.dropFirst(4)))
        check("\(title) \(name) \(index) open", opened == message)
    }
    check("\(title) \(name) large records only after a first one", opener.maxRecord == 16 << 20)
    var strict = RecordCipher(key: key)
    check("\(title) \(name) a stranger may send only a small one", strict.maxRecord == 64 << 10)
    var damaged: Data = bytes(records[0], "record")
    damaged[damaged.count - 1] ^= 1
    check("\(title) \(name) damaged is refused",
          strict.open(length: Data(damaged.prefix(4)), body: Data(damaged.dropFirst(4))) == nil)
}

let path: String = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "docs/protocol-vectors.json"
guard let file = FileManager.default.contents(atPath: path),
      let all = (try? JSONSerialization.jsonObject(with: file)) as? [String: Any] else { stop("cannot read \(path)") }

// Pairing with a code.
let pair: [String: Any] = section(all, "pairing")
let pairPCKey: Data = bytes(pair, "pc_public")
guard let pairKey = OneTimeKey(raw: bytes(pair, "app_private")), let code = pair["code"] as? String,
      let number = Int(code), let attempt = PairingHandshake(pcKey: pairPCKey, key: pairKey, number: number)
else { stop("unusable pairing values") }
check("pairing first bytes", Data("ABP2".utf8) + pairPCKey == bytes(pair, "pc_sends_first"))
check("pairing answer", Data([1]) + attempt.publicKey == bytes(pair, "app_answers"))
check("pairing shared", pairKey.agree(with: pairPCKey) == bytes(pair, "shared"))
check("pairing code", attempt.code == code)
guard let rounds = pair["rounds"] as? [[String: Any]] else { stop("no rounds") }
check("pairing has \(PairingHandshake.rounds) rounds", rounds.count == PairingHandshake.rounds)
guard let wrong = PairingHandshake(pcKey: pairPCKey, key: pairKey, number: number ^ 1) else { stop("unusable code") }
for (index, round) in rounds.enumerated() {
    let theirs: Data = bytes(round, "pc_commitment")
    let nonce: Data = bytes(round, "pc_nonce")
    check("round \(index) number and bit",
          (round["i"] as? Int) == index && (round["bit"] as? Int) == (number >> index) & 1)
    check("round \(index) PC accepted", attempt.accepts(theirs, round: index, nonce: nonce))
    check("round \(index) app commitment",
          attempt.commitment(round: index, nonce: bytes(round, "app_nonce")) == bytes(round, "app_commitment"))
    check("round \(index) other nonce refused", !attempt.accepts(theirs, round: index, nonce: Data(count: 32)))
    check("round \(index) other code", wrong.accepts(theirs, round: index, nonce: nonce) == (index != 0))
}
check("pairing secret", attempt.secret == bytes(pair, "secret"))
check("pairing key pc to app", attempt.keys.pcToApp == bytes(pair, "key_pc_to_app"))
check("pairing key app to pc", attempt.keys.appToPC == bytes(pair, "key_app_to_pc"))
checkRecords(pair, "records_pc_to_app", key: attempt.keys.pcToApp, "pairing")
checkRecords(pair, "records_app_to_pc", key: attempt.keys.appToPC, "pairing")
check("an all-zero key is refused", PairingHandshake(pcKey: Data(count: 32)) == nil)
if let small = PairingHandshake(pcKey: pairPCKey, key: pairKey, number: 42) {
    check("a small code has six digits", small.code == "000042")
} else {
    check("a small code has six digits", false)
}

// A paired PC, over Wi-Fi or the cable.
let wifi: [String: Any] = section(all, "wifi")
let wifiPCKey: Data = bytes(wifi, "pc_public")
guard let wifiKey = OneTimeKey(raw: bytes(wifi, "app_private")),
      let session = SessionHandshake(pcKey: wifiPCKey, secret: bytes(wifi, "secret"), key: wifiKey)
else { stop("unusable wifi values") }
check("wifi answer", Data([1]) + session.publicKey == bytes(wifi, "app_answers"))
check("wifi shared", wifiKey.agree(with: wifiPCKey) == bytes(wifi, "shared"))
check("wifi key pc to app", session.keys.pcToApp == bytes(wifi, "key_pc_to_app"))
check("wifi key app to pc", session.keys.appToPC == bytes(wifi, "key_app_to_pc"))
checkRecords(wifi, "records_pc_to_app", key: session.keys.pcToApp, "wifi")
checkRecords(wifi, "records_app_to_pc", key: session.keys.appToPC, "wifi")

print(failures == 0 ? "All right." : "\(failures) failed.")
exit(failures == 0 ? 0 : 1)
