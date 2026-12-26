import AVFoundation
import Foundation
import Network

/// The connections to all PCs, pairing, and the one picture that is on the screen.
///
/// The functions at the top may be called from the main thread; everything else happens on `queue`.
/// After each change a complete `Snapshot` goes to `onChange` on the main thread.
final class LinkEngine {
    struct Snapshot: Equatable {
        var pcs: [AppModel.PC] = []
        var live: AppModel.LiveState?
        var pairing: AppModel.PairingState?
        var problem: String?
        var onHotspot: Bool = false
        var hasWiFi: Bool = true
        var transfers: [AppModel.Transfer] = []
    }

    /// Set once, before `prepare`.
    var onChange: (@MainActor (Snapshot) -> Void)?
    /// Something a PC sent for the clipboard.
    var onClip: (@MainActor (Sharing.Kind, Data) -> Void)?

    static let version = 2

    /// One connection. A PC can have two for a moment: the cable takes over from Wi-Fi.
    private final class Link {
        let channel: Channel
        let since: UInt64 = DispatchTime.now().uptimeNanoseconds
        var kind: Channel.Kind?                         // nil until the keys are agreed
        var pcID: String?                               // known from the PC's hello on
        var saidHello: Bool = false                     // our own is on its way
        // only for pairing over the cable
        var asksAs: String?                             // the PC's name; the person has not been asked yet
        var approved: Bool = false                      // the person said yes
        var sharing: Sharing?                           // with a PC that knows about the clipboard and files

        init(_ channel: Channel) { self.channel = channel }
    }

    private struct PCState {
        var name: String
        var secret: Data
        var version: Int = LinkEngine.version
        var show: String = "mirror"
        var title: String = ""
        var touch: Bool = false
        var sound: Bool = false
        var takes: Bool = false                         // the clipboard and files from here
    }

    private struct Picture {
        var pcID: String
        var width: Int = 0
        var height: Int = 0
        var visible: Bool = false                       // a frame of it has been shown
        var paused: Bool = false
    }

    private let queue = DispatchQueue(label: "airbridge.links", qos: .userInteractive)
    private let video: VideoDecoderLayer
    private let audio = AudioPlayer()
    private let listener: Listener
    private let appID: String

    // Everything below is only used on `queue`.
    private var running: Bool = false
    private var name: String
    private var width: Int = 0
    private var height: Int = 0
    private var fps: Int = 60
    private var sizeChange: Int = 0                     // counts, so that only the last change is sent
    private var pcs: [String: PCState] = [:]
    private var links: [Link] = []
    private var picture: Picture?
    private weak var pictureLink: Link?                 // where the picture comes from; nil while it moves
    private var graceNumber: Int = 0                    // see `keepForAMoment`
    private var lastShown: UInt64 = 0

    private var pairing: AppModel.PairingState?
    private var pairingOpened: Bool = false             // by the person, not by a PC on the cable
    private var pairingLink: Link?                      // one attempt at a time
    private var pairingPC: (id: String, name: String)?
    private var failedAttempts: Int = 0
    private var usedCodes: Set<String> = []             // since the pairing screen was opened
    private var cableRefused: Bool = false              // the person said no: no more questions from the cable

    private var takesShared: Bool = false               // the person's switch for what PCs send
    private var transfers: [AppModel.Transfer] = []
    private var shareNumber: Int = 0                    // one for each connection that shares

    private var listenProblem: String?
    private var notice: String?                         // something else the person should know
    private var onHotspot: Bool = false
    private var hasWiFi: Bool = true
    private var last: Snapshot?
    private var timer: DispatchSourceTimer?
    private var monitor: NWPathMonitor?

    init(layer: AVSampleBufferDisplayLayer, name: String) {
        let id: String = DeviceInfo.appID()
        video = VideoDecoderLayer(layer: layer)
        appID = id
        self.name = name
        listener = Listener(queue: queue, appID: id, name: name)
    }

    // MARK: called from the main thread

    func prepare() {
        queue.async { [self] in
            KnownPCs.removeOldEntry()
            self.loadPCs()
            self.listener.onConnection = { [weak self] channel in self?.accept(channel) }
            self.listener.onProblem = { [weak self] problem in
                self?.listenProblem = problem
                self?.publish()
            }
            self.watchNetwork()
            self.publish()
        }
    }

