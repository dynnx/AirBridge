import Foundation

/// The message numbers of docs/APP-PROTOCOL.md for the clipboard and files. Used only with a PC that says "share".
enum ShareType {
    static let offer: UInt8 = 48
    static let got: UInt8 = 49
    static let chunk: UInt8 = 50
    static let cancel: UInt8 = 51
    static let accepts: UInt8 = 52
    static let all: ClosedRange<UInt8> = 48...52
}

/// The clipboard and files between this iPad and one PC, for as long as one connection lasts.
///
/// Files that come in get a harmless new name in `folder`, never replace another and are never opened.
/// Everything happens on a queue of its own, because the queue of the picture must not wait for the disk.
/// Uses nothing of UIKit, so Tests/VectorCheck can run it on a Mac.
final class Sharing {
    enum Kind: String { case text, image, file }
    enum State: Equatable { case waiting, running, done, failed(Reason) }
    enum Reason: String {
        case cancelled, off, tooBig = "too_big", busy, noSpace = "no_space", failed
    }

    struct Item: Equatable, Identifiable {
        var id: UInt32
        var kind: Kind
        var name: String
        var outgoing: Bool
        var size: UInt64
        var done: UInt64 = 0
        var state: State = .waiting

        var isOver: Bool { state != .waiting && state != .running }
    }

    static let largest: [Kind: UInt64] = [.text: 1 << 20, .image: 32 << 20, .file: 4 << 30]
    static let piece = 32 << 10
    static let window: UInt64 = 4 * 32 << 10            // sent but not yet confirmed
    static let patience: TimeInterval = 60              // without any progress
    static let spare: Int64 = 256 << 20                 // stays free on the iPad
    static let remembered = 12
    private static let backlog = 64

    private final class Outgoing {
        let id: UInt32
        let kind: Kind
        let name: String
        var size: UInt64 = 0
        let source: Source
        var data = Data()                               // a clip, once it was made
        var accepted = false
        var sent: UInt64 = 0
        var got: UInt64 = 0
        var moved = Date()

        init(id: UInt32, kind: Kind, name: String, source: Source) {
            self.id = id
            self.kind = kind
            self.name = name
            self.source = source
        }
    }

    private final class Incoming {
        let id: UInt32
        let kind: Kind
        let name: String
        let size: UInt64
        var data = Data()                               // a clip
        var file: FileHandle?                           // a file
        var path: URL?
        var got: UInt64 = 0
        var moved = Date()

        init(id: UInt32, kind: Kind, name: String, size: UInt64) {
            self.id = id
            self.kind = kind
            self.name = name
            self.size = size
        }
    }

    enum Source {
        case clip(() -> Data?)                          // runs on the queue here, where making a PNG disturbs nobody
        case file(URL)                                  // a copy of our own, deleted when it is no longer needed
    }

    /// Type and payload of a message for the PC.
    private let send: (UInt8, Data) -> Void
    /// Something for this iPad's clipboard.
    private let clip: (Kind, Data) -> Void
    private let changed: ([Item]) -> Void
    private let folder: URL
    private let queue: DispatchQueue
    private let guardian = NSLock()
    private var waiting = 0

    // Everything below is only used on `queue`.
    private var on: Bool
    private var over = false
    private var nextID: UInt32 = 2                      // ours are even and only grow
    private var lastTheirs: UInt32 = 0
    private var line: [Outgoing] = []
    private var sending: [Bool: Outgoing] = [:]         // by "is a file": a clip does not wait for a large file
    private var reading: FileHandle?                    // of the file in `sending`
    private var receiving: [Bool: Incoming] = [:]
    private var items: [Item] = []
    private var toldAt = Date.distantPast
    private var tellsLater = false

    init(on: Bool, folder: URL, send: @escaping (UInt8, Data) -> Void, clip: @escaping (Kind, Data) -> Void,
         changed: @escaping ([Item]) -> Void) {
        self.on = on
        self.folder = folder
        self.send = send
        self.clip = clip
        self.changed = changed
        queue = DispatchQueue(label: "airbridge.share", qos: .utility)
        queue.async { [self] in self.sayAccepts() }
    }

