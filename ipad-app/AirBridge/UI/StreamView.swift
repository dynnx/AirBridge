import AVFoundation
import UIKit

/// Shows the PC's picture and turns everything done on it into messages for the PC.
///
/// Nothing leaves this view unless the PC allows it (`allowed`) and the person has not switched touch
/// off in the bar (`switchedOn`). Three fingers tapped together belong to the app, not to Windows.
final class StreamView: UIView, UIPointerInteractionDelegate, UIPencilInteractionDelegate {
    var onInput: ((AppModel.InputEvent) -> Void)?
    var onThreeFingerTap: (() -> Void)?
    var onKeyboardClosed: (() -> Void)?
    var onEraser: ((Bool) -> Void)?

    private let videoLayer: AVSampleBufferDisplayLayer
    private let keyboard = SoftKeyboardView()
    private var map = PictureMap()
    private var keyboardHeight: CGFloat = 0
    private var keyboardWanted = false
    private var timer: Timer?

    private(set) var allowed = false
    private(set) var switchedOn = true
    private var active: Bool { allowed && switchedOn }

    // fingers
    private var fingers = FingerTracker<ObjectIdentifier>()

    // the top edge, where a tap shows the hidden bar
    var onTopTap: (() -> Void)?
    var barHidden = false
    private var topPen: HeldPen<Pen>?
    private var topStart = CGPoint.zero
    private var topClick: CGPoint?
    private var strip: CGRect? {
        barHidden ? BarRules.strip(glass: bounds, picture: map.picture) : nil
    }
    private var fingersSentAt: TimeInterval = 0

    // Pencil
    private enum PenState { case away, hovering, down, lifted }
    private struct Pen {
        var x: UInt16 = 0
        var y: UInt16 = 0
        var pressure: UInt16 = 0
        var tiltX: Int8 = 0
        var tiltY: Int8 = 0
    }
    private var penState = PenState.away
    private var penTouch: ObjectIdentifier?
    private var pen = Pen()
    private var penSentAt: TimeInterval = 0
    private var eraser = false
    private var barrel = false

    // mouse and trackpad
    private var buttons: UInt8 = 0
    private var pointerPlace = CGPoint.zero
    private var pointerSentAt: TimeInterval = 0
    private var scrollRest = CGPoint.zero

    // keys
    private var heldKeys: Set<UInt16> = []
    private var keysSentAt: TimeInterval = 0

    init(videoLayer: AVSampleBufferDisplayLayer) {
        self.videoLayer = videoLayer
        super.init(frame: .zero)
        backgroundColor = .black
        clipsToBounds = true
        isMultipleTouchEnabled = true
        layer.addSublayer(videoLayer)
        keyboard.stream = self
        keyboard.frame = CGRect(x: 0, y: 0, width: 1, height: 1)
        addSubview(keyboard)
        addRecognizers()
        addInteraction(UIPointerInteraction(delegate: self))
        let pencil = UIPencilInteraction()
        pencil.delegate = self
        addInteraction(pencil)
        observe()
        isAccessibilityElement = true
        accessibilityTraits = [.image, .allowsDirectInteraction]
        accessibilityLabel = String(localized: "Screen of the PC")
    }

    required init?(coder: NSCoder) {
        fatalError("not used")
    }

    // MARK: set from SwiftUI

    func update(allowed: Bool, switchedOn: Bool, video: CGSize, fill: Bool, keyboard wanted: Bool) {
        let wasActive = active
        if wasActive && !(allowed && switchedOn) { releaseAll() }
        self.allowed = allowed
        self.switchedOn = switchedOn
        if wasActive != active {
            for interaction in interactions {
                (interaction as? UIPointerInteraction)?.invalidate()
            }
        }
        if map.video != video || map.fill != fill {
            map.video = video
            map.fill = fill
            placeVideo(animated: false)
        }
        if wanted != keyboardWanted {
            keyboardWanted = wanted
            // not during SwiftUI's update: it makes UIKit lay out the window
            DispatchQueue.main.async { [weak self] in self?.applyKeyboard() }
        }
    }

    func close() {
        releaseAll()
        timer?.invalidate()
        timer = nil
        keyboardWanted = false
        _ = keyboard.resignFirstResponder()
        _ = resignFirstResponder()
    }