    func activate() {
        queue.async { [self] in
            if self.pcs.isEmpty { self.loadPCs() }      // the keychain was perhaps still locked at the start
            self.running = true
            self.updateAnnouncing()
            self.listener.start()
            self.startTimer()
            self.publish()
        }
    }

    func deactivate() {
        queue.async { [self] in
            self.running = false
            self.timer?.cancel()
            self.timer = nil
            self.listener.stop()
            self.listenProblem = nil
            self.endPicture()
            let open: [Link] = self.links
            for link in open { link.channel.end() }     // removes it from `links` too
            self.publish()
        }
    }

    func startPairing() {
        queue.async { [self] in
            self.dropPairing()
            // unless a PC on the cable, whose turn has come just now, is asking
            if self.pairing == nil { self.pairing = .waiting }
            self.pairingOpened = true
            self.failedAttempts = 0
            self.cableRefused = false
            self.updateAnnouncing()
            self.publish()
        }
    }

    func cancelPairing() {
        queue.async { [self] in
            self.refuseAsked()
            self.dropPairing()
            self.updateAnnouncing()
            self.publish()
        }
    }

    func confirmPairing(_ yes: Bool) {
        queue.async { self.answer(yes) }
    }

    /// The iPad was unplugged: PCs may ask again the next time.
    func cableGone() {
        queue.async { [self] in self.cableRefused = false }
    }

    func start(_ pcID: String) {
        queue.async { [self] in
            self.notice = nil
            if let pc = self.pcs[pcID], pc.version != LinkEngine.version {
                self.notice = LinkEngine.updateText(pc.name, pc.version)
            } else if let link = self.bestLink(of: pcID) {
                link.channel.send(Message(MessageType.request, json: ["action": "start"]))
            }
            self.publish()
        }
    }

    func stop() {
        queue.async { [self] in
            guard let picture = self.picture else { return }
            self.bestLink(of: picture.pcID)?.channel
                .send(Message(MessageType.request, json: ["action": "stop"]))
            self.endPicture()                           // frames still on their way are not shown any more
            self.publish()
        }
    }

    func setSound(_ on: Bool) {
        queue.async { [self] in
            guard let id = self.picture?.pcID else { return }
            self.pcs[id]?.sound = on                    // the PC confirms it with STATE
            if !on { self.audio.stop() }
            self.bestLink(of: id)?.channel
                .send(Message(MessageType.request, json: ["action": "set", "sound": on]))
            self.publish()
        }
    }

    func setTakesShared(_ on: Bool) {
        queue.async { [self] in
            self.takesShared = on
            for link in self.links { link.sharing?.allow(on) }
        }
    }

    /// To the PC whose picture is shown.
    func share(_ kind: Sharing.Kind, name: String, _ source: Sharing.Source) {
        queue.async { [self] in
            if let id = self.picture?.pcID, self.pcs[id]?.takes == true, let sharing = self.bestLink(of: id)?.sharing {
                sharing.offer(kind, name: name, source)
            } else if case .file(let copy) = source {
                try? FileManager.default.removeItem(at: copy)
            }
        }
    }

    func cancel(_ transfer: AppModel.Transfer) {
        queue.async { [self] in
            self.links.first { $0.channel === transfer.channel }?.sharing?.cancel(transfer.item.id)
        }
    }

    func clearTransfers() {
        queue.async { [self] in
            self.transfers.removeAll { $0.item.isOver }
            for link in self.links { link.sharing?.clear() }
            self.publish()
        }
    }

    func forget(_ pcID: String) {
        queue.async { [self] in
            if self.picture?.pcID == pcID { self.endPicture() }
            KnownPCs.remove(pcID)
            self.pcs[pcID] = nil
            let theirs: [Link] = self.links.filter { $0.pcID == pcID }
            for link in theirs {
                link.channel.send(Message(MessageType.request, json: ["action": "stop"]))
                // still on the cable it would ask at once to be paired again
                if link.channel.isCable { self.cableRefused = true }
                link.channel.endAfterSending()
            }
            self.updateAnnouncing()
            self.publish()
        }
    }

    func rename(_ name: String) {
        queue.async { [self] in
            self.name = name
            self.listener.rename(name)                  // connected PCs hear it with the next hello
        }
    }