    // MARK: called from any thread

    /// The switch in the app's settings.
    func allow(_ on: Bool) {
        queue.async { [self] in
            guard on != self.on, !self.over else { return }
            self.on = on
            self.sayAccepts()
            if !on { for theirs in Array(self.receiving.values) { self.drop(theirs, .off) } }
        }
    }

    /// False: the PC sends more than was agreed, and the connection should end.
    func received(_ type: UInt8, _ payload: Data) -> Bool {
        guardian.lock()
        defer { guardian.unlock() }
        guard waiting < Sharing.backlog else { return false }
        waiting += 1
        queue.async { [self] in
            self.guardian.lock()
            self.waiting -= 1
            self.guardian.unlock()
            if !self.over { self.handle(type, payload) }
        }
        return true
    }

    func offer(_ kind: Kind, name: String, _ source: Source) {
        queue.async { [self] in
            let new = Outgoing(id: self.nextID, kind: kind, name: name, source: source)
            guard !self.over else { return self.deleteCopy(new) }
            if kind != .file {                          // the newest copy is the one that counts
                for old in self.line where old.kind != .file { self.finish(old, .failed(.cancelled)) }
                if let old = self.sending[false] { self.stop(old, .cancelled) }
            }
            self.nextID += 2
            self.line.append(new)
            self.items.append(Item(id: new.id, kind: kind, name: name, outgoing: true, size: 0))
            self.sendNext()
            self.tell(now: true)
        }
    }

    func cancel(_ id: UInt32) {
        queue.async { [self] in
            if let ours = self.sending.values.first(where: { $0.id == id }) {
                self.stop(ours, .cancelled)
            } else if let ours = self.line.first(where: { $0.id == id }) {
                self.finish(ours, .failed(.cancelled))
            } else if let theirs = self.receiving.values.first(where: { $0.id == id }) {
                self.drop(theirs, .cancelled)
            }
            self.sendNext()
        }
    }

    /// Takes the finished ones off the list.
    func clear() {
        queue.async { [self] in
            self.items.removeAll { $0.isOver }
            self.tell(now: true)
        }
    }

    /// Once a second.
    func tick() {
        queue.async { [self] in
            let limit = Date().addingTimeInterval(-Sharing.patience)
            for ours in Array(self.sending.values) where ours.moved < limit { self.stop(ours, .failed) }
            for theirs in Array(self.receiving.values) where theirs.moved < limit { self.drop(theirs, .failed) }
            self.sendNext()
        }
    }

    /// The connection is over, and what was under way with it.
    func close() {
        queue.async { [self] in
            guard !self.over else { return }
            for ours in self.line + Array(self.sending.values) { self.finish(ours, .failed(.failed)) }
            for theirs in Array(self.receiving.values) { self.drop(theirs, .failed) }
            self.tell(now: true)
            self.over = true
        }
    }

    /// Waits until everything asked for so far was done (for the tests).
    func settle() { queue.sync {} }

    // MARK: to the PC

    private func sayAccepts() {
        send(ShareType.accepts, Sharing.json(["on": on]))
    }

    private func sendNext() {
        for isFile in [false, true] {
            while sending[isFile] == nil, let next = line.first(where: { ($0.kind == .file) == isFile }) {
                line.removeAll { $0 === next }
                guard let size = length(of: next) else {
                    finish(next, .failed(.failed))
                    continue
                }
                guard size <= Sharing.largest[next.kind] ?? 0, isFile || size > 0 else {
                    finish(next, .failed(.tooBig))
                    continue
                }
                next.size = size
                next.moved = Date()
                sending[isFile] = next
                change(next.id) {
                    $0.size = size
                    $0.state = .running
                }
                send(ShareType.offer, Sharing.json(["id": next.id, "kind": next.kind.rawValue, "size": size,
                                                    "name": next.name]))
            }
        }
    }

