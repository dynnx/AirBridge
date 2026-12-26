import AVFoundation
import SwiftUI

/// The PC's picture, with a small bar that stays out of the way.
struct LiveView: View {
    @EnvironmentObject private var model: AppModel
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.accessibilityVoiceOverEnabled) private var voiceOver
    @AppStorage("pictureFill") private var fill = false
    @State private var touchOn = true
    @State private var keyboard = false
    @State private var barShown = true
    @State private var barUse = 0               // counts up with each use, which keeps the bar a little longer
    @State private var pressing = 0             // buttons of the bar with a finger on them
    @State private var topTapped = Date.distantPast
    @State private var firstTime = true
    @State private var leaving = false
    @State private var notice: LocalizedStringKey?
    @State private var noticeUse = 0
    @State private var pcName = ""
    @State private var sharing = false

    var body: some View {
        ZStack(alignment: .top) {
            Color.black
            StreamSurface(layer: model.videoLayer, allowed: touchAllowed, switchedOn: inputWanted,
                          video: videoSize, fill: fill, barHidden: controlsOnScreen && !barVisible, keyboard: $keyboard,
                          onInput: { model.send($0) }, onThreeFingerTap: toggleBar, onTopTap: topTap,
                          onEraser: { show($0 ? "Pencil: eraser" : "Pencil: pen") })
            stateOverlay
            controls
        }
        .onDrop(of: [.data], isTargeted: nil, perform: dropped)
        .sheet(isPresented: $sharing) { ShareView().environmentObject(model) }
        .ignoresSafeArea()
        .statusBarHidden(true)
        // a hidden home indicator would switch the deferral off, so while touching it is only dimmed
        .persistentSystemOverlays(touchAllowed ? .automatic : .hidden)
        .defersSystemGestures(on: touchAllowed ? .all : [])
        .onAppear(perform: rememberName)
        .onChange(of: model.liveState?.pcName) { _ in rememberName() }
        .onChange(of: touchAllowed) { allowed in
            if !allowed { keyboard = false }
        }
        .task(id: barTime) { await hideBarLater() }
        .task(id: noticeUse) { await hideNoticeLater() }
    }

    // MARK: state

    private var touchAllowed: Bool { model.liveState?.touchAllowed ?? false }
    private var paused: Bool { model.liveState?.paused ?? false }
    private var waitingTitle: LocalizedStringKey {
        pcName.isEmpty ? "Connecting to your PC" : "Reconnecting to \(pcName)"
    }

    /// The model keeps the last picture for a while after the connection was lost.
    private var reconnecting: Bool {
        guard model.screen == .live else { return false }
        if model.liveState == nil { return true }
        guard let pc = model.pcs.first(where: { $0.live }) else { return false }
        return !pc.connected
    }

    private var inputWanted: Bool { touchOn && !paused && !reconnecting && !leaving }
    private var barVisible: Bool { barShown || voiceOver }

    private var videoSize: CGSize {
        CGSize(width: model.liveState?.width ?? 0, height: model.liveState?.height ?? 0)
    }

    private func rememberName() {
        if let name = model.liveState?.pcName, !name.isEmpty { pcName = name }
    }

    // MARK: paused and reconnecting

    @ViewBuilder private var stateOverlay: some View {
        if reconnecting {
            ZStack {
                Color.black.opacity(0.4)
                VStack(alignment: .leading, spacing: 12) {
                    HStack(spacing: 12) {
                        ProgressView()
                        Text(waitingTitle).font(.headline)
                    }
                    Text("The picture comes back by itself. If it doesn't, check the Wi‑Fi or the cable.")
                        .font(.subheadline)
                        .foregroundColor(.secondary)
                    Button("Stop") { model.stop() }
                        .buttonStyle(.bordered)
                        .controlSize(.large)
                        .padding(.top, 4)
                }
                .fixedSize(horizontal: false, vertical: true)
                .padding(20)
                .frame(maxWidth: 420, alignment: .leading)
                .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                .padding(24)
            }
        } else if paused {
            List {
                ListTitle(title: "Paused",
                          detail: Text("\(pcName) is not showing its screen right now. The picture comes back when you continue on the PC."))
                Answers {
                    Button("Disconnect") { model.stop() }
                        .buttonStyle(.bordered)
                }
            }
            .listStyle(.insetGrouped)
            .readableList()
            .padding(.top, 60)
            .background(Theme.window)
        }
    }

    // MARK: the bar

    @ViewBuilder private var controls: some View {
        if controlsOnScreen {
            VStack(spacing: 10) {
                if barVisible {
                    ViewThatFits(in: .horizontal) {
                        bar(titles: true)
                        bar(titles: false)
                    }
                    .transition(barTransition)
                }
                if let notice = notice {
                    bubble(notice)
                } else if barVisible && firstTime {
                    bubble("To bring this bar back, tap the top of the screen, or tap anywhere with three fingers")
                }
            }
            .padding(.top, 18)
            .padding(.horizontal, 12)
            .animation(reduceMotion ? nil : .spring(response: 0.35, dampingFraction: 0.85), value: barVisible)
            .animation(reduceMotion ? nil : .easeInOut(duration: 0.2), value: noticeUse)
        }
    }

    private var controlsOnScreen: Bool { !reconnecting && !paused }

    private var barTransition: AnyTransition {
        reduceMotion ? .opacity : AnyTransition.move(edge: .top).combined(with: .opacity)
    }

    private func bubble(_ text: LocalizedStringKey) -> some View {
        Text(text)
            .font(.subheadline)
            .multilineTextAlignment(.center)
            .padding(.horizontal, 16)
            .padding(.vertical, 10)
            .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
            .allowsHitTesting(false)
            .transition(.opacity)
    }

    private func bar(titles: Bool) -> some View {
        let sound = model.liveState?.sound ?? false
        let touching = touchAllowed && touchOn
        return HStack(spacing: 2) {
            BarButton(title: "Touch", symbol: touching ? "hand.tap.fill" : "hand.tap", on: touching,
                      showsTitle: titles, onPress: held, action: { press(pressTouch) })
            BarButton(title: "Keyboard", symbol: "keyboard", on: keyboard,
                      showsTitle: titles, onPress: held, action: { press(pressKeyboard) })
            BarButton(title: "Sound", symbol: sound ? "speaker.wave.2.fill" : "speaker.slash", on: sound,
                      showsTitle: titles, onPress: held, action: { press(pressSound) })
            BarButton(title: fill ? "Fill" : "Fit",
                      symbol: fill ? "arrow.down.right.and.arrow.up.left" : "arrow.up.left.and.arrow.down.right",
                      on: false, showsTitle: titles, onPress: held, action: { press(pressFill) })
                .accessibilityHint(Text("Switches between the whole picture and a picture without black bars"))
            if model.liveState?.canShare == true {
                BarButton(title: "Share", symbol: "doc.on.clipboard", on: false,
                          showsTitle: titles, onPress: held, action: { press(pressShare) })
                    .accessibilityHint(Text("Sends the clipboard or files to the PC"))
            }
            Rectangle()
                .fill(Color(uiColor: .separator))
                .frame(width: 1, height: 24)
                .padding(.horizontal, 4)
            BarButton(title: "Disconnect", symbol: "xmark", on: false,
                      showsTitle: titles, onPress: held, action: { press(disconnect) })
        }
        .padding(4)
        .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
        .dynamicTypeSize(...DynamicTypeSize.accessibility1)
    }

    // MARK: actions

    private func held(_ down: Bool) { pressing = max(0, pressing + (down ? 1 : -1)) }

    private func press(_ action: () -> Void) {
        if BarRules.takesPress(afterTop: Date().timeIntervalSince(topTapped)) { action() }
    }

    /// First lets go of everything held on the PC, which needs one update of the view.
    private func disconnect() {
        leaving = true
        keyboard = false
        Task { @MainActor in
            try? await Task.sleep(nanoseconds: 60_000_000)
            model.stop()
        }
    }

    private func topTap() {
        topTapped = Date()
        used()
    }

    private func toggleBar() {
        firstTime = false
        barShown.toggle()
        barUse += 1
    }

    private func used() {
        firstTime = false
        barShown = true
        barUse += 1
    }

    private func pressTouch() {
        used()
        if touchAllowed {
            touchOn.toggle()
            if !touchOn { keyboard = false }
            show(touchOn ? "Touch is on" : "Touch is off until you turn it on again")
        } else {
            show("To use touch, allow it for this iPad in AirBridge on the PC")
        }
    }

    private func pressKeyboard() {
        used()
        if touchAllowed {
            touchOn = true
            keyboard.toggle()
        } else {
            show("To type, allow touch for this iPad in AirBridge on the PC")
        }
    }

    private func pressSound() {
        used()
        let on = !(model.liveState?.sound ?? false)
        model.setSound(on)
        show(on ? "The PC's sound plays here" : "Sound is off")
    }

    private func pressFill() {
        used()
        fill.toggle()
    }

    private func pressShare() {
        used()
        keyboard = false
        sharing = true
    }

    private func dropped(_ providers: [NSItemProvider]) -> Bool {
        guard model.liveState?.canShare == true else { return false }
        guard model.liveState?.takesFromHere == true else {
            show("To send files, allow it for this iPad in AirBridge on the PC")
            return false
        }
        DroppedFiles.copy(providers) { model.sendFiles([$0]) }
        show("Sending to the PC")
        return true
    }

    private func show(_ text: LocalizedStringKey) {
        notice = text
        noticeUse += 1
    }

    /// The time starts again whenever one of these changes.
    private struct BarTime: Equatable {
        var use: Int
        var pressing: Bool
        var onScreen: Bool
        var voiceOver: Bool
    }

    private var barTime: BarTime {
        BarTime(use: barUse, pressing: pressing > 0, onScreen: controlsOnScreen, voiceOver: voiceOver)
    }

    private func hideBarLater() async {
        guard let delay = BarRules.hideDelay(shown: barShown, onScreen: controlsOnScreen, voiceOver: voiceOver,
                                             pressing: pressing > 0, firstShow: firstTime) else { return }
        try? await Task.sleep(nanoseconds: UInt64(delay * 1_000_000_000))
        guard !Task.isCancelled else { return }
        barShown = false
        firstTime = false
    }

    private func hideNoticeLater() async {
        guard notice != nil else { return }
        try? await Task.sleep(nanoseconds: 2_600_000_000)
        guard !Task.isCancelled else { return }
        notice = nil
        noticeUse += 1
    }
}

