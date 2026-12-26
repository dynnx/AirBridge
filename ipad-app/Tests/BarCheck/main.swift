// Checks how fingers on the picture are divided between the app and Windows, and when the bar hides. On a Mac:
//   swiftc AirBridge/UI/FingerTracker.swift AirBridge/UI/BarRules.swift Tests/BarCheck/main.swift -o /tmp/barcheck
import CoreGraphics
import Foundation

var failures = 0
func check(_ what: String, _ right: Bool) {
    print((right ? "ok      " : "FAILED  ") + what)
    if !right { failures += 1 }
}

/// Plays fingers like StreamView does, with its 0.05 s timer, and remembers what Windows was told.
final class Hand {
    enum Step { case down([Int]), move(Int, CGFloat), up([Int]), lost([Int]), pen }
    var tracker = FingerTracker<Int>()
    var active = true, penDown = false, taps = 0
    var told: [(at: TimeInterval, fingers: [FingerTracker<Int>.Report])] = []
    var places: [Int: CGPoint] = [:]
    var strip: CGRect?, tops = 0, onPicture = true
    var starts: [Int: CGPoint] = [:]     // where a finger comes down, if not in the middle

    func play(_ steps: [(TimeInterval, Step)], until end: TimeInterval = 3) -> Hand {
        var rest = steps, now: TimeInterval = 0
        for tick in 0...Int(end * 100) {
            now = Double(tick) / 100
            while let next = rest.first, next.0 <= now + 0.0001 { rest.removeFirst(); take(next.1, now) }
            if tick % 5 == 0 { add(tracker.waited(active: active, now: now), now) }
        }
        return self
    }
    private func take(_ step: Step, _ now: TimeInterval) {
        switch step {
        case .down(let keys):
            for key in keys { places[key] = starts[key] ?? CGPoint(x: 100 + key * 80, y: 300) }
            add(tracker.began(keys.map { ($0, places[$0]!, onPicture) }, active: active, penDown: penDown,
                              top: strip, now: now), now)
        case .move(let key, let by):
            places[key]!.x += by
            add(tracker.moved([(key, places[key]!)], active: active, now: now), now)
        case .up(let keys): add(tracker.ended(keys.map { ($0, places[$0]!) }, cancelled: false, active: active, now: now), now)
        case .lost(let keys): add(tracker.ended(keys.map { ($0, places[$0]!) }, cancelled: true, active: active, now: now), now)
        case .pen: told += tracker.penCame().map { (now, $0) }
        }
    }
    private func add(_ result: FingerTracker<Int>.Result, _ now: TimeInterval) {
        told += result.messages.map { (now, $0) }
        if result.tap { taps += 1 }
        if result.top { tops += 1 }
    }
    func count(_ phase: UInt8) -> Int { told.flatMap { $0.fingers }.filter { $0.phase == phase }.count }
    /// A press that Windows saw end normally, which is a click.
    var clicks: Int { count(2) }
    /// Everything put down was lifted or taken back.
    var clean: Bool { count(0) == count(2) + count(3) && tracker.isEmpty }
}

// the app's own tap
var h = Hand().play([(0, .down([1, 2, 3])), (0.1, .up([1, 2, 3]))])
check("three together are the app's tap", h.taps == 1 && h.told.isEmpty)
h = Hand().play([(0, .down([1])), (0.2, .down([2])), (0.4, .down([3])), (0.5, .up([1])), (0.55, .up([2, 3]))])
check("fingers may come 0.4 s apart", h.taps == 1)
check("... and leave no click in Windows", h.clicks == 0 && h.clean)
h = Hand().play([(0, .down([1, 2, 3])), (0.05, .move(1, 25)), (0.1, .up([1, 2, 3]))])
check("a finger may slide 25 points", h.taps == 1 && h.told.isEmpty)
h = Hand().play([(0, .down([1, 2, 3])), (0.4, .up([1, 2, 3]))])
check("a slow tap of 0.4 s counts", h.taps == 1 && h.told.isEmpty)
h = Hand().play([(0, .down([1, 2, 3])), (0.1, .up([1])), (0.15, .move(2, 60)), (0.2, .up([2, 3]))])
check("sliding off while lifting leaves no click", h.clicks == 0 && h.clean)
h = Hand().play([(0, .down([1, 2, 3])), (0.3, .up([1])), (0.6, .up([2, 3]))])
check("lifting one after another leaves no click", h.clicks == 0 && h.clean && h.taps == 1)
h = Hand(); h.active = false
_ = h.play([(0, .down([1])), (0.3, .down([2, 3])), (0.4, .up([1, 2, 3]))])
check("works while touch is off, and tells Windows nothing", h.taps == 1 && h.told.isEmpty)
h = Hand().play([(0, .down([1, 2, 3])), (0.1, .up([1, 2, 3])), (0.5, .down([4])), (0.6, .up([4]))])
check("the next single tap is a click again", h.taps == 1 && h.clicks == 1 && h.clean)
h = Hand().play([(0, .down([1, 2, 3])), (0.1, .up([1])), (0.15, .move(2, 60)), (0.2, .up([2, 3])),
                 (0.6, .down([4])), (0.7, .up([4]))])