    private func length(of ours: Outgoing) -> UInt64? {
        switch ours.source {
        case .clip(let make):
            guard let data = make() else { return nil }
            ours.data = data
            return UInt64(data.count)
        case .file(let url):
            guard let handle = try? FileHandle(forReadingFrom: url), let end = try? handle.seekToEnd(),
                  (try? handle.seek(toOffset: 0)) != nil else { return nil }
            reading = handle
            return end
        }
    }

    private func confirmed(_ ours: Outgoing, _ bytes: UInt64) {
        guard bytes <= ours.sent, bytes >= ours.got else { return stop(ours, .failed) }
        ours.accepted = true
        ours.got = bytes
        ours.moved = Date()
        if bytes == ours.size { return finish(ours, .done) }
        change(ours.id) { $0.done = bytes }
        while ours.sent < ours.size, ours.sent - ours.got < Sharing.window {
            let count = Int(min(UInt64(Sharing.piece), ours.size - ours.sent))
            guard let part = read(ours, count), part.count == count else { return stop(ours, .failed) }
            send(ShareType.chunk, Data(littleEndian: ours.id) + part)
            ours.sent += UInt64(count)
        }
        tell()
    }

    private func read(_ ours: Outgoing, _ count: Int) -> Data? {
        if ours.kind != .file { return ours.data.subdata(in: Int(ours.sent)..<Int(ours.sent) + count) }
        return try? reading?.read(upToCount: count)
    }

    private func stop(_ ours: Outgoing, _ reason: Reason) {
        send(ShareType.cancel, Sharing.json(["id": ours.id, "reason": reason.rawValue]))
        finish(ours, .failed(reason))
    }

    private func finish(_ ours: Outgoing, _ state: State) {
        line.removeAll { $0 === ours }
        let isFile = ours.kind == .file
        if sending[isFile] === ours { sending[isFile] = nil }
        if isFile && sending[true] == nil {
            try? reading?.close()
            reading = nil
        }
        deleteCopy(ours)
        change(ours.id) {
            $0.state = state
            if state == .done { $0.done = $0.size }
        }
        sendNext()
        tell(now: true)
    }

    private func deleteCopy(_ ours: Outgoing) {
        if case .file(let url) = ours.source { try? FileManager.default.removeItem(at: url) }
    }

    // MARK: from the PC

    private func handle(_ type: UInt8, _ payload: Data) {
        switch type {
        case ShareType.offer: offered(Sharing.values(payload))
        case ShareType.got:
            guard payload.count == 12 else { return }
            let id = UInt32(payload.integer(at: 0, bytes: 4))
            if let ours = sending.values.first(where: { $0.id == id }) {
                confirmed(ours, payload.integer(at: 4, bytes: 8))
            }
        case ShareType.chunk:
            guard payload.count > 4 else { return }
            let id = UInt32(payload.integer(at: 0, bytes: 4))
            if let theirs = receiving.values.first(where: { $0.id == id }) { store(payload.dropFirst(4), of: theirs) }
        case ShareType.cancel:
            let values = Sharing.values(payload)
            guard let id = Sharing.number(values["id"]) else { return }
            let reason = (values["reason"] as? String).flatMap(Reason.init(rawValue:)) ?? .failed
            if let ours = sending.values.first(where: { UInt64($0.id) == id }) {
                finish(ours, .failed(reason))
            } else if let theirs = receiving.values.first(where: { UInt64($0.id) == id }) {
                drop(theirs, reason, say: false)
            }
        default: break
        }
    }