    // MARK: layout

    override func layoutSubviews() {
        super.layoutSubviews()
        placeVideo(animated: false)
    }

    private func placeVideo(animated: Bool) {
        var area = bounds
        area.size.height = max(0, area.height - keyboardHeight)
        map.area = area
        CATransaction.begin()
        CATransaction.setDisableActions(!animated)
        CATransaction.setAnimationDuration(0.25)
        videoLayer.videoGravity = map.fill ? .resizeAspectFill : .resizeAspect
        videoLayer.frame = area
        CATransaction.commit()
    }

    // MARK: life

    private func observe() {
        let center = NotificationCenter.default
        center.addObserver(self, selector: #selector(resigned), name: UIApplication.willResignActiveNotification,
                           object: nil)
        center.addObserver(self, selector: #selector(becameActive), name: UIApplication.didBecomeActiveNotification,
                           object: nil)
        center.addObserver(self, selector: #selector(keyboardMoves(_:)),
                           name: UIResponder.keyboardWillChangeFrameNotification, object: nil)
        center.addObserver(self, selector: #selector(keyboardHides),
                           name: UIResponder.keyboardWillHideNotification, object: nil)
    }

    override func didMoveToWindow() {
        super.didMoveToWindow()
        guard window != nil else {
            releaseAll()
            return
        }
        DispatchQueue.main.async { [weak self] in self?.applyKeyboard() }
    }

    @objc private func resigned() {
        releaseAll()
    }

    @objc private func becameActive() {
        applyKeyboard()
    }

    /// Whoever is first responder gets the keys: this view for a real keyboard, the other one to have
    /// the on-screen keyboard shown.
    private func applyKeyboard() {
        guard window != nil else { return }
        if keyboardWanted {
            if !keyboard.isFirstResponder { _ = keyboard.becomeFirstResponder() }
        } else if !isFirstResponder {
            _ = becomeFirstResponder()
        }
    }

    /// The person closed the on-screen keyboard with its own key.
    func keyboardClosed() {
        guard keyboardWanted, window != nil else { return }
        guard UIApplication.shared.applicationState == .active else { return }
        keyboardWanted = false
        onKeyboardClosed?()
        DispatchQueue.main.async { [weak self] in self?.applyKeyboard() }
    }

    @objc private func keyboardMoves(_ note: Notification) {
        guard let window = window,
              let value = note.userInfo?[UIResponder.keyboardFrameEndUserInfoKey] as? NSValue else { return }
        let frame = convert(value.cgRectValue, from: window.screen.coordinateSpace)
        // a floating or split keyboard leaves the picture where it is
        let docked = frame.maxY >= bounds.maxY - 2 && frame.width >= bounds.width * 0.9
        setKeyboardHeight(docked ? max(0, bounds.maxY - frame.minY) : 0)
    }

    @objc private func keyboardHides() {
        setKeyboardHeight(0)
    }

    private func setKeyboardHeight(_ height: CGFloat) {
        guard abs(height - keyboardHeight) > 0.5 else { return }
        keyboardHeight = height
        placeVideo(animated: !UIAccessibility.isReduceMotionEnabled)
    }

    // MARK: sending

    private func send(_ event: AppModel.InputEvent) {
        if allowed { onInput?(event) }
    }

    /// Lifts everything that Windows believes to be held down.
    func releaseAll() {
        cancelFingers()
        releasePen()
        topClick = nil
        if buttons != 0 {
            buttons = 0
            sendPointer()
        }
        releaseKeys()
        barrel = false
        keyboard.clearLatches()
    }

