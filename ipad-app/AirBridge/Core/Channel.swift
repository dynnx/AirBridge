import Foundation
import Network

/// One connection from a PC: encrypted, except for pairing over the USB cable.
///
/// Reads the opening bytes, agrees on the keys and then delivers messages one by one. Whether a PC is
/// let in is decided by the closures, which are given before `start`. Everything happens on `queue`.
final class Channel {
    enum Kind {
        case known(pcID: String)                    // paired before; over Wi-Fi or the cable
        case cablePairing                           // plain, and good for nothing else
        case codePairing(secret: Data)              // Wi-Fi; the PC has proved that it knows the code
    }

    let isCable: Bool
    /// Where the connection comes from, to count how many there are.
    let address: String
    /// The PC has begun to prove that it knows the code.
    private(set) var triedCode: Bool = false
    /// Between showing the code and the end of the proof the PC is silent: somebody is typing there.
    private(set) var waitsForCode: Bool = false
    /// The secret of a PC, or nil if it is not known.
    var secretFor: ((String) -> Data?)?
    /// Whether the pairing screen is open and free.
    var mayPair: (() -> Bool)?
    /// Whether a code was already on the screen for an earlier attempt.
    var isUsed: ((String) -> Bool)?
    /// The code to show for this attempt.
    var onCode: ((String) -> Void)?
    /// The keys are agreed; messages follow.
    var onReady: ((Kind) -> Void)?
    var onMessage: ((Message) -> Void)?
    /// The connection is over; called once.
    var onEnd: (() -> Void)?
    /// A PC with an AirBridge from before version 2 came in.
    var onOldPC: (() -> Void)?

    private(set) var lastSent: UInt64 = DispatchTime.now().uptimeNanoseconds
    private(set) var lastReceived: UInt64 = DispatchTime.now().uptimeNanoseconds

    private static let maxPlain = 64 << 10           // pairing over the cable needs only small messages

    private let connection: NWConnection
    private var sealer: RecordCipher?
    private var opener: RecordCipher?
    private var plain: Bool = false
    private var ended: Bool = false

    init(_ connection: NWConnection, isCable: Bool) {
        self.connection = connection
        self.isCable = isCable
        var from = ""
        if case .hostPort(let host, _) = connection.endpoint { from = String(describing: host) }
        address = String(from.prefix(while: { $0 != "%" }))         // without the interface
    }

    func start(on queue: DispatchQueue) {
        connection.stateUpdateHandler = { [weak self] (state: NWConnection.State) in
            guard let self = self else { return }
            switch state {
            case .failed, .cancelled: self.end()
            default: break
            }
        }
        connection.start(queue: queue)
        read(4) { [weak self] magic in self?.open(magic) }
    }

    func end() {
        guard !ended else { return }
        ended = true
        connection.stateUpdateHandler = nil
        connection.cancel()
        finish()
    }

    /// Lets what was already sent reach the PC first.
    func endAfterSending(_ last: Data? = nil) {
        guard !ended else { return }
        ended = true
        connection.stateUpdateHandler = nil
        let connection: NWConnection = self.connection
        connection.send(content: last, contentContext: .finalMessage, isComplete: true,
                        completion: .contentProcessed { _ in connection.cancel() })
        finish()
    }

    private func finish() {
        let handler = onEnd
        onEnd = nil
        onReady = nil
        onCode = nil
        isUsed = nil
        onMessage = nil
        onOldPC = nil
        secretFor = nil
        mayPair = nil
        handler?()
    }

    // MARK: opening

    private func open(_ magic: Data) {
        if magic == Data("ABW2".utf8) {
            read(16 + 32) { [weak self] hello in self?.openKnown(hello) }
        } else if magic == Data("ABC2".utf8) && isCable {
            plain = true
            begin(.cablePairing)
        } else if magic == Data("ABP2".utf8) && !isCable {
            read(32) { [weak self] pcKey in self?.openPairing(pcKey) }
        } else {
            if isCable { onOldPC?() }
            end()
        }
    }