check("also after a tap that slid away", h.clicks == 1 && h.clean)

// Windows' own gestures
h = Hand().play([(0, .down([1, 2, 3])), (0.05, .move(1, 40)), (0.06, .move(2, 40)), (0.2, .move(3, 90)), (0.4, .up([1, 2, 3]))])
check("three fingers that swipe go to Windows", h.taps == 0 && h.count(0) == 3 && h.clicks == 3 && h.clean)
check("... as soon as they moved 30 points", (h.told.first?.at ?? 9) < 0.06)
h = Hand().play([(0, .down([1, 2, 3])), (1.5, .up([1, 2, 3]))])
check("three fingers held go to Windows", h.taps == 0 && h.count(0) == 3 && h.clean && h.told[0].at <= 0.55)
h = Hand().play([(0, .down([1])), (0.05, .move(1, 60)), (0.3, .down([2, 3])), (0.4, .up([1, 2, 3]))])
check("a finger that was already dragging makes no tap", h.taps == 0 && h.clean)
h = Hand().play([(0, .down([1])), (0.7, .down([2, 3])), (0.8, .up([1, 2, 3]))])
check("two fingers joining a resting one make no tap", h.taps == 0 && h.clean)
h = Hand().play([(0, .down([1, 2, 3])), (0.05, .down([4])), (0.2, .up([1, 2, 3, 4]))])
check("four fingers go to Windows", h.taps == 0 && h.count(0) == 4 && h.clean)
h = Hand().play([(0, .down([1])), (0.1, .up([1]))])
check("one finger clicks at once", h.told[0].at == 0 && h.clicks == 1 && h.clean)
h = Hand().play([(0, .down([1])), (0.02, .down([2])), (0.1, .up([1])), (0.12, .up([2]))])
check("two fingers tap in Windows", h.taps == 0 && h.clicks == 2 && h.clean)
h = Hand().play([(0, .down([1])), (0.3, .down([2])), (0.35, .down([3])), (0.4, .lost([1, 2, 3]))])
check("fingers taken by iPadOS make no tap and no click", h.taps == 0 && h.clicks == 0 && h.clean)
h = Hand().play([(0, .down([1, 2])), (0.1, .pen), (0.3, .up([1, 2]))])
check("the Pencil takes the fingers back", h.clicks == 0 && h.clean)

// a tap at the top edge
let glass = CGRect(x: 0, y: 0, width: 1194, height: 834)
let strip = BarRules.strip(glass: glass, picture: glass)
func top(_ steps: [(TimeInterval, Hand.Step)], x: CGFloat = 500, y: CGFloat = 10, hidden: Bool = true, active: Bool = true,
         onPicture: Bool = true) -> Hand {
    let hand = Hand()
    hand.strip = hidden ? strip : nil
    hand.active = active
    hand.onPicture = onPicture
    hand.starts = [1: CGPoint(x: x, y: y)]
    return hand.play(steps)
}
let quick: [(TimeInterval, Hand.Step)] = [(0, .down([1])), (0.1, .up([1]))]
h = top(quick)
check("a tap at the top shows the bar and Windows hears nothing", h.tops == 1 && h.told.isEmpty)
h = top([(0, .down([1])), (0.05, .move(1, 10)), (0.35, .up([1]))])
check("... also a little slow and shaky", h.tops == 1 && h.told.isEmpty)
h = top(quick, active: false)
check("... also while touch is off", h.tops == 1 && h.told.isEmpty)
h = top(quick, onPicture: false)
check("... also on a black bar", h.tops == 1 && h.told.isEmpty)
h = top(quick, y: 30)
check("a tap below the strip is a click", h.tops == 0 && h.clicks == 1 && h.clean)
h = top(quick, x: 1194 - 140)
check("the window buttons at the right get their click", h.tops == 0 && h.clicks == 1 && h.told[0].at == 0)
h = top(quick, hidden: false)
check("with the bar showing the strip is Windows' own", h.tops == 0 && h.clicks == 1 && h.told[0].at == 0)
h = top([(0, .down([1])), (0.1, .move(1, 20)), (0.2, .move(1, 100)), (0.5, .up([1]))])
check("a drag from the top goes to Windows from its start", h.tops == 0 && h.clicks == 1 && h.clean
      && h.told[0].fingers.first == .init(id: 0, phase: 0, place: CGPoint(x: 500, y: 10))
      && h.told.count > 1 && h.told[1].fingers.first == .init(id: 0, phase: 1, place: CGPoint(x: 520, y: 10)))