    private func offered(_ offer: [String: Any]) {
        guard let number = Sharing.number(offer["id"]), number <= UInt64(UInt32.max), number % 2 == 1,
              number > UInt64(lastTheirs), let size = Sharing.number(offer["size"]),
              let kind = (offer["kind"] as? String).flatMap(Kind.init(rawValue:)) else { return }
        let id = UInt32(number)
        lastTheirs = id
        let isFile = kind == .file
        let new = Incoming(id: id, kind: kind, name: Sharing.safeName(offer["name"] as? String ?? ""), size: size)
        func refuse(_ reason: Reason) {
            send(ShareType.cancel, Sharing.json(["id": id, "reason": reason.rawValue]))
        }
        guard on else { return refuse(.off) }
        guard size <= Sharing.largest[kind] ?? 0, isFile || size > 0 else { return refuse(.tooBig) }
        guard receiving[isFile] == nil else { return refuse(.busy) }
        if isFile {
            do {
                try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
                let space = try folder.resourceValues(forKeys: [.volumeAvailableCapacityKey]).volumeAvailableCapacity
                guard Int64(space ?? 0) > Int64(size) + Sharing.spare else { return refuse(.noSpace) }
                let path = FileManager.default.temporaryDirectory
                    .appendingPathComponent("airbridge-\(UUID().uuidString).part")
                guard FileManager.default.createFile(atPath: path.path, contents: nil) else { return refuse(.failed) }
                new.path = path
                new.file = try FileHandle(forWritingTo: path)
            } catch {
                if let path = new.path { try? FileManager.default.removeItem(at: path) }
                return refuse(.failed)
            }
        }
        receiving[isFile] = new
        items.append(Item(id: id, kind: kind, name: isFile ? new.name : "", outgoing: false, size: size,
                          state: .running))
        if size == 0 { return complete(new) }
        got(new)
        tell(now: true)
    }

    private func store(_ part: Data, of theirs: Incoming) {
        guard theirs.got + UInt64(part.count) <= theirs.size, part.count <= Sharing.piece else {
            return drop(theirs, .failed)
        }
        if let file = theirs.file {
            do { try file.write(contentsOf: part) } catch { return drop(theirs, .noSpace) }
        } else {
            theirs.data.append(part)
        }
        theirs.got += UInt64(part.count)
        theirs.moved = Date()
        if theirs.got == theirs.size { return complete(theirs) }
        got(theirs)
        change(theirs.id) { $0.done = theirs.got }
        tell()
    }

    /// The whole size is confirmed only once it is safe here.
    private func complete(_ theirs: Incoming) {
        if let path = theirs.path {
            do {
                try theirs.file?.close()
                theirs.file = nil
                let place = try Sharing.place(path, in: folder, as: theirs.name)
                change(theirs.id) { $0.name = place.lastPathComponent }
            } catch {
                return drop(theirs, .failed)
            }
        } else {
            guard Sharing.isUsable(theirs.data, theirs.kind) else { return drop(theirs, .failed) }
            clip(theirs.kind, theirs.data)
        }
        receiving[theirs.kind == .file] = nil
        got(theirs)
        change(theirs.id) {
            $0.done = theirs.size
            $0.state = .done
        }
        tell(now: true)
    }

    private func got(_ theirs: Incoming) {
        send(ShareType.got, Data(littleEndian: theirs.id) + Data(littleEndian: theirs.got))
    }

    private func drop(_ theirs: Incoming, _ reason: Reason, say: Bool = true) {
        if say { send(ShareType.cancel, Sharing.json(["id": theirs.id, "reason": reason.rawValue])) }
        receiving[theirs.kind == .file] = nil
        try? theirs.file?.close()
        if let path = theirs.path { try? FileManager.default.removeItem(at: path) }
        change(theirs.id) { $0.state = .failed(reason) }
        tell(now: true)
    }

    // MARK: what the person sees

    private func change(_ id: UInt32, _ how: (inout Item) -> Void) {
        if let index = items.firstIndex(where: { $0.id == id }) { how(&items[index]) }
    }

    private func tell(now: Bool = false) {
        guard now || Date().timeIntervalSince(toldAt) > 0.2 else {
            guard !tellsLater else { return }
            tellsLater = true
            return queue.asyncAfter(deadline: .now() + 0.2) { [weak self] in
                self?.tellsLater = false
                self?.tell(now: true)
            }
        }
        while let old = items.firstIndex(where: { $0.isOver }), items.filter({ $0.isOver }).count > Sharing.remembered {
            items.remove(at: old)
        }
        toldAt = Date()
        if !over { changed(items) }
    }

    // MARK: small helpers

    private static func json(_ values: [String: Any]) -> Data {
        (try? JSONSerialization.data(withJSONObject: values)) ?? Data("{}".utf8)
    }