    func screenChanged(width: Int, height: Int, fps: Int) {
        queue.async { [self] in
            self.fps = max(fps, 30)
            guard width != self.width || height != self.height else { return }
            self.width = width
            self.height = height
            self.sizeChange += 1
            let number: Int = self.sizeChange
            // a window that is being resized reports many sizes; the PC gets the last one
            self.queue.asyncAfter(deadline: .now() + 0.4) { [weak self] in
                guard let self = self, self.sizeChange == number else { return }
                let message = Message(MessageType.size, json: ["width": self.width, "height": self.height])
                for link in self.links where link.saidHello && link.pcID != nil && !self.isPairing(link) {
                    link.channel.send(message)
                }
            }
        }
    }

    func send(_ input: AppModel.InputEvent) {
        queue.async { [self] in
            guard let picture = self.picture, picture.visible, !picture.paused,
                  let pc = self.pcs[picture.pcID], pc.touch, pc.version == LinkEngine.version,
                  let link = self.bestLink(of: picture.pcID)
            else { return }
            for var message in Message.input(input) {
                message.time = DispatchTime.now().uptimeNanoseconds / 1000
                link.channel.send(message)
            }
        }
    }

    // MARK: state

    private func publish() {
        askNext()
        var new = Snapshot()
        for (id, pc) in pcs {
            let theirs: [Link] = links.filter { $0.pcID == id && !isPairing($0) }
            new.pcs.append(AppModel.PC(id: id, name: pc.name, connected: !theirs.isEmpty,
                                       viaCable: theirs.contains { $0.channel.isCable },
                                       live: picture?.pcID == id && picture?.visible == true,
                                       needsUpdate: pc.version < LinkEngine.version))
        }
        new.pcs.sort { (a: AppModel.PC, b: AppModel.PC) -> Bool in
            let order: ComparisonResult = a.name.localizedCaseInsensitiveCompare(b.name)
            return order == .orderedSame ? a.id < b.id : order == .orderedAscending
        }
        if let picture = picture, picture.visible, let pc = pcs[picture.pcID] {
            new.live = AppModel.LiveState(pcName: pc.name, show: pc.show, title: pc.title, touchAllowed: pc.touch,
                                          sound: pc.sound, width: picture.width, height: picture.height,
                                          paused: picture.paused, canShare: bestLink(of: picture.pcID)?.sharing != nil,
                                          takesFromHere: pc.takes)
        }
        new.pairing = pairing
        let lines: [String] = [notice, listenProblem].compactMap { $0 }
        new.problem = lines.isEmpty ? nil : lines.joined(separator: "\n")
        new.onHotspot = onHotspot
        new.hasWiFi = hasWiFi
        new.transfers = transfers
        guard new != last else { return }
        last = new
        let result: Snapshot = new
        let handler = onChange
        DispatchQueue.main.async { handler?(result) }
    }

    private func loadPCs() {
        for pc in KnownPCs.load() where pcs[pc.id] == nil {
            pcs[pc.id] = PCState(name: pc.name, secret: pc.secret)
        }
    }

    /// Being seen on the network is of use only to a PC that is paired or wants to be; and iPadOS asks for
    /// its permission the first time, which should not be the first thing a person sees.
    private func updateAnnouncing() {
        listener.announce(!pcs.isEmpty || pairing != nil)
    }

    private func watchNetwork() {
        let monitor = NWPathMonitor(requiredInterfaceType: .wifi)
        monitor.pathUpdateHandler = { [weak self] (path: NWPath) in
            guard let self = self else { return }
            self.hasWiFi = path.status == .satisfied
            self.onHotspot = self.hasWiFi && path.isExpensive       // so iPadOS marks a phone's hotspot
            self.listener.wifiChanged(self.hasWiFi)
            self.publish()
        }
        monitor.start(queue: queue)
        self.monitor = monitor
    }

