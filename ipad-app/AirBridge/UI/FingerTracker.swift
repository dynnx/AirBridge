import CoreGraphics
import Foundation

/// Follows the fingers on the picture and says which of them Windows should hear about. Three fingers tapped
/// together belong to the app. No UIKit in here, so Tests/BarCheck can run it on a Mac.
struct FingerTracker<Key: Hashable> {
    /// The third finger has to come this soon after the first.
    static var window: TimeInterval { 0.45 }
    /// Three fingers that stay down longer than this are meant for Windows.
    static var hold: TimeInterval { 0.45 }
    /// So far, in points, may a finger slide in a tap.
    static var reach: CGFloat { 30 }

    struct Contact {
        let id: UInt8
        let start: CGPoint
        let onPicture: Bool
        var place: CGPoint
        var sent = false                    // Windows knows about this finger
    }

    /// One finger in a message: 0 down, 1 move or still, 2 up, 3 cancelled.
    struct Report: Equatable {
        let id: UInt8
        let phase: UInt8
        let place: CGPoint
    }

    /// The messages for Windows, in order, and whether this was the app's own tap.
    struct Result {
        var messages: [[Report]] = []
        var tap = false
        /// A tap at the top edge, which shows the bar.
        var top = false
    }

    private(set) var contacts: [Key: Contact] = [:]
    private(set) var deciding = false       // three fingers are down: a tap for the app, or meant for Windows?
    /// One of the three was lifted again. The others only follow it, and a click must not come of that.
    private var lifting = false
    private var spoiled = false             // they slid away or stayed too long, so it is no tap either
    private var decidingSince: TimeInterval = 0
    private var firstDown: TimeInterval = 0
    private var atTop: (key: Key, tap: TopTap)?     // a single finger that Windows has not heard of yet

    var isEmpty: Bool { contacts.isEmpty }

    /// `top` is the strip where a tap shows the bar, or nil while the bar is there.
    mutating func began(_ touches: [(key: Key, place: CGPoint, onPicture: Bool)], active: Bool, penDown: Bool,
                        top: CGRect? = nil, now: TimeInterval) -> Result {
        var result = Result()
        if contacts.isEmpty { firstDown = now }
        let alone = contacts.isEmpty && touches.count == 1 && !penDown
        // a second finger joins, so the first one was no tap at the top
        if !touches.isEmpty { result.messages += letTopGo(active: active) }
        var new: [Key] = []
        for touch in touches {
            guard let id = freeID() else { continue }
            contacts[touch.key] = Contact(id: id, start: touch.place, onPicture: touch.onPicture, place: touch.place)
            new.append(touch.key)
        }
        if alone, let touch = touches.first, let top = top, top.contains(touch.place) {
            atTop = (key: touch.key, tap: TopTap(start: touch.place, since: now))
            return result
        }
        if deciding {
            if contacts.count > 3 { result.messages += giveToWindows(active: active) }
            return result
        }
        if contacts.count == 3 && now - firstDown < Self.window && !penDown
            && !contacts.keys.contains(where: { slid($0) > Self.reach }) {
            // Windows must not take the first fingers for a click
            result.messages += cancel()
            deciding = true
            lifting = false
            spoiled = false
            decidingSince = now
            return result
        }
        // a hand resting on the glass while drawing is not a touch
        if penDown { return result }
        result.messages += press(new, active: active)
        return result
    }

    mutating func moved(_ touches: [(key: Key, place: CGPoint)], active: Bool, now: TimeInterval) -> Result {
        var result = Result()
        for touch in touches { contacts[touch.key]?.place = touch.place }
        if let top = atTop {
            if let place = contacts[top.key]?.place, top.tap.isForWindows(at: place, now: now) {
                result.messages += letTopGo(active: active)
            }
        } else if deciding {
            if touches.contains(where: { slid($0.key) > Self.reach }) {
                if lifting { spoiled = true } else { result.messages += giveToWindows(active: active) }
            }
        } else {
            result.messages += report([:])
        }
        return result
    }

    mutating func ended(_ touches: [(key: Key, place: CGPoint)], cancelled: Bool, active: Bool,
                        now: TimeInterval) -> Result {
        var result = Result()
        var phases: [Key: UInt8] = [:]
        for touch in touches where contacts[touch.key] != nil {
            contacts[touch.key]?.place = touch.place
            phases[touch.key] = cancelled ? 3 : 2
        }
        if let top = atTop, phases[top.key] != nil {
            if cancelled {
                atTop = nil
            } else if let place = contacts[top.key]?.place, top.tap.isForWindows(at: place, now: now) {
                result.messages += letTopGo(active: active)
            } else {
                atTop = nil
                result.top = true
            }
        }
        result.messages += report(phases)
        for key in phases.keys { contacts[key] = nil }
        if deciding && cancelled { deciding = false }
        if deciding { lifting = true }
        if deciding && contacts.isEmpty {
            deciding = false
            result.tap = !spoiled
        }
        return result
    }