    private static func values(_ payload: Data) -> [String: Any] {
        ((try? JSONSerialization.jsonObject(with: payload)) as? [String: Any]) ?? [:]
    }

    /// A whole number of zero or more; true and 1.5 are none.
    private static func number(_ value: Any?) -> UInt64? {
        guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
              !CFNumberIsFloatType(number), number.int64Value >= 0 else { return nil }
        return UInt64(number.int64Value)
    }

    static func isUsable(_ data: Data, _ kind: Kind) -> Bool {
        kind == .text ? String(data: data, encoding: .utf8) != nil : data.starts(with: [0x89, 0x50, 0x4E, 0x47])
    }

    private static let reserved = try? NSRegularExpression(
        pattern: "^(con|prn|aux|nul|conin\\$|conout\\$|clock\\$|com[0-9¹²³]|lpt[0-9¹²³])$", options: .caseInsensitive)
    private static let active = [".lnk", ".url", ".scf", ".library-ms", ".search-ms", ".searchconnector-ms", ".theme",
                                 ".themepack", ".pif", ".website"]

    /// The same rules as on the PC (share.py), so that a file can go there and back again.
    static func safeName(_ given: String) -> String {
        // By scalar: a "/" with something invisible after it is another Character, and would get through as a "/".
        let last = given.unicodeScalars.split(omittingEmptySubsequences: false) { $0 == "/" || $0 == "\\" }.last
        var clean = String.UnicodeScalarView()
        for scalar in last ?? "".unicodeScalars[...] {
            switch scalar {
            case "\t", "\r", "\n": clean.append(" ")
            case "<", ">", ":", "\"", "|", "?", "*": clean.append("_")
            default:
                switch scalar.properties.generalCategory {
                case .control, .format, .surrogate, .privateUse, .unassigned: break
                default: clean.append(scalar)
                }
            }
        }
        let ends = CharacterSet(charactersIn: " .")
        let words = String(clean).split(whereSeparator: { $0.isWhitespace }).joined(separator: " ")
        var stem = words.trimmingCharacters(in: ends)
        var ending = ""
        if let dot = stem.lastIndex(of: "."), dot != stem.startIndex, stem[dot...].unicodeScalars.count <= 17 {
            ending = String(stem[dot...])
            stem = String(stem[..<dot])
        }
        while stem.unicodeScalars.count + ending.unicodeScalars.count > 120 || (stem + ending).utf8.count > 200 {
            stem.unicodeScalars.removeLast()
        }
        while stem.hasSuffix(" ") || stem.hasSuffix(".") { stem.removeLast() }
        var name = stem + ending
        let first = String(name.prefix(while: { $0 != "." })).trimmingCharacters(in: .whitespaces)
        if reserved?.firstMatch(in: first, range: NSRange(first.startIndex..., in: first)) != nil { name = "_" + name }
        let small = name.lowercased()
        if active.contains(where: { small.hasSuffix($0) }) || ["desktop.ini", "autorun.inf"].contains(small) {
            name += ".txt"
        }
        return name.isEmpty ? "file" : name
    }

    /// Gives a finished file its name, with a number if there is one already. Nothing is ever replaced.
    static func place(_ file: URL, in folder: URL, as name: String) throws -> URL {
        // Whatever the name was made of: a file never lands anywhere else.
        guard !name.unicodeScalars.contains("/"), name != "..", name != "." else { throw CocoaError(.fileWriteInvalidFileName) }
        var stem = name
        var ending = ""
        if let dot = name.lastIndex(of: "."), dot != name.startIndex {
            ending = String(name[dot...])
            stem = String(name[..<dot])
        }
        for number in 1..<10_000 {
            let place = folder.appendingPathComponent(number == 1 ? name : "\(stem) (\(number))\(ending)")
            guard !FileManager.default.fileExists(atPath: place.path) else { continue }
            do {
                try FileManager.default.moveItem(at: file, to: place)       // refuses if there is one after all
                return place
            } catch CocoaError.fileWriteFileExists {
                continue
            }
        }
        throw CocoaError(.fileWriteFileExists)
    }
}