    /// Runs only while something is held: Windows forgets silent fingers and pens, and the PC releases
    /// everything after 1.5 s without input.
    private func startTimer() {
        guard timer == nil, window != nil else { return }
        let new = Timer(timeInterval: 0.05, target: self, selector: #selector(tick), userInfo: nil, repeats: true)
        RunLoop.main.add(new, forMode: .common)
        timer = new
    }

    @objc private func tick() {
        let now = CACurrentMediaTime()
        sendFingers(fingers.waited(active: active, now: now).messages)
        if now - fingersSentAt > 0.04 { sendFingers(fingers.still()) }
        if let samples = topPen?.waited(now: now) { giveToWindows(samples) }
        switch penState {
        case .lifted:
            // iPads without Pencil hover never say that the Pencil went away
            if now - penSentAt > 0.12 { releasePen() }
        case .hovering, .down:
            if now - penSentAt > 0.04 { sendPen(phase: penState == .down ? 1 : 3) }
        case .away:
            break
        }
        if buttons != 0 && now - pointerSentAt > 0.2 { sendPointer() }
        repeatKeys(now)
        if fingers.isEmpty && topPen == nil && penState == .away && buttons == 0 && heldKeys.isEmpty {
            timer?.invalidate()
            timer = nil
        }
    }

    // MARK: touches

    override func touchesBegan(_ touches: Set<UITouch>, with event: UIEvent?) {
        var direct: [UITouch] = []
        for touch in touches {
            switch touch.type {
            case .direct: direct.append(touch)
            case .pencil: penBegan(touch)
            case .indirectPointer:
                clickBegan(touch)
                pointerMoved(touch, event, up: false)
            default: break
            }
        }
        if !direct.isEmpty { fingersBegan(direct) }
        startTimer()
    }

    override func touchesMoved(_ touches: Set<UITouch>, with event: UIEvent?) {
        var direct: [UITouch] = []
        for touch in touches {
            switch touch.type {
            case .direct: direct.append(touch)
            case .pencil: penMoved(touch, event)
            case .indirectPointer: pointerMoved(touch, event, up: false)
            default: break
            }
        }
        if !direct.isEmpty { fingersMoved(direct) }
    }

    override func touchesEnded(_ touches: Set<UITouch>, with event: UIEvent?) {
        finish(touches, event, cancelled: false)
    }

    override func touchesCancelled(_ touches: Set<UITouch>, with event: UIEvent?) {
        finish(touches, event, cancelled: true)
    }

    private func finish(_ touches: Set<UITouch>, _ event: UIEvent?, cancelled: Bool) {
        var direct: [UITouch] = []
        for touch in touches {
            switch touch.type {
            case .direct: direct.append(touch)
            case .pencil: penEnded(touch, cancelled: cancelled)
            case .indirectPointer:
                clickEnded(touch, cancelled: cancelled)
                pointerMoved(touch, event, up: true)
            default: break
            }
        }
        if !direct.isEmpty { fingersEnded(direct, cancelled: cancelled) }
    }

    // MARK: fingers

    private func fingersBegan(_ touches: [UITouch]) {
        let new = touches.map { touch -> (key: ObjectIdentifier, place: CGPoint, onPicture: Bool) in
            let place = touch.location(in: self)
            return (key: ObjectIdentifier(touch), place: place, onPicture: map.contains(place))
        }
        sendFingers(fingers.began(new, active: active, penDown: penState == .down || topPen != nil,
                                  top: strip, now: CACurrentMediaTime()).messages)
    }

    private func fingersMoved(_ touches: [UITouch]) {
        sendFingers(fingers.moved(places(touches), active: active, now: CACurrentMediaTime()).messages)
    }

    private func fingersEnded(_ touches: [UITouch], cancelled: Bool) {
        let result = fingers.ended(places(touches), cancelled: cancelled, active: active, now: CACurrentMediaTime())
        sendFingers(result.messages)
        if result.tap { onThreeFingerTap?() }
        if result.top { onTopTap?() }
    }

    private func places(_ touches: [UITouch]) -> [(key: ObjectIdentifier, place: CGPoint)] {
        touches.map { (key: ObjectIdentifier($0), place: $0.location(in: self)) }
    }

    private func sendFingers(_ messages: [[FingerTracker<ObjectIdentifier>.Report]]) {
        for message in messages {
            fingersSentAt = CACurrentMediaTime()
            send(.touch(message.map { report in
                let at = map.numbers(report.place)
                return AppModel.Finger(id: report.id, phase: report.phase, x: at.x, y: at.y)
            }))
        }
    }

    private func cancelFingers() {
        sendFingers(fingers.cancel())
    }

    // MARK: Pencil

    private func penBegan(_ touch: UITouch) {
        guard penTouch == nil else { return }
        sendFingers(fingers.penCame())
        let place = touch.preciseLocation(in: self)
        if let strip = strip, strip.contains(place) {
            releasePen()                    // it may have been hovering
            penTouch = ObjectIdentifier(touch)
            takePen(from: touch)
            topStart = place
            topPen = HeldPen(pen, at: place, now: CACurrentMediaTime())
            return
        }
        guard active, map.contains(place) else { return }
        penTouch = ObjectIdentifier(touch)
        penState = .down
        takePen(from: touch)
        sendPen(phase: 0)
    }

    private func penMoved(_ touch: UITouch, _ event: UIEvent?) {
        guard penTouch == ObjectIdentifier(touch), penState == .down || topPen != nil else { return }
        // the Pencil is measured more often than the screen is drawn
        let samples = event?.coalescedTouches(for: touch) ?? [touch]
        for sample in samples {
            takePen(from: sample)
            if topPen == nil {
                if penState == .down { sendPen(phase: 1) }
            } else if let all = topPen?.add(pen, at: sample.preciseLocation(in: self), now: CACurrentMediaTime()) {
                giveToWindows(all)
            }
        }
    }

    private func penEnded(_ touch: UITouch, cancelled: Bool) {
        guard penTouch == ObjectIdentifier(touch) else { return }
        penTouch = nil
        if topPen != nil {
            takePen(from: touch)
            let all = topPen?.add(pen, at: touch.preciseLocation(in: self), now: CACurrentMediaTime())
            topPen = nil
            if cancelled { return }
            guard let all = all else {
                onTopTap?()
                return
            }
            giveToWindows(all)
        }
        guard penState == .down else { return }
        takePen(from: touch)
        pen.pressure = 0
        penState = .lifted
        sendPen(phase: 2)
    }

    /// It was no tap at the top, so Windows gets the whole line from its start.
    private func giveToWindows(_ samples: [Pen]) {
        topPen = nil
        guard active, let first = samples.first else { return }
        guard map.contains(topStart) else { return }
        let last = pen
        penState = .down
        pen = first
        sendPen(phase: 0)
        for sample in samples.dropFirst() {
            pen = sample
            sendPen(phase: 1)
        }
        pen = last
    }

    private func takePen(from touch: UITouch) {
        let at = map.numbers(touch.preciseLocation(in: self))
        pen.x = at.x
        pen.y = at.y
        let part = touch.maximumPossibleForce > 0 ? touch.force / touch.maximumPossibleForce : 0.5
        // ordinary writing uses only the lowest quarter of the Pencil's range
        let felt = pow(min(max(part, 0), 1), 0.6)
        pen.pressure = UInt16(max(1, (felt * 1024).rounded()))
        setTilt(altitude: touch.altitudeAngle, azimuth: touch.azimuthAngle(in: self))
    }

    private func setTilt(altitude: CGFloat, azimuth: CGFloat) {
        let steep = tan(min(max(altitude, 0.01), CGFloat.pi / 2 - 0.0001))
        let x = atan2(cos(azimuth), steep) * 180 / CGFloat.pi
        let y = atan2(sin(azimuth), steep) * 180 / CGFloat.pi
        pen.tiltX = Int8(min(max(x, -90), 90).rounded())
        pen.tiltY = Int8(min(max(y, -90), 90).rounded())
    }

    private func sendPen(phase: UInt8) {
        penSentAt = CACurrentMediaTime()
        let held: UInt8 = (barrel ? 1 : 0) | (eraser ? 2 : 0)
        send(.pen(phase: phase, buttons: held, x: pen.x, y: pen.y, pressure: pen.pressure,
                  tiltX: pen.tiltX, tiltY: pen.tiltY))
    }

    private func releasePen() {
        topPen = nil
        if penState == .away { return }
        pen.pressure = 0
        if penState == .down { sendPen(phase: 2) }
        penState = .away
        sendPen(phase: 4)
    }

    @objc private func pencilHovers(_ hover: UIHoverGestureRecognizer) {
        guard penState != .down, topPen == nil else { return }
        let place = hover.location(in: self)
        switch hover.state {
        case .began, .changed:
            guard active, map.contains(place) else {
                releasePen()
                return
            }
            let at = map.numbers(place)
            pen.x = at.x
            pen.y = at.y
            pen.pressure = 0
            if #available(iOS 16.4, *) {
                setTilt(altitude: hover.altitudeAngle, azimuth: hover.azimuthAngle(in: self))
            }
            penState = .hovering
            sendPen(phase: 3)
            startTimer()
        case .ended, .cancelled, .failed:
            releasePen()
        default:
            break
        }
    }

