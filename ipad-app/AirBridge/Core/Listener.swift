import Foundation
import Network

/// The doors through which PCs come in; `queue` does all the work.
///
/// Three doors: the cable reaches a port on the iPad's own loopback address that nothing on the network
/// can; Wi-Fi has a fixed port, because accepting a connection needs no permission; and announcing the
/// app with Bonjour, which needs the Local Network permission, has a listener of its own, so that
/// without the permission the fixed port still works.
final class Listener {
    /// The one problem that is solved in the iPad's Settings.
    static let permissionHint: String = String(localized: "For Wi-Fi, turn on Settings → Privacy & Security → Local Network → AirBridge.")

    static let cablePort: NWEndpoint.Port = 47810
    static let wifiPort: NWEndpoint.Port = 47811
    static let service = "_airbridge._tcp"

    private enum Door: Int { case cable, wifi, announced }

    var onConnection: ((Channel) -> Void)?
    var onProblem: ((String?) -> Void)?

    private let queue: DispatchQueue
    private let appID: String
    private var name: String
    private var running: Bool = false
    private var announcing: Bool = false
    private var hasWiFi: Bool = true
    private var doors: [Door: NWListener] = [:]
    private var problems: [Door: String] = [:]
    private var registered: Bool = false                // iPadOS has announced the app on the network

    init(queue: DispatchQueue, appID: String, name: String) {
        self.queue = queue
        self.appID = appID
        self.name = name
    }

    func start() {
        running = true
        listen()
    }

    func stop() {
        running = false
        let open: [NWListener] = Array(doors.values)
        doors = [:]
        problems = [:]
        registered = false
        for listener in open { listener.cancel() }
    }

    /// Whether PCs on the network may see this iPad. The first time, iPadOS asks for the permission.
    func announce(_ on: Bool) {
        guard on != announcing else { return }
        announcing = on
        if on {
            listen()
        } else {
            close(.announced)
        }
    }

    func rename(_ name: String) {
        self.name = name
        guard doors[.announced] != nil else { return }
        close(.announced)
        listen(after: 0.5)
    }

    /// Without Wi-Fi nothing can be announced, and that is not the permission's fault.
    func wifiChanged(_ has: Bool) {
        guard has != hasWiFi else { return }
        hasWiFi = has
        tell()
    }

    private func listen() {
        guard running else { return }
        var wanted: [Door] = [.cable, .wifi]
        if announcing { wanted.append(.announced) }
        for door in wanted where doors[door] == nil { open(door) }
    }

    private func listen(after seconds: Double) {
        queue.asyncAfter(deadline: .now() + seconds) { [weak self] in self?.listen() }
    }

    private func open(_ door: Door) {
        let tcp = NWProtocolTCP.Options()
        tcp.noDelay = true
        let parameters = NWParameters(tls: nil, tcp: tcp)
        do {
            let listener: NWListener
            switch door {
            case .cable:
                parameters.allowLocalEndpointReuse = true
                parameters.requiredLocalEndpoint = .hostPort(host: .ipv4(.loopback), port: Listener.cablePort)
                listener = try NWListener(using: parameters)
            case .wifi:
                parameters.allowLocalEndpointReuse = true
                listener = try NWListener(using: parameters, on: Listener.wifiPort)
            case .announced:
                listener = try NWListener(using: parameters)
                let text = NWTXTRecord(["id": appID, "v": "2"])
                listener.service = NWListener.Service(name: Listener.short(name), type: Listener.service,
                                                      domain: nil, txtRecord: text)
                registered = false
                listener.serviceRegistrationUpdateHandler = { [weak self, weak listener] change in
                    guard let self = self, let listener = listener, self.doors[door] === listener else { return }
                    if case .add = change {
                        self.registered = true
                        self.note(door, nil)
                    } else {
                        self.registered = false
                    }
                }
            }
            listener.newConnectionHandler = { [weak self] (connection: NWConnection) in
                guard let self = self, self.running, let handler = self.onConnection else {
                    return connection.cancel()
                }
                handler(Channel(connection, isCable: door == .cable))
            }
            listener.stateUpdateHandler = { [weak self, weak listener] (state: NWListener.State) in
                guard let self = self, let listener = listener, self.doors[door] === listener else { return }
                switch state {
                case .ready:
                    if door == .announced {
                        self.checkRegistration(of: listener)
                    } else {
                        self.note(door, nil)
                    }
                case .waiting(let error): self.retry(door, error)
                case .failed(let error): self.retry(door, error)
                default: break
                }
            }
            doors[door] = listener
            listener.start(queue: queue)
        } catch {
            retry(door, error)
        }
    }

    /// Without the permission a listener can be ready and yet never be announced.
    private func checkRegistration(of listener: NWListener) {
        queue.asyncAfter(deadline: .now() + 3) { [weak self, weak listener] in
            guard let self = self, let listener = listener, self.doors[.announced] === listener,
                  !self.registered else { return }
            self.retry(.announced, nil)
        }
    }

    /// Also reached while the question about the local network is still on the screen.
    private func retry(_ door: Door, _ error: Error?) {
        close(door, silently: true)                     // the reason follows at once
        let reason: String = error?.localizedDescription ?? ""
        switch door {
        case .cable: note(door, String(localized: "Could not listen on the cable: \(reason)"))
        case .wifi: note(door, String(localized: "Could not listen on Wi-Fi: \(reason)"))
        case .announced:
            note(door, Listener.permissionHint)
        }
        listen(after: 3)
    }

    private func close(_ door: Door, silently: Bool = false) {
        let old: NWListener? = doors.removeValue(forKey: door)
        problems[door] = nil
        old?.cancel()
        if door == .announced { registered = false }
        if !silently { tell() }
    }

    private func note(_ door: Door, _ problem: String?) {
        problems[door] = problem
        tell()
    }

    private func tell() {
        var lines: [String] = []
        for door in [Door.cable, Door.wifi, Door.announced] {
            if door == .announced && !hasWiFi { continue }
            if let line = problems[door] { lines.append(line) }
        }
        onProblem?(lines.isEmpty ? nil : lines.joined(separator: "\n"))
    }

    /// A service name has room for 63 bytes.
    private static func short(_ name: String) -> String {
        var text: String = name
        while text.utf8.count > 63 { text.removeLast() }
        return text
    }
}