h = top([(0, .down([1])), (1.5, .up([1]))])
check("a long press at the top goes to Windows", h.tops == 0 && h.count(0) == 1 && h.clicks == 1 && h.told[0].at <= 0.46)
h = top([(0, .down([1])), (0.1, .down([2])), (0.2, .up([1])), (0.22, .up([2]))])
check("with a second finger both go to Windows", h.tops == 0 && h.count(0) == 2 && h.clicks == 2 && h.clean)
h = top([(0, .down([1])), (0.1, .down([2])), (0.2, .down([3])), (0.3, .up([1, 2, 3]))])
check("three fingers from the top still show the bar without a click", h.taps == 1 && h.tops == 0 && h.clicks == 0 && h.clean)
h = top([(0, .down([1])), (0.1, .lost([1]))])
check("a touch taken by iPadOS does nothing", h.tops == 0 && h.told.isEmpty)
h = top([(0, .down([1])), (0.1, .pen), (0.2, .up([1]))])
check("a hand under the Pencil does nothing", h.tops == 0 && h.told.isEmpty)
h = top([(0, .down([1])), (0.1, .up([1])), (0.5, .down([2])), (0.6, .up([2]))])
check("the next tap elsewhere is a click", h.tops == 1 && h.clicks == 1 && h.clean)
let narrow = BarRules.strip(glass: glass, picture: CGRect(x: 197, y: 0, width: 800, height: 834))
check("the window buttons count from the picture's edge", narrow.maxX == 997 - 150 && narrow.height == 24)
let wide = BarRules.strip(glass: glass, picture: CGRect(x: -100, y: 0, width: 1394, height: 834))
check("... and from the glass when the picture is cut off", wide.maxX == 1194 - 150)

// the Pencil at the top edge
var held = HeldPen(0, at: CGPoint(x: 500, y: 10), now: 0)
check("a resting Pencil is kept back", held.add(1, at: CGPoint(x: 505, y: 10), now: 0.1) == nil && held.waited(now: 0.3) == nil)
check("a line goes to Windows whole", held.add(2, at: CGPoint(x: 520, y: 10), now: 0.2) == [0, 1, 2])
check("a held Pencil goes to Windows", HeldPen(0, at: .zero, now: 0).waited(now: 0.45) == [0])

// anything at all: Windows must always get a proper story of every finger
var random = SystemRandomNumberGenerator()
var broken = 0
for _ in 0..<20_000 {
    var steps: [(TimeInterval, Hand.Step)] = [], down: Set<Int> = [], now = 0.0
    for key in 1...Int.random(in: 1...12, using: &random) {
        now += Double.random(in: 0...0.3, using: &random)
        down.insert(key); steps.append((now, .down([key])))
        if Bool.random(using: &random), let one = down.randomElement() { steps.append((now, .move(one, CGFloat.random(in: -50...50)))) }
        if Int.random(in: 0...9) == 0 { steps.append((now, .pen)) }
        while let one = down.randomElement(), Bool.random(using: &random) {
            down.remove(one); steps.append((now + 0.01, Int.random(in: 0...5) == 0 ? .lost([one]) : .up([one])))
            now += 0.02
        }
    }
    now += 0.5
    for key in down { steps.append((now, .up([key]))) }
    let hand = Hand()
    if Bool.random(using: &random) { hand.strip = CGRect(x: 0, y: 0, width: 1000, height: 24) }
    for key in 1...12 where Bool.random(using: &random) {
        hand.starts[key] = CGPoint(x: CGFloat.random(in: 0...1100), y: CGFloat.random(in: 0...40))
    }
    hand.active = Int.random(in: 0...4) > 0
    _ = hand.play(steps, until: now + 0.2)
    var held: Set<UInt8> = [], good = hand.clean && (hand.active || hand.told.isEmpty)
    for message in hand.told {
        if Set(message.fingers.map { $0.id }).count != message.fingers.count { good = false }
        if !held.isSubset(of: Set(message.fingers.map { $0.id })) { good = false }
        for finger in message.fingers {
            if (finger.phase == 0) == held.contains(finger.id) { good = false }
            if finger.phase == 0 { held.insert(finger.id) }
            if finger.phase > 1 { held.remove(finger.id) }
        }
    }
    if !good || !held.isEmpty { broken += 1 }
}
check("20000 random hands: every finger goes down once and ends once", broken == 0)

// the bar
func delay(_ shown: Bool = true, on: Bool = true, vo: Bool = false, press: Bool = false, first: Bool = false) -> TimeInterval? {
    BarRules.hideDelay(shown: shown, onScreen: on, voiceOver: vo, pressing: press, firstShow: first)
}
check("the bar stays 6 s the first time", delay(first: true) == 6)
check("the bar stays 3 s after that", delay() == 3)
check("the bar stays while a button is pressed", delay(press: true) == nil && delay(press: true, first: true) == nil)
check("the bar stays with VoiceOver", delay(vo: true) == nil)
check("the time does not run while paused or reconnecting", delay(on: false, first: true) == nil)
check("a hidden bar needs no time", delay(false) == nil)
check("a second quick tap at the top presses nothing", !BarRules.takesPress(afterTop: 0.2))
check("a real press soon after works", BarRules.takesPress(afterTop: 0.5))

print(failures == 0 ? "all right" : "\(failures) failed")
exit(failures == 0 ? 0 : 1)