    /// Called again and again while a finger is down.
    mutating func waited(active: Bool, now: TimeInterval) -> Result {
        var result = Result()
        if let top = atTop, let place = contacts[top.key]?.place, top.tap.isForWindows(at: place, now: now) {
            result.messages += letTopGo(active: active)
        }
        guard deciding else { return result }
        if lifting {
            if now - decidingSince > 2 * Self.hold { spoiled = true }
        } else if now - decidingSince > Self.hold {
            result.messages += giveToWindows(active: active)
        }
        return result
    }

    /// Windows forgets silent fingers, so those that rest are told again.
    func still() -> [[Report]] { report([:]) }

    /// Takes everything back that Windows knows about.
    mutating func cancel() -> [[Report]] {
        atTop = nil
        var phases: [Key: UInt8] = [:]
        for (key, contact) in contacts where contact.sent { phases[key] = 3 }
        let messages = phases.isEmpty ? [] : report(phases)
        for key in phases.keys { contacts[key]?.sent = false }
        return messages
    }

    /// The Pencil came down: what the fingers do is no tap and no touch.
    mutating func penCame() -> [[Report]] {
        deciding = false
        return cancel()
    }

    // MARK: inside

    private func slid(_ key: Key) -> CGFloat {
        guard let contact = contacts[key] else { return 0 }
        return hypot(contact.place.x - contact.start.x, contact.place.y - contact.start.y)
    }

    /// Windows gets the finger from where it came down, and then where it is now.
    private mutating func letTopGo(active: Bool) -> [[Report]] {
        guard let top = atTop, let place = contacts[top.key]?.place else { return [] }
        atTop = nil
        contacts[top.key]?.place = top.tap.start
        var messages = press([top.key], active: active)
        contacts[top.key]?.place = place
        if !messages.isEmpty && place != top.tap.start { messages += report([:]) }
        return messages
    }

    /// It was no tap, so Windows gets the fingers that are still down.
    private mutating func giveToWindows(active: Bool) -> [[Report]] {
        deciding = false
        return press(Array(contacts.keys), active: active)
    }

    private mutating func press(_ keys: [Key], active: Bool) -> [[Report]] {
        guard active else { return [] }
        var pressed: [Key: UInt8] = [:]
        for key in keys {
            guard let contact = contacts[key], contact.onPicture, !contact.sent else { continue }
            contacts[key]?.sent = true
            pressed[key] = 0
        }
        return pressed.isEmpty ? [] : report(pressed)
    }

    /// Every message lists all fingers; those without a phase just stay or move.
    private func report(_ phases: [Key: UInt8]) -> [[Report]] {
        let fingers = contacts.filter { $0.value.sent }
            .map { Report(id: $0.value.id, phase: phases[$0.key] ?? 1, place: $0.value.place) }
            .sorted { $0.id < $1.id }
        return fingers.isEmpty ? [] : [fingers]
    }

    private func freeID() -> UInt8? {
        let used = Set(contacts.values.map { $0.id })
        return (UInt8(0)..<UInt8(10)).first { !used.contains($0) }
    }
}

/// A finger, Pencil or click that came down at the top edge while the bar is hidden: a quick tap there shows
/// the bar, everything else is for Windows.
struct TopTap {
    static let hold: TimeInterval = 0.4
    static let reach: CGFloat = 12

    let start: CGPoint
    let since: TimeInterval

    func isForWindows(at place: CGPoint, now: TimeInterval) -> Bool {
        now - since > Self.hold || hypot(place.x - start.x, place.y - start.y) > Self.reach
    }
}

/// Keeps back what the Pencil does at the top edge until it is clear whom it is for. No point of a line is lost.
struct HeldPen<Sample> {
    private let tap: TopTap
    private var place: CGPoint
    private var samples: [Sample]

    init(_ first: Sample, at place: CGPoint, now: TimeInterval) {
        tap = TopTap(start: place, since: now)
        self.place = place
        samples = [first]
    }

    /// Everything so far once it is for Windows, else nil.
    mutating func add(_ sample: Sample, at place: CGPoint, now: TimeInterval) -> [Sample]? {
        self.place = place
        samples.append(sample)
        return waited(now: now)
    }

    func waited(now: TimeInterval) -> [Sample]? {
        tap.isForWindows(at: place, now: now) ? samples : nil
    }
}