/// One button in the bar.
struct BarButton: View {
    let title: LocalizedStringKey
    let symbol: String
    let on: Bool
    let showsTitle: Bool
    let onPress: (Bool) -> Void
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack(spacing: 7) {
                Image(systemName: symbol)
                    .font(.body)
                    .foregroundColor(on ? .accentColor : .primary)
                if showsTitle {
                    Text(title)
                        .font(.subheadline.weight(.medium))
                        .lineLimit(1)
                        .fixedSize()
                }
            }
            .foregroundColor(.primary)
            .padding(.horizontal, 14)
            .frame(minWidth: 48, minHeight: 44)
            .background(RoundedRectangle(cornerRadius: 10, style: .continuous)
                .fill(Color(uiColor: on ? .secondarySystemFill : .clear)))
            .contentShape(Rectangle())
        }
        .buttonStyle(BarButtonStyle(onPress: onPress))
        .hoverEffect(.highlight)
        .accessibilityLabel(Text(title))
        .accessibilityAddTraits(on ? [.isSelected] : [])
    }
}

/// Says when a button is held, so that the bar does not go away under the finger.
private struct BarButtonStyle: ButtonStyle {
    let onPress: (Bool) -> Void

    func makeBody(configuration: Configuration) -> some View {
        Held(label: configuration.label, pressed: configuration.isPressed, onPress: onPress)
    }

