import AVFoundation
import SwiftUI
import UIKit

/// Everything the views need to know, and everything they can ask for.
///
/// Lives on the main thread. The work is done by `LinkEngine` on a queue of its own; it sends a
/// complete `Snapshot` here after every change.
@MainActor
final class AppModel: ObservableObject {
    /// A paired PC.
    struct PC: Identifiable, Equatable {
        var id: String                              // 32 hex digits
        var name: String
        var connected: Bool = false                 // AirBridge on that PC is running and reached us
        var viaCable: Bool = false
        var live: Bool = false                      // its picture is on this iPad now
        var needsUpdate: Bool = false               // AirBridge on that PC is too old for this app
    }

    enum Screen: Equatable { case home, pairing, live }

    struct LiveState: Equatable {
        var pcName: String
        var show: String                            // "mirror", "extend" or "window"
        var title: String
        var touchAllowed: Bool
        var sound: Bool
        var width: Int                              // of the picture, in pixels
        var height: Int
        var paused: Bool
    }

    enum PairingState: Equatable {
        case waiting                                // for a PC to come in
        case code(String, pcName: String)           // six digits, to be typed on the PC; "your PC": no name yet
        case confirm(pcName: String, replaces: Bool)    // a PC on the cable: "Pair with ...?"; replaces = known already
        case done(pcName: String)
        case failed(String)                         // startPairing() tries again
    }

    /// One finger, with the numbers of docs/APP-PROTOCOL.md: x and y are 0...65535 across the picture.
    struct Finger: Equatable {
        var id: UInt8                               // 0...9
        var phase: UInt8                            // 0 down, 1 move or still, 2 up, 3 cancelled
        var x: UInt16
        var y: UInt16
    }

    enum InputEvent: Equatable {
        case touch([Finger])                        // all fingers on the glass plus those just lifted
        case pen(phase: UInt8, buttons: UInt8, x: UInt16, y: UInt16, pressure: UInt16, tiltX: Int8, tiltY: Int8)
        case pointer(buttons: UInt8, x: UInt16, y: UInt16)
        case scroll(dx: Int16, dy: Int16, x: UInt16, y: UInt16)
        case key(usage: UInt16, down: Bool)
        case text(String)
    }

    @Published private(set) var pcs: [PC] = []
    @Published private(set) var screen: Screen = .home
    @Published private(set) var liveState: LiveState?
    @Published private(set) var pairing: PairingState?
    @Published private(set) var problem: String?
    @Published private(set) var onHotspot: Bool = false
    @Published private(set) var hasWiFi: Bool = true
    @Published private(set) var deviceName: String

    let videoLayer: AVSampleBufferDisplayLayer

    private let engine: LinkEngine
    private var knowsScreen: Bool = false
    private var batteryObserver: NSObjectProtocol?

    init() {
        let layer = AVSampleBufferDisplayLayer()
        layer.videoGravity = .resizeAspect
        let name: String = DeviceInfo.savedName()
        videoLayer = layer
        deviceName = name
        engine = LinkEngine(layer: layer, name: name)
        engine.onChange = { [weak self] snapshot in self?.apply(snapshot) }
        engine.prepare()
        watchCable()
    }

    /// Call when the scene becomes active: iPadOS closes a suspended app's sockets, so listen afresh.
    func activate() {
        if !knowsScreen { measureScreen() }
        engine.activate()
    }

    /// Call when the scene goes to the background.
    func deactivate() { engine.deactivate() }

    /// Opens the pairing screen; PCs can pair only while it is open.
    func startPairing() { engine.startPairing() }

    /// Closes the pairing screen, also after "done".
    func cancelPairing() { engine.cancelPairing() }

    func confirmPairing(_ yes: Bool) { engine.confirmPairing(yes) }

    /// Asks that PC for its picture.
    func start(_ pcID: String) { engine.start(pcID) }

    /// Ends the picture; the connection stays.
    func stop() { engine.stop() }

    func setSound(_ on: Bool) { engine.setSound(on) }

    func forget(_ pcID: String) { engine.forget(pcID) }

    func rename(_ name: String) {
        let trimmed: String = name.trimmingCharacters(in: .whitespacesAndNewlines)
        let chosen: String = trimmed.isEmpty ? DeviceInfo.defaultName() : String(trimmed.prefix(40))
        guard chosen != deviceName else { return }
        deviceName = chosen
        DeviceInfo.saveName(chosen)
        engine.rename(chosen)
    }

    /// The size of the app's window in pixels, as held now.
    func screenChanged(width: Int, height: Int, maxFPS: Int) {
        guard width > 0, height > 0 else { return }
        knowsScreen = true
        engine.screenChanged(width: width, height: height, fps: maxFPS)
    }

    func send(_ input: InputEvent) { engine.send(input) }

    /// Where the picture is inside a view that shows `videoLayer` over all of `bounds`: without the black bars.
    func pictureRect(in bounds: CGRect) -> CGRect {
        guard let live = liveState, live.width > 0, live.height > 0, bounds.width > 0, bounds.height > 0 else {
            return bounds
        }
        return AVMakeRect(aspectRatio: CGSize(width: live.width, height: live.height), insideRect: bounds)
    }

    /// The only sign of the cable that iPadOS gives an app is that the iPad stops charging.
    private func watchCable() {
        UIDevice.current.isBatteryMonitoringEnabled = true
        batteryObserver = NotificationCenter.default.addObserver(
            forName: UIDevice.batteryStateDidChangeNotification, object: nil, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated {
                if UIDevice.current.batteryState == .unplugged { self?.engine.cableGone() }
            }
        }
    }

    private func apply(_ new: LinkEngine.Snapshot) {
        if pcs != new.pcs { pcs = new.pcs }
        if liveState != new.live { liveState = new.live }
        if pairing != new.pairing { pairing = new.pairing }
        if problem != new.problem { problem = new.problem }
        if onHotspot != new.onHotspot { onHotspot = new.onHotspot }
        if hasWiFi != new.hasWiFi { hasWiFi = new.hasWiFi }
        let next: Screen
        if new.pairing != nil {
            next = .pairing
        } else if new.live != nil {
            next = .live
        } else {
            next = .home
        }
        if screen != next { screen = next }
    }

    /// A first answer for PCs that connect before the views have said how large they are.
    private func measureScreen() {
        for scene in UIApplication.shared.connectedScenes {
            guard let window = scene as? UIWindowScene else { continue }
            let size: CGSize = window.coordinateSpace.bounds.size
            let scale: CGFloat = window.screen.nativeScale
            let width = Int((size.width * scale).rounded())
            let height = Int((size.height * scale).rounded())
            guard width > 0, height > 0 else { continue }
            engine.screenChanged(width: width, height: height, fps: window.screen.maximumFramesPerSecond)
            return
        }
    }
}