    private func startTimer() {
        guard timer == nil else { return }
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + 1, repeating: 1.0, leeway: .milliseconds(100))
        timer.setEventHandler { [weak self] in self?.tick() }
        timer.resume()
        self.timer = timer
    }

    private func tick() {
        let now: UInt64 = DispatchTime.now().uptimeNanoseconds
        let second: UInt64 = 1_000_000_000
        let all: [Link] = links
        for link in all {
            let age: UInt64 = now > link.since ? now - link.since : 0
            let heard: UInt64 = link.channel.lastReceived
            let silence: UInt64 = now > heard ? now - heard : 0
            var isDead: Bool = silence > 6 * second
            if isCablePairing(link) && link.pcID != nil {
                isDead = false                          // stays until the person has answered
            } else if link.channel.waitsForCode {
                isDead = age > 180 * second
            } else if isPairing(link) {
                isDead = isDead || age > 200 * second
            } else if link.pcID == nil && age > 10 * second {
                isDead = true                           // came in but did not prove who it is
            }
            link.sharing?.tick()
            if isDead {
                link.channel.end()
            } else if link.saidHello && now + second / 10 > link.channel.lastSent + second {
                link.channel.send(Message(MessageType.ping))
            }
        }
    }

    // MARK: connections

    private func accept(_ channel: Channel) {
        // Who has not proved itself yet must not keep others out; the cable has places of its own.
        let strangers: [Link] = links.filter {
            $0.channel.isCable == channel.isCable && ($0.pcID == nil || isPairing($0))
        }
        let same: Int = strangers.filter { $0.channel.address == channel.address }.count
        guard running, strangers.count < 6, channel.isCable || same < 2 else { return channel.end() }
        let link = Link(channel)
        links.append(link)
        channel.secretFor = { [weak self] id in self?.pcs[id]?.secret }
        channel.mayPair = { [weak self] in
            guard let self = self else { return false }
            return self.pairing == .waiting && self.pairingLink == nil
        }
        channel.isUsed = { [weak self] code in self?.usedCodes.contains(code) ?? false }
        channel.onCode = { [weak self, weak link] code in
            guard let self = self, let link = link else { return }
            self.usedCodes.insert(code)
            self.pairingLink = link
            self.pairingPC = nil
            // the PC says its name only when it has proved that it knows the code
            self.pairing = .code(code, pcName: String(localized: "your PC"))
            self.publish()
        }
        channel.onOldPC = { [weak self] in
            self?.notice = String(localized: "AirBridge on your PC is too old for this app. Update it on the PC.")
            self?.publish()
        }
        channel.onReady = { [weak self, weak link] kind in
            guard let self = self, let link = link else { return }
            self.ready(link, kind)
        }
        channel.onMessage = { [weak self, weak link] message in
            guard let self = self, let link = link else { return }
            self.received(message, on: link)
        }
        channel.onEnd = { [weak self, weak link] in
            guard let self = self, let link = link else { return }
            self.ended(link)
        }
        channel.start(on: queue)
    }

    private func ready(_ link: Link, _ kind: Channel.Kind) {
        if case .cablePairing = kind {
            // one question at a time, and none after a "Not now"
            let others: Bool = links.contains { isCablePairing($0) }
            guard !cableRefused, !others else { return link.channel.end() }
        }
        link.kind = kind
        sayHello(on: link)
    }

    private func sayHello(on link: Link) {
        guard !link.saidHello else { return }
        link.saidHello = true
        let hello: [String: Any] = [
            "v": LinkEngine.version, "app": DeviceInfo.appVersion, "id": appID, "name": name,
            "model": DeviceInfo.modelIdentifier, "width": width > 0 ? width : 2360,
            "height": height > 0 ? height : 1640, "fps": fps, "hevc": DeviceInfo.supportsHEVC,
            "address": DeviceInfo.wifiAddress(), "share": 1,
        ]
        link.channel.send(Message(MessageType.hello, json: hello))
    }

    /// Of no use for pictures, whether over the cable or with a code.
    private func isPairing(_ link: Link) -> Bool {
        switch link.kind {
        case .cablePairing?, .codePairing?: return true
        default: return false
        }
    }

    private func isCablePairing(_ link: Link) -> Bool {
        if case .cablePairing? = link.kind { return true }
        return false
    }

    /// The cable before Wi-Fi, and the newest first.
    private func bestLink(of pcID: String) -> Link? {
        let theirs: [Link] = links.filter { $0.pcID == pcID && !isPairing($0) }
        if let current = pictureLink, theirs.contains(where: { $0 === current }) { return current }
        return theirs.last(where: { $0.channel.isCable }) ?? theirs.last
    }

    private func ended(_ link: Link) {
        links.removeAll { $0 === link }
        link.sharing?.close()
        link.asksAs = nil
        if pairingLink === link { pairingEnded(link) }
        if pictureLink === link {
            pictureLink = nil
            keepForAMoment()
        }
        publish()
    }

    // MARK: messages

    private func received(_ message: Message, on link: Link) {
        guard let pcID = link.pcID else {
            guard message.type == MessageType.hello else { return link.channel.end() }
            return introduced(message.json, on: link)
        }
        if isCablePairing(link) {
            switch message.type {
            case MessageType.ping: break
            case MessageType.secret: storeFromCable(message.payload, on: link)
            default: link.channel.end()                 // no picture, no input, nothing else
            }
            return
        }
        if isPairing(link) {
            if message.type == MessageType.pairOK { storeFromCode(on: link) }
            return
        }
        switch message.type {
        case MessageType.frame: showFrame(message, on: link)
        case MessageType.audio:
            if link === pictureLink, picture?.visible == true, picture?.paused == false, pcs[pcID]?.sound == true {
                audio.play(message.payload)
            }
        case MessageType.config: configure(message.payload, from: pcID, on: link)
        case MessageType.state: changeState(message.json, of: pcID)
        case MessageType.end: pictureEnded(message.json, of: pcID, on: link)
        case ShareType.all:
            if let sharing = link.sharing, !sharing.received(message.type, message.payload) { link.channel.end() }
        default: break
        }
    }

    /// The PC's hello. Except when pairing over the cable, it has proved by now that it knows the secret or code.
    private func introduced(_ hello: [String: Any], on link: Link) {
        let id: String = ((hello["id"] as? String) ?? "").lowercased()
        let version: Int = (hello["v"] as? NSNumber)?.intValue ?? 0
        let isID: Bool = id.utf8.count == 32 && id.allSatisfy { $0.isHexDigit }
        guard isID, let kind = link.kind else { return link.channel.end() }
        let pcName: String = LinkEngine.cleanName(hello["name"] as? String)
        switch kind {
        case .cablePairing:
            wantsPairing(id, pcName, version, on: link)
        case .codePairing:
            guard pairingLink === link else { return link.channel.end() }
            link.pcID = id
            guard version == LinkEngine.version else {
                pairing = .failed(LinkEngine.updateText(pcName, version))
                return link.channel.end()
            }
            pairingPC = (id: id, name: pcName)
            link.channel.send(Message(MessageType.pairOK))              // the PC stores the secret first
        case .known(let expected):
            guard id == expected, var pc = pcs[id] else { return link.channel.end() }
            link.pcID = id
            notice = version > LinkEngine.version ? LinkEngine.updateText(pcName, version) : nil
            pc.version = version
            if pc.name != pcName {
                pc.name = pcName
                _ = KnownPCs.save(KnownPC(id: id, name: pcName, secret: pc.secret))
            }
            pcs[id] = pc
            if version != LinkEngine.version && picture?.pcID == id { endPicture() }
            // The PC came back on the same way before we noticed that the old connection is dead.
            let older: [Link] = links.filter {
                $0 !== link && $0.pcID == id && !isPairing($0) && $0.channel.isCable == link.channel.isCable
            }
            for old in older { old.channel.end() }
            if version == LinkEngine.version && ((hello["share"] as? NSNumber)?.intValue ?? 0) >= 1 { share(on: link) }
            publish()
        }
    }

    /// Both sides know about the clipboard and files.
    private func share(on link: Link) {
        shareNumber += 1
        let number: Int = shareNumber
        let channel: Channel = link.channel
        link.sharing = Sharing(on: takesShared, folder: LinkEngine.received, send: { [weak self, weak channel] in
            let message = Message($0, payload: $1)
            self?.queue.async { channel?.send(message) }
        }, clip: { [weak self] kind, data in
            let handler = self?.onClip
            DispatchQueue.main.async { handler?(kind, data) }
        }, changed: { [weak self, weak channel] items in
            self?.queue.async { self?.changed(items, number, channel) }
        })
    }

    private func changed(_ items: [Sharing.Item], _ number: Int, _ channel: Channel?) {
        transfers.removeAll { $0.link == number }
        transfers += items.map { AppModel.Transfer(link: number, channel: channel, item: $0) }
        publish()
    }

    /// The app's folder in the Files app.
    private static let received: URL = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)[0]

    /// One harmless line.
    private static func cleanName(_ given: String?) -> String {
        let harmless: CharacterSet = CharacterSet.controlCharacters.union(.newlines).inverted
        var text = String.UnicodeScalarView()
        for scalar in (given ?? "").unicodeScalars where harmless.contains(scalar) { text.append(scalar) }
        let name: String = String(String(text).trimmingCharacters(in: .whitespaces).prefix(60))
        return name.isEmpty ? "PC" : name
    }

    private static func updateText(_ pcName: String, _ version: Int) -> String {
        if version > LinkEngine.version {
            return String(localized: "\(pcName) has a newer AirBridge. Update AirBridge on this iPad.")
        }
        return String(localized: "AirBridge on your PC is too old for this app. Update it on the PC.")
    }

    private func changeState(_ state: [String: Any], of pcID: String) {
        guard var pc = pcs[pcID] else { return }
        if let show = state["show"] as? String { pc.show = show }
        if let title = state["title"] as? String { pc.title = title }
        if let touch = state["touch"] as? Bool { pc.touch = touch }
        if let sound = state["sound"] as? Bool { pc.sound = sound }
        pc.takes = (state["accepts"] as? Bool) ?? false
        pcs[pcID] = pc
        if picture?.pcID == pcID && !pc.sound { audio.stop() }
        publish()
    }

    // MARK: picture

    /// u16 width, height, fps, codec, then an avcC or hvcC record. The newest picture is the one shown.
    private func configure(_ body: Data, from pcID: String, on link: Link) {
        // with another version of the protocol nothing is shown until one side was updated
        guard body.count > 8, pcs[pcID]?.version == LinkEngine.version else { return }
        if let old = picture, old.pcID != pcID {
            bestLink(of: old.pcID)?.channel.send(Message(MessageType.request, json: ["action": "stop"]))
            audio.stop()
            picture = nil
        }
        pictureLink = link
        graceNumber += 1                                // the picture is back in time
        notice = nil
        var new: Picture = picture ?? Picture(pcID: pcID)
        new.width = Int(body.integer(at: 0, bytes: 2))
        new.height = Int(body.integer(at: 2, bytes: 2))
        new.paused = false
        picture = new
        let hevc: Bool = body.integer(at: 6, bytes: 2) == 1
        if !video.configure(hevc: hevc, record: Data(body.dropFirst(8))) {
            notice = String(localized: "The PC sent a picture format this iPad does not know.")
        }
        publish()
    }

    private func showFrame(_ message: Message, on link: Link) {
        guard link === pictureLink, let current = picture else { return }
        switch video.show(message.payload, isKey: message.isKeyFrame) {
        case .skipped: return
        case .needsKey:
            link.channel.send(Message(MessageType.needKey))
            return
        case .shown(let first):
            if first || !current.visible || current.paused {
                graceNumber += 1
                picture?.visible = true
                picture?.paused = false
                switch pairing {
                case .waiting?, .done?, .failed?:       // the picture is what the person wanted to see
                    dropPairing()
                    updateAnnouncing()
                default: break
                }
                publish()
            }
        }
        if message.time >= lastShown &+ 95_000 || message.time < lastShown {
            lastShown = message.time
            link.channel.send(Message(MessageType.shown, time: message.time))
        }
    }

    private func pictureEnded(_ info: [String: Any], of pcID: String, on link: Link) {
        guard link === pictureLink, picture?.pcID == pcID else { return }
        let reason: String = (info["reason"] as? String) ?? "stopped"
        audio.stop()
        switch reason {
        case "paused":
            video.waitForKey()
            picture?.paused = true
        case "replaced":
            pictureLink = nil
            keepForAMoment()
        default:
            endPicture()
            if let text = info["text"] as? String, !text.isEmpty { notice = text }
        }
        publish()
    }

    /// The last picture stays while it moves between cable and Wi-Fi or the PC connects again.
    private func keepForAMoment() {
        graceNumber += 1
        let number: Int = graceNumber
        audio.stop()
        video.waitForKey()
        queue.asyncAfter(deadline: .now() + 3) { [weak self] in
            guard let self = self, self.graceNumber == number else { return }
            self.endPicture()
            self.publish()
        }
    }

    private func endPicture() {
        graceNumber += 1
        pictureLink = nil
        lastShown = 0
        audio.stop()
        guard picture != nil else { return }
        picture = nil
        video.clear()
    }

    // MARK: pairing

    /// A PC on the cable wants to be paired. Also if its id is known: a secret is never replaced silently.
    private func wantsPairing(_ id: String, _ pcName: String, _ version: Int, on link: Link) {
        guard !cableRefused else { return link.channel.end() }
        guard version == LinkEngine.version else {
            notice = LinkEngine.updateText(pcName, version)
            link.channel.end()
            return publish()
        }
        link.pcID = id
        link.asksAs = pcName
        publish()
    }

    /// Puts the question of a PC on the cable to the person, but never in the middle of another pairing.
    private func askNext() {
        guard running, pairingLink == nil else { return }
        switch pairing {
        case .code?, .confirm?, .done?: return
        default: break
        }
        guard let link = links.first(where: { $0.asksAs != nil }), let id = link.pcID, let pcName = link.asksAs
        else { return }
        link.asksAs = nil
        pairingLink = link
        pairingPC = (id: id, name: pcName)
        pairing = .confirm(pcName: pcName, replaces: pcs[id] != nil)
        // nobody there: the same as "Not now"
        queue.asyncAfter(deadline: .now() + 120) { [weak self, weak link] in
            guard let self = self, let link = link, self.pairingLink === link else { return }
            self.answer(false)
        }
    }

    private func answer(_ yes: Bool) {
        guard case .confirm? = pairing, let link = pairingLink, !link.approved else { return }
        if yes {
            link.approved = true
            link.channel.send(Message(MessageType.pairOK))              // SECRET follows
            queue.asyncAfter(deadline: .now() + 10) { [weak link] in link?.channel.end() }
        } else {
            refuseAsked()
            link.channel.end()                          // `pairingEnded` brings back what was there before
        }
    }

    /// No PC on the cable may ask until the cable was unplugged or the person opens the pairing screen.
    private func refuseAsked() {
        guard case .confirm? = pairing else { return }
        cableRefused = true
    }

    private func storeFromCable(_ secret: Data, on link: Link) {
        guard pairingLink === link, link.approved, secret.count == 32, let pc = pairingPC else {
            return link.channel.end()
        }
        guard store(secret, of: pc, from: link) else { return link.channel.end() }
        link.channel.send(Message(MessageType.secretStored))
        letGo(link)
    }

    /// PAIR_OK from the PC: it knows the code and has stored the secret.
    private func storeFromCode(on link: Link) {
        guard pairingLink === link, let pc = pairingPC, case .codePairing(let secret)? = link.kind else {
            return link.channel.end()
        }
        guard store(secret, of: pc, from: link) else { return link.channel.end() }
        letGo(link)
    }

    /// Ends the attempt either way.
    private func store(_ secret: Data, of pc: (id: String, name: String), from link: Link) -> Bool {
        pairingLink = nil
        pairingPC = nil
        failedAttempts = 0
        guard KnownPCs.save(KnownPC(id: pc.id, name: pc.name, secret: secret)) else {
            pairing = .failed(String(localized: "This iPad could not remember the PC."))
            publish()
            return false
        }
        pcs[pc.id] = PCState(name: pc.name, secret: secret)
        pairing = .done(pcName: pc.name)
        // connections that began with an older secret are over, and so is the same PC's question on the cable
        let older: [Link] = links.filter { $0 !== link && $0.pcID == pc.id }
        for old in older { old.channel.end() }
        updateAnnouncing()
        publish()
        return true
    }

    /// The PC closes a pairing connection when it is done; if not, we do.
    private func letGo(_ link: Link) {
        queue.asyncAfter(deadline: .now() + 3) { [weak link] in link?.channel.end() }
    }

    /// The connection of the attempt was lost or closed before anything was stored.
    private func pairingEnded(_ link: Link) {
        pairingLink = nil
        pairingPC = nil
        switch pairing {
        case .code?:
            if link.kind != nil {                       // the code was right, but then something went wrong
                pairing = .failed(String(localized: "The PC ended the pairing. Try again."))
                return
            }
            if link.channel.triedCode { failedAttempts += 1 }
            if failedAttempts >= 5 {
                pairing = .failed(String(localized: "The code was wrong too often. Try again."))
            } else {
                pairing = .waiting                      // the PC connects again and gets a new code
            }
        case .confirm?:
            if link.approved {
                pairing = .failed(String(localized: "The PC ended the pairing. Try again."))
            } else {
                pairing = pairingOpened ? .waiting : nil
                updateAnnouncing()
            }
        default: break
        }
    }

    private func dropPairing() {
        let link: Link? = pairingLink
        pairing = nil
        pairingOpened = false
        usedCodes = []
        pairingLink = nil
        pairingPC = nil
        link?.channel.end()
    }
}