    private struct Held<Label: View>: View {
        let label: Label
        let pressed: Bool
        let onPress: (Bool) -> Void
        @State private var told = false

        var body: some View {
            label
                .opacity(pressed ? 0.6 : 1)
                .onChange(of: pressed) { tell($0) }
                .onDisappear { tell(false) }    // the bar may change its size while held
        }

        private func tell(_ now: Bool) {
            guard now != told else { return }
            told = now
            onPress(now)
        }
    }
}

/// Puts the UIKit view with the picture into SwiftUI.
struct StreamSurface: UIViewRepresentable {
    let layer: AVSampleBufferDisplayLayer
    let allowed: Bool
    let switchedOn: Bool
    let video: CGSize
    let fill: Bool
    let barHidden: Bool
    @Binding var keyboard: Bool
    let onInput: (AppModel.InputEvent) -> Void
    let onThreeFingerTap: () -> Void
    let onTopTap: () -> Void
    let onEraser: (Bool) -> Void

    func makeUIView(context: Context) -> StreamView {
        StreamView(videoLayer: layer)
    }

    func updateUIView(_ view: StreamView, context: Context) {
        let shown = $keyboard
        view.onInput = onInput
        view.onThreeFingerTap = onThreeFingerTap
        view.onTopTap = onTopTap
        view.barHidden = barHidden
        view.onEraser = onEraser
        view.onKeyboardClosed = { shown.wrappedValue = false }
        view.update(allowed: allowed, switchedOn: switchedOn, video: video, fill: fill, keyboard: keyboard)
    }

    static func dismantleUIView(_ view: StreamView, coordinator: ()) {
        view.close()
    }
}