    private func openKnown(_ hello: Data) {
        let pcID: String = hello.prefix(16).map { String(format: "%02x", $0) }.joined()
        guard let secret = secretFor?(pcID) else { return endAfterSending(Data([0])) }
        guard let agreed = SessionHandshake(pcKey: Data(hello.suffix(32)), secret: secret) else { return end() }
        write(Data([1]) + agreed.publicKey)
        use(agreed.keys)
        begin(.known(pcID: pcID))
    }

    private func openPairing(_ pcKey: Data) {
        guard mayPair?() == true else { return endAfterSending(Data([0])) }
        guard var attempt = PairingHandshake(pcKey: pcKey) else { return end() }
        while isUsed?(attempt.code) == true {
            guard let another = PairingHandshake(pcKey: pcKey) else { return end() }
            attempt = another
        }
        waitsForCode = true
        onCode?(attempt.code)
        write(Data([1]) + attempt.publicKey)
        prove(attempt, round: 0)
    }

    /// One bit of the code: both commit, the PC opens first, and we open only if it was right.
    private func prove(_ attempt: PairingHandshake, round: Int) {
        guard round < PairingHandshake.rounds else {
            waitsForCode = false
            use(attempt.keys)
            return begin(.codePairing(secret: attempt.secret))
        }
        read(32) { [weak self] theirs in
            guard let self = self else { return }
            self.triedCode = true
            let nonce: Data = Handshake.random(32)
            self.write(attempt.commitment(round: round, nonce: nonce))
            self.read(32) { [weak self] opened in
                guard let self = self else { return }
                guard attempt.accepts(theirs, round: round, nonce: opened) else { return self.end() }
                self.write(nonce)
                self.prove(attempt, round: round + 1)
            }
        }
    }

    private func use(_ keys: SessionKeys) {
        sealer = RecordCipher(key: keys.appToPC)
        opener = RecordCipher(key: keys.pcToApp)
    }

    private func begin(_ kind: Kind) {
        onReady?(kind)
        receive()
    }

    // MARK: messages

    private func receive() {
        guard !ended else { return }
        if plain {
            read(Message.headerSize) { [weak self] header in
                guard let self = self else { return }
                let size = Int(header.integer(at: 0, bytes: 4))
                guard size <= Channel.maxPlain else { return self.end() }
                guard size > 0 else { return self.deliver(header) }
                self.read(size) { [weak self] payload in self?.deliver(header + payload) }
            }
            return
        }
        read(4) { [weak self] length in
            guard let self = self else { return }
            let size = Int(length.integer(at: 0, bytes: 4))
            guard size >= Message.headerSize + RecordCipher.tagSize, size <= self.opener?.maxRecord ?? 0 else {
                return self.end()
            }
            self.read(size) { [weak self] body in
                guard let self = self else { return }
                guard let message = self.opener?.open(length: length, body: body) else { return self.end() }
                self.deliver(message)
            }
        }
    }

    private func deliver(_ data: Data) {
        guard let message = Message(data) else { return end() }
        onMessage?(message)
        receive()
    }

    func send(_ message: Message) {
        guard !ended else { return }
        lastSent = DispatchTime.now().uptimeNanoseconds
        if plain { return write(message.packed) }
        guard let record = sealer?.seal(message.packed) else { return end() }
        write(record)
    }

    private func write(_ data: Data) {
        connection.send(content: data, completion: .contentProcessed { _ in })
    }

    private func read(_ count: Int, _ then: @escaping (Data) -> Void) {
        connection.receive(minimumIncompleteLength: count, maximumLength: count) { [weak self] data, _, _, error in
            guard let self = self, !self.ended else { return }
            guard let data = data, data.count == count, error == nil else { return self.end() }
            self.lastReceived = DispatchTime.now().uptimeNanoseconds
            then(Data(data))
        }
    }
}
