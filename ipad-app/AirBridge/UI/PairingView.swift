import SwiftUI
import UIKit

/// Pairing with a new PC. Over Wi-Fi the iPad shows a code, which the person types on the PC; a PC that is
/// plugged in needs only a yes, and may ask at any time.
struct PairingView: View {
    @EnvironmentObject private var model: AppModel
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @ScaledMetric(relativeTo: .largeTitle) private var codeSize: CGFloat = 96
    @State private var lastCode: String?
    @State private var codeIsNew = false
    @State private var newCodes = 0             // counts up, so that "New code" stays its full time

    var body: some View {
        NavigationStack {
            List {
                step
            }
            .listStyle(.insetGrouped)
            .readableList()
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { cancelButton }
            }
            .navigationBarTitleDisplayMode(.inline)
        }
        .onAppear { follow(model.pairing) }
        .onChange(of: model.pairing) { state in follow(state) }
        .task(id: newCodes) { await hideNewCodeLater() }
    }

    /// After a wrong code the PC tries again, and another code arrives.
    private func follow(_ state: AppModel.PairingState?) {
        switch state {
        case .some(.code(let code, pcName: _)):
            if let old = lastCode, old != code {
                codeIsNew = true
                newCodes += 1
                let text = String(localized: "New code") + ": " + spoken(code)
                UIAccessibility.post(notification: .announcement, argument: text)
            }
            lastCode = code
        case .none, .some(.waiting):
            break                               // may come between two codes
        default:
            lastCode = nil
            codeIsNew = false
        }
    }

    private func hideNewCodeLater() async {
        guard codeIsNew else { return }
        try? await Task.sleep(nanoseconds: 3_000_000_000)
        guard !Task.isCancelled else { return }
        codeIsNew = false
    }

    @ViewBuilder private var step: some View {
        switch model.pairing {
        case .none, .some(.waiting):
            waiting
        case .some(.code(let code, pcName: let pcName)):
            codeStep(code, pcName)
        case .some(.confirm(pcName: let pcName, replaces: let replaces)):
            confirm(pcName, replaces: replaces)
        case .some(.done(pcName: let pcName)):
            done(pcName)
        case .some(.failed(let reason)):
            failed(reason)
        }
    }

    @ViewBuilder private var waiting: some View {
        ListTitle(title: "Now go to your PC",
                  detail: Text("In AirBridge choose Add a device, then \(model.deviceName). A code appears here."))
        Section {
            HStack {
                Text("Waiting for the PC")
                Spacer()
                ProgressView()
            }
            .accessibilityElement(children: .combine)
        }
        .listRowBackground(Theme.group)
        if model.onHotspot {
            Banner(title: "This iPad is on a phone hotspot",
                   message: Text("Your PC is on another network. Join the same Wi‑Fi in Settings, or plug in the cable."))
        } else if !model.hasWiFi {
            Banner(title: "This iPad is not on Wi‑Fi",
                   message: Text("Join the same Wi‑Fi as your PC in Settings, or plug in the cable."))
        }
        if let problem = model.problem {
            Banner(title: "Something needs your attention", message: Text(problem))
        }
    }

    @ViewBuilder private func codeStep(_ code: String, _ pcName: String) -> some View {
        ListTitle(title: "Type this on your PC", detail: pcName.isEmpty ? nil : Text("Pairing with \(pcName)"))
        Section {
            VStack(spacing: 4) {
                ZStack {
                    codeText(code)
                        .id(code)
                        .transition(.opacity)
                }
                .animation(reduceMotion ? nil : .easeInOut(duration: 0.2), value: code)
                Text("New code")
                    .font(.headline)
                    .foregroundColor(.accentColor)
                    .opacity(codeIsNew ? 1 : 0)     // keeps its place, so that nothing jumps
                    .accessibilityHidden(!codeIsNew)
                    .animation(reduceMotion ? nil : .easeInOut(duration: 0.25), value: codeIsNew)
            }
            .frame(maxWidth: .infinity)
            .padding(.top, 24)
            .padding(.bottom, 12)
        } footer: {
            Text("Only needed once for each PC.")
        }
        .listRowBackground(Theme.group)
    }

    private func codeText(_ code: String) -> some View {
        Text(verbatim: spaced(code))
            .font(.system(size: codeSize, weight: .semibold))
            .monospacedDigit()
            .lineLimit(1)
            .minimumScaleFactor(0.4)
            .padding(.vertical, 6)
            .accessibilityLabel(Text(verbatim: spoken(code)))
    }

    /// Only for a PC on the cable.
    @ViewBuilder private func confirm(_ pcName: String, replaces: Bool) -> some View {
        ListTitle(title: "Pair with \(pcName)?",
                  detail: Text("This PC is connected by cable. It will be able to show its screen here."))
        if replaces {
            Section {
                Text("This replaces the pairing you have with it.")
            }
            .listRowBackground(Theme.group)
        }
        Answers {
            Button("Not now") { model.confirmPairing(false) }
                .buttonStyle(.bordered)
            Button("Pair") { model.confirmPairing(true) }
                .mainButton()
        }
    }

    @ViewBuilder private func done(_ pcName: String) -> some View {
        ListTitle(title: "Paired with \(pcName)", detail: Text("They find each other by themselves from now on."))
        Answers {
            Button("Done") { model.cancelPairing() }
                .mainButton()
        }
    }

    @ViewBuilder private func failed(_ reason: String) -> some View {
        ListTitle(title: "Pairing did not work", detail: Text(reason))
        Answers {
            Button("Close") { model.cancelPairing() }
                .buttonStyle(.bordered)
            Button("Try again") { model.startPairing() }
                .mainButton()
        }
    }

    @ViewBuilder private var cancelButton: some View {
        if canCancel {
            Button("Cancel") { model.cancelPairing() }
        }
    }

    /// The later steps have their own buttons.
    private var canCancel: Bool {
        switch model.pairing {
        case .none, .some(.waiting), .some(.code): return true
        default: return false
        }
    }

    /// Digit by digit for VoiceOver.
    private func spoken(_ code: String) -> String {
        code.map { String($0) }.joined(separator: " ")
    }

    private func spaced(_ code: String) -> String {
        guard code.count == 6 else { return code }
        return "\(code.prefix(3)) \(code.suffix(3))"
    }
}
