import SwiftUI
import UIKit

/// Shows the screen the model asks for.
struct RootView: View {
    @EnvironmentObject private var model: AppModel
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @AppStorage("keepAwake") private var keepAwake = true

    var body: some View {
        ZStack {
            Theme.window.ignoresSafeArea()
            current
        }
        .animation(reduceMotion ? nil : .easeInOut(duration: 0.25), value: model.screen)
        .background(WindowSizeReader(onChange: sizeChanged).ignoresSafeArea())
        .onAppear(perform: updateAwake)
        .onChange(of: model.screen) { _ in updateAwake() }
        .onChange(of: keepAwake) { _ in updateAwake() }
    }

    @ViewBuilder private var current: some View {
        switch model.screen {
        case .home:
            HomeView().transition(.opacity)
        case .pairing:
            PairingView().transition(.opacity)
        case .live:
            LiveView().transition(.opacity)
        }
    }

    private func sizeChanged(_ width: Int, _ height: Int, _ maxFPS: Int) {
        model.screenChanged(width: width, height: height, maxFPS: maxFPS)
    }

    private func updateAwake() {
        UIApplication.shared.isIdleTimerDisabled = keepAwake || model.screen == .live
    }
}

/// Reports the size of the app's window in the screen's own pixels: at the start, when the iPad is
/// turned, and when the window changes in Split View.
struct WindowSizeReader: UIViewRepresentable {
    let onChange: (Int, Int, Int) -> Void

    func makeUIView(context: Context) -> SizeView {
        let view = SizeView()
        view.isUserInteractionEnabled = false
        view.onChange = onChange
        return view
    }

    func updateUIView(_ view: SizeView, context: Context) {
        view.onChange = onChange
    }

    final class SizeView: UIView {
        var onChange: ((Int, Int, Int) -> Void)?
        private var reported = CGSize.zero
        private var pending: Timer?

        override func didMoveToWindow() {
            super.didMoveToWindow()
            if window == nil {
                pending?.invalidate()
                pending = nil
            } else {
                schedule(after: 0.01)
            }
        }

        override func layoutSubviews() {
            super.layoutSubviews()
            // a window being dragged changes size many times; the PC needs only the last one
            schedule(after: reported == .zero ? 0.01 : 0.3)
        }

        private func schedule(after delay: TimeInterval) {
            guard window != nil else { return }
            pending?.invalidate()
            pending = Timer.scheduledTimer(timeInterval: delay, target: self, selector: #selector(report),
                                           userInfo: nil, repeats: false)
        }

        @objc private func report() {
            pending = nil
            guard let window = window else { return }
            let screen = window.screen
            // even numbers, because video cannot have odd sizes
            let width = Int((window.bounds.width * screen.nativeScale / 2).rounded()) * 2
            let height = Int((window.bounds.height * screen.nativeScale / 2).rounded()) * 2
            let size = CGSize(width: width, height: height)
            guard width > 0, height > 0, size != reported else { return }
            reported = size
            onChange?(width, height, screen.maximumFramesPerSecond)
        }
    }
}