    func pencilInteractionDidTap(_ interaction: UIPencilInteraction) {
        guard active, UIPencilInteraction.preferredTapAction != .ignore else { return }
        eraser.toggle()
        onEraser?(eraser)
    }

    /// Squeezing an Apple Pencil Pro is the pen's side button, which is a right click in Windows.
    @available(iOS 17.5, *)
    func pencilInteraction(_ interaction: UIPencilInteraction, didReceiveSqueeze squeeze: UIPencilInteraction.Squeeze) {
        switch squeeze.phase {
        case .began: barrel = active
        case .ended, .cancelled: barrel = false
        default: break
        }
    }

    // MARK: mouse and trackpad

    private func addRecognizers() {
        let pointer = UIHoverGestureRecognizer(target: self, action: #selector(pointerHovers(_:)))
        pointer.allowedTouchTypes = [NSNumber(value: UITouch.TouchType.indirectPointer.rawValue)]
        let pencil = UIHoverGestureRecognizer(target: self, action: #selector(pencilHovers(_:)))
        pencil.allowedTouchTypes = [NSNumber(value: UITouch.TouchType.pencil.rawValue)]
        // no touches at all: only wheels and two fingers on a trackpad
        let scroll = UIPanGestureRecognizer(target: self, action: #selector(scrolls(_:)))
        scroll.allowedScrollTypesMask = .all
        scroll.allowedTouchTypes = [NSNumber(value: UITouch.TouchType.indirectPointer.rawValue)]
        scroll.maximumNumberOfTouches = 0
        let recognizers: [UIGestureRecognizer] = [pointer, pencil, scroll]
        for recognizer in recognizers {
            recognizer.cancelsTouchesInView = false
            recognizer.delaysTouchesBegan = false
            recognizer.delaysTouchesEnded = false
            addGestureRecognizer(recognizer)
        }
    }

    @objc private func pointerHovers(_ hover: UIHoverGestureRecognizer) {
        guard active, buttons == 0, hover.state == .began || hover.state == .changed else { return }
        pointerPlace = hover.location(in: self)
        sendPointer()
    }

    /// While Windows gets no clicks, one at the top shows the bar.
    private func clickBegan(_ touch: UITouch) {
        let place = touch.location(in: self)
        topClick = !active && strip?.contains(place) == true ? place : nil
    }

    private func clickEnded(_ touch: UITouch, cancelled: Bool) {
        guard let start = topClick else { return }
        topClick = nil
        let place = touch.location(in: self)
        if !cancelled && hypot(place.x - start.x, place.y - start.y) <= TopTap.reach { onTopTap?() }
    }

    private func pointerMoved(_ touch: UITouch, _ event: UIEvent?, up: Bool) {
        guard active else { return }
        pointerPlace = touch.location(in: self)
        if up {
            buttons = 0
        } else {
            // the lowest three bits mean left, right and middle here and in the message
            let mask = (event?.buttonMask.rawValue ?? 1) & 7
            buttons = mask == 0 ? 1 : UInt8(mask)
        }
        sendPointer()
    }

    private func sendPointer() {
        pointerSentAt = CACurrentMediaTime()
        let at = map.numbers(pointerPlace)
        send(.pointer(buttons: buttons, x: at.x, y: at.y))
    }

    @objc private func scrolls(_ pan: UIPanGestureRecognizer) {
        guard active else { return }
        switch pan.state {
        case .began, .changed:
            let way = pan.translation(in: self)
            pan.setTranslation(.zero, in: self)
            // 50 points are one notch (120); the rest is kept for the next event
            scrollRest.x -= way.x * 2.4
            scrollRest.y += way.y * 2.4
            let dx = min(max(scrollRest.x.rounded(.towardZero), -3000), 3000)
            let dy = min(max(scrollRest.y.rounded(.towardZero), -3000), 3000)
            guard dx != 0 || dy != 0 else { return }
            scrollRest.x -= dx
            scrollRest.y -= dy
            let at = map.numbers(pan.location(in: self))
            send(.scroll(dx: Int16(dx), dy: Int16(dy), x: at.x, y: at.y))
        default:
            scrollRest = .zero
        }
    }

    func pointerInteraction(_ interaction: UIPointerInteraction, styleFor region: UIPointerRegion) -> UIPointerStyle? {
        // Windows draws its own pointer into the picture
        active ? UIPointerStyle.hidden() : nil
    }

    // MARK: keys

    override var canBecomeFirstResponder: Bool { true }

    override var editingInteractionConfiguration: UIEditingInteractionConfiguration { .none }

    override func resignFirstResponder() -> Bool {
        releaseKeys()
        return super.resignFirstResponder()
    }

    override func pressesBegan(_ presses: Set<UIPress>, with event: UIPressesEvent?) {
        var others: Set<UIPress> = []
        for press in presses {
            if active, let usage = Self.usage(of: press) {
                keyDown(usage)
            } else {
                others.insert(press)
            }
        }
        if !others.isEmpty { super.pressesBegan(others, with: event) }
    }

    override func pressesEnded(_ presses: Set<UIPress>, with event: UIPressesEvent?) {
        let others = keysEnded(presses)
        if !others.isEmpty { super.pressesEnded(others, with: event) }
    }

    override func pressesCancelled(_ presses: Set<UIPress>, with event: UIPressesEvent?) {
        let others = keysEnded(presses)
        if !others.isEmpty { super.pressesCancelled(others, with: event) }
    }

    private func keysEnded(_ presses: Set<UIPress>) -> Set<UIPress> {
        var others: Set<UIPress> = []
        for press in presses {
            if let usage = Self.usage(of: press), heldKeys.contains(usage) {
                keyUp(usage)
            } else {
                others.insert(press)
            }
        }
        return others
    }

    private static func usage(of press: UIPress) -> UInt16? {
        guard let key = press.key else { return nil }
        let value = key.keyCode.rawValue
        return value > 3 && value <= 0xE7 ? UInt16(value) : nil
    }

    private func keyDown(_ usage: UInt16) {
        guard !heldKeys.contains(usage) else { return }
        heldKeys.insert(usage)
        send(.key(usage: usage, down: true))
        if heldKeys.count == 1 { keysSentAt = CACurrentMediaTime() }
        startTimer()
    }

    private func keyUp(_ usage: UInt16) {
        heldKeys.remove(usage)
        send(.key(usage: usage, down: false))
        // iPadOS may keep the end of a key to itself when it was pressed together with Command
        if usage == KeyCode.windows || usage == KeyCode.rightWindows {
            for key in heldKeys where !KeyCode.isModifier(key) {
                send(.key(usage: key, down: false))
            }
            heldKeys = heldKeys.filter { KeyCode.isModifier($0) }
        }
    }

    /// Says "still held" for every key, or the PC lets go of them. The PC makes the typing repeat itself.
    private func repeatKeys(_ now: TimeInterval) {
        guard !heldKeys.isEmpty, now - keysSentAt > 0.3 else { return }
        keysSentAt = now
        for key in heldKeys { send(.key(usage: key, down: true)) }
    }

    private func releaseKeys() {
        let keys = heldKeys
        heldKeys = []
        for key in keys { send(.key(usage: key, down: false)) }
    }

    // MARK: from the on-screen keyboard

    /// Presses and releases one key, with the modifiers chosen in the bar above the keyboard.
    func tapKey(_ usage: UInt16, with modifiers: [UInt16]) {
        guard active else { return }
        for modifier in modifiers { send(.key(usage: modifier, down: true)) }
        send(.key(usage: usage, down: true))
        send(.key(usage: usage, down: false))
        for modifier in modifiers.reversed() { send(.key(usage: modifier, down: false)) }
    }

    func typeText(_ text: String) {
        if active { send(.text(text)) }
    }

    /// A real keyboard's keys are sent as keys, so the text they make must not be sent too.
    var hardwareKeyHeld: Bool {
        heldKeys.contains { !KeyCode.isModifier($0) }
    }
}
