// Checks the app's cryptography against the numbers that the PC side made. On a Mac, in the repository:
//   swiftc ipad-app/AirBridge/Core/{Crypto,Sharing}.swift ipad-app/Tests/VectorCheck/main.swift -o /tmp/vectorcheck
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

// The clipboard and files.
let shared: [String: Any] = section(all, "sharing")
for name in shared["names"] as? [[String: String]] ?? [] {
    check("name \(name["to"] ?? "?")", Sharing.safeName(name["from"] ?? "") == name["to"])
}

/// A PC on the other side, by hand.
final class Desk {
    let folder: URL
    var sent: [(type: UInt8, payload: Data)] = []
    var clips: [Data] = []
    var items: [Sharing.Item] = []
    private(set) var sharing: Sharing!

    init(on: Bool = true) {
        folder = FileManager.default.temporaryDirectory.appendingPathComponent("vectorcheck-\(UUID().uuidString)")
        sharing = Sharing(on: on, folder: folder, send: { [weak self] in self?.sent.append(($0, $1)) },
                          clip: { [weak self] in self?.clips.append($1) },
                          changed: { [weak self] in self?.items = $0 })
        sharing.settle()
    }

    deinit { try? FileManager.default.removeItem(at: folder) }

    func say(_ type: UInt8, _ payload: Data) {
        _ = sharing.received(type, payload)
        sharing.settle()
    }

    func offer(_ id: Int, _ kind: String, _ size: Int, _ name: String = "") {
        let values: [String: Any] = ["id": id, "kind": kind, "size": size, "name": name]
        say(ShareType.offer, (try? JSONSerialization.data(withJSONObject: values)) ?? Data())
    }

    func got(_ id: UInt32, _ bytes: Int) {
        say(ShareType.got, Data(littleEndian: id) + Data(littleEndian: UInt64(bytes)))
    }

    func give(_ id: UInt32, _ data: Data) {
        for start in stride(from: 0, to: data.count, by: Sharing.piece) {
            say(ShareType.chunk, Data(littleEndian: id) + data[start..<min(start + Sharing.piece, data.count)])
        }
    }

    /// What was sent since the last look.
    func take() -> [(type: UInt8, payload: Data)] {
        sharing.settle()
        defer { sent = [] }
        return sent
    }

    var names: [String] { ((try? FileManager.default.contentsOfDirectory(atPath: folder.path)) ?? []).sorted() }

    func copy(_ data: Data) -> URL {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try? data.write(to: url)
        return url
    }
}

func reason(_ message: (type: UInt8, payload: Data)?) -> String? {
    guard let message = message, message.type == ShareType.cancel else { return nil }
    return ((try? JSONSerialization.jsonObject(with: message.payload)) as? [String: Any])?["reason"] as? String
}

let big = Data((0..<300_000).map { UInt8(truncatingIfNeeded: $0 &* 31) })
do {
    let desk = Desk()
    check("says that it takes things", desk.take().map { $0.type } == [ShareType.accepts])
    desk.offer(1, "file", big.count, "../Plan.pdf")
    check("accepted", desk.take().first?.payload == Data(littleEndian: UInt32(1)) + Data(littleEndian: UInt64(0)))
    desk.give(1, big)
    check("confirmed", desk.take().last?.payload == Data(littleEndian: UInt32(1))
        + Data(littleEndian: UInt64(big.count)))
    desk.offer(3, "file", 5, "Plan.pdf")
    desk.give(3, Data("other".utf8))
    desk.offer(5, "file", 0, "empty")
    check("nothing is replaced", desk.names == ["Plan (2).pdf", "Plan.pdf", "empty"])
    check("the same bytes", (try? Data(contentsOf: desk.folder.appendingPathComponent("Plan.pdf"))) == big)
    desk.offer(7, "text", 5)
    desk.give(7, Data("hello".utf8))
    desk.offer(9, "text", 2)
    desk.give(9, Data([0xFF, 0xFE]))
    desk.offer(11, "image", 3)
    desk.give(11, Data("GIF".utf8))
    check("only text and PNG reach the clipboard", desk.clips == [Data("hello".utf8)])
    _ = desk.take()
    desk.offer(11, "text", 1)
    desk.offer(12, "text", 1)
    desk.say(ShareType.offer, Data("[]".utf8))
    desk.say(ShareType.got, Data([1]))
    desk.give(99, Data([1]))
    check("nonsense is not answered", desk.take().isEmpty)
    desk.offer(13, "file", Int(5) << 30, "x")
    check("too large", reason(desk.take().last) == "too_big")
    desk.offer(15, "file", 10, "x")
    desk.offer(17, "file", 10, "y")
    check("one at a time", reason(desk.take().last) == "busy")
    desk.give(15, Data(count: 11))
    check("more than it said", reason(desk.take().last) == "failed")
    desk.offer(19, "file", 10, "x")
    desk.sharing.allow(false)
    check("switched off in the middle", reason(desk.take().dropLast(0).last) == "off")
    desk.offer(21, "text", 1)
    check("switched off", reason(desk.take().last) == "off")
    check("nothing is left behind", desk.names.count == 3)
}
do {
    let desk = Desk()
    let copy = desk.copy(big)
    _ = desk.take()
    desk.sharing.offer(.file, name: "a.bin", .file(copy))
    desk.sharing.offer(.file, name: "b.bin", .file(desk.copy(Data())))
    check("one file is offered", desk.take().map { $0.type } == [ShareType.offer])
    desk.got(2, 0)
    var pieces = desk.take()
    check("no more than agreed", pieces.count == 4)
    var all = Data()
    while !pieces.isEmpty && pieces[0].type == ShareType.chunk {
        for part in pieces { all.append(part.payload.dropFirst(4)) }
        desk.got(2, all.count)
        pieces = desk.take()
    }
    check("the whole file", all == big)
    check("the next is offered", pieces.map { $0.type } == [ShareType.offer])
    check("the copy is gone", !FileManager.default.fileExists(atPath: copy.path))
    desk.got(4, 0)
    check("an empty one", desk.items.map { $0.state } == [.done, .done])
    desk.sharing.offer(.text, name: "", .clip { Data("old".utf8) })
    desk.sharing.offer(.text, name: "", .clip { Data("new".utf8) })
    check("the newer copy", desk.take().map { $0.type } == [ShareType.offer, ShareType.cancel, ShareType.offer])
    desk.got(8, 99)
    check("a wrong number", reason(desk.take().last) == "failed")
    desk.sharing.offer(.text, name: "", .clip { Data(count: 2 << 20) })
    check("too large to send", desk.take().isEmpty)
    let last = desk.copy(big)
    desk.sharing.offer(.file, name: "c", .file(last))
    _ = desk.take()
    desk.offer(1, "file", 10, "half")
    desk.sharing.close()
    desk.sharing.settle()
    check("a broken connection", desk.items.filter { !$0.isOver }.isEmpty && desk.names.isEmpty
        && !FileManager.default.fileExists(atPath: last.path))
}

print(failures == 0 ? "All right." : "\(failures) failed.")
exit(failures == 0 ? 0 : 1)
