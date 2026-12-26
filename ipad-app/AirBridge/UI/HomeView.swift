import SwiftUI
import UIKit

/// The first screen: choose a PC, or add one.
struct HomeView: View {
    @EnvironmentObject private var model: AppModel
    @Environment(\.openURL) private var openURL
    @State private var showSettings = false
    @State private var renaming = false
    @State private var newName = ""
    @State private var starting: String?
    @State private var forgetting: AppModel.PC?
    @State private var note: Note?

    private struct Note {
        let title: String
        let text: String
    }

    var body: some View {
        NavigationStack {
            List {
                ListTitle(title: "AirBridge")
                banners
                if model.pcs.isEmpty {
                    FirstSteps(pair: { model.startPairing() })
                } else {
                    pcList
                }
                nameSection
            }
            .listStyle(.insetGrouped)
            .readableList()
            .toolbar {
                ToolbarItem(placement: .primaryAction) { settingsButton }
            }
            .navigationBarTitleDisplayMode(.inline)
        }
        .sheet(isPresented: $showSettings) {
            SettingsView().environmentObject(model)
        }
        .alert("Name of this iPad", isPresented: $renaming) {
            TextField("Name", text: $newName)
            Button("Cancel", role: .cancel) {}
            Button("Save", action: saveName)
        } message: {
            Text("Your PC shows this name in its list of devices.")
        }
        .alert(note?.title ?? "", isPresented: showNote) {
            Button("OK", role: .cancel) {}
        } message: {
            Text(note?.text ?? "")
        }
        .alert("Forget this PC?", isPresented: showForget) {
            Button("Cancel", role: .cancel) {}
            Button("Forget", role: .destructive, action: forgetNow)
        } message: {
            Text("To use \(forgetting?.name ?? "") again, you need to pair with it again.")
        }
        .task(id: starting) { await watchStart() }
    }

    // MARK: parts

    private var nameSection: some View {
        Section {
            Button(action: startRenaming) {
                LabeledContent {
                    Text(model.deviceName)
                } label: {
                    Text("Name of this iPad").foregroundColor(.primary)
                }
            }
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(Text("This iPad is called \(model.deviceName)"))
            .accessibilityHint(Text("Changes the name"))
            .accessibilityAddTraits(.isButton)
            .accessibilityAction { startRenaming() }
        }
        .listRowBackground(Theme.group)
    }

    @ViewBuilder private var banners: some View {
        if let problem = model.problem {
            Banner(title: "Something needs your attention",
                   message: Text(problem), buttonTitle: aboutPermission(problem) ? "Open Settings" : nil,
                   action: openSettings)
        }
        if !cableInUse {
            if model.onHotspot {
                Banner(title: "This iPad is on a phone hotspot",
                       message: Text("Your PC is on another network. Join the same Wi‑Fi in Settings, or plug in the cable."))
            } else if !model.hasWiFi {
                Banner(title: "This iPad is not on Wi‑Fi",
                       message: Text("Join the same Wi‑Fi as your PC in Settings, or plug in the cable."))
            }
        }
        if let days = AppExpiry.daysLeft, days < 2 {
            Banner(title: "AirBridge needs a refresh soon",
                   message: Text("Apple lets apps from outside the App Store run for a limited time. Install AirBridge again the same way to keep using it. Your PCs stay in the list."))
        }
    }

    private var pcList: some View {
        Section {
            ForEach(model.pcs) { pc in
                PCRow(pc: pc, starting: starting == pc.id, tap: { choose(pc) })
                    .contextMenu {
                        Button(role: .destructive) {
                            forgetting = pc
                        } label: {
                            Label("Forget this PC", systemImage: "trash")
                        }
                    }
            }
            Button("Add a PC") { model.startPairing() }
        } header: {
            Text("Choose a PC")
        }
        .listRowBackground(Theme.group)
    }

    private var settingsButton: some View {
        Button {
            showSettings = true
        } label: {
            Image(systemName: "gearshape")
        }
        .accessibilityLabel(Text("Settings"))
    }

    // MARK: actions

    private var cableInUse: Bool {
        model.pcs.contains { $0.connected && $0.viaCable }
    }

    private var showNote: Binding<Bool> {
        Binding(get: { note != nil }, set: { if !$0 { note = nil } })
    }

    private var showForget: Binding<Bool> {
        Binding(get: { forgetting != nil }, set: { if !$0 { forgetting = nil } })
    }

    private func choose(_ pc: AppModel.PC) {
        if pc.needsUpdate {
            note = Note(title: String(localized: "The versions don't match"),
                        text: String(localized: "Update AirBridge on \(pc.name) and on this iPad, so that both have the same version."))
        } else if pc.connected {
            starting = pc.id
            model.start(pc.id)
        } else {
            note = Note(title: String(localized: "\(pc.name) is not connected"),
                        text: String(localized: "Open AirBridge on that PC. Both need to be on the same Wi‑Fi, or connected with the USB cable."))
        }
    }

    private func watchStart() async {
        guard let id = starting else { return }
        try? await Task.sleep(nanoseconds: 12_000_000_000)
        guard !Task.isCancelled, starting == id else { return }
        starting = nil
        let name = model.pcs.first(where: { $0.id == id })?.name ?? "PC"
        note = Note(title: String(localized: "No picture yet"),
                    text: String(localized: "\(name) did not start its picture. Look at the AirBridge window on the PC: it says what is wrong."))
    }

    private func startRenaming() {
        newName = model.deviceName
        renaming = true
    }

    private func saveName() {
        let name = newName.trimmingCharacters(in: .whitespacesAndNewlines)
        if !name.isEmpty { model.rename(String(name.prefix(40))) }
    }

    private func forgetNow() {
        if let pc = forgetting { model.forget(pc.id) }
        forgetting = nil
    }

    /// Only the Local Network permission can be changed in Settings; other problems are on the PC.
    private func aboutPermission(_ problem: String) -> Bool {
        problem.contains(Listener.permissionHint)
    }

    private func openSettings() {
        if let url = URL(string: UIApplication.openSettingsURLString) { openURL(url) }
    }
}

/// One PC in the list.
struct PCRow: View {
    let pc: AppModel.PC
    let starting: Bool
    let tap: () -> Void

    var body: some View {
        Button(action: tap) {
            HStack(spacing: 8) {
                Text(pc.name)
                    .foregroundColor(.primary)
                    .multilineTextAlignment(.leading)
                Spacer(minLength: 12)
                if starting {
                    ProgressView()
                } else if pc.connected && !pc.needsUpdate {
                    Circle()
                        .fill(Color(uiColor: .systemGreen))
                        .frame(width: 8, height: 8)
                }
                Text(shortStatus)
                    .foregroundColor(.secondary)
                    .multilineTextAlignment(.trailing)
                if pc.connected && !pc.needsUpdate && !starting {
                    Image(systemName: "chevron.right")
                        .font(.footnote.weight(.semibold))
                        .foregroundColor(Color(uiColor: .tertiaryLabel))
                }
            }
            .contentShape(Rectangle())
        }
        .disabled(starting)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(Text(verbatim: pc.name))
        .accessibilityValue(Text(status))
        .accessibilityHint(Text("Shows this PC's screen"))
        .accessibilityAddTraits(.isButton)
        .accessibilityAction { tap() }
    }

    /// One word is enough to read; VoiceOver says the longer one.
    private var shortStatus: LocalizedStringKey {
        if starting || pc.needsUpdate || !pc.connected || pc.live { return status }
        return pc.viaCable ? "Cable" : "Wi‑Fi"
    }

    private var status: LocalizedStringKey {
        if starting { return "Starting" }
        if pc.needsUpdate { return "Needs an update" }
        if !pc.connected { return "Not connected" }
        if pc.live { return pc.viaCable ? "Live, Cable" : "Live, Wi‑Fi" }
        return pc.viaCable ? "Ready, Cable" : "Ready, Wi‑Fi"
    }
}

/// What to do when no PC is known yet.
struct FirstSteps: View {
    let pair: () -> Void
    @ScaledMetric(relativeTo: .body) private var numberWidth: CGFloat = 26

    var body: some View {
        Section {
            step(1, "Open AirBridge on your Windows PC", "You find it at github.com/dynnx/AirBridge.")
            step(2, "Join the same Wi‑Fi on both", "Or connect the iPad to the PC with its USB cable.")
            step(3, "Tap Add a PC", "Then type the six digits on the PC. With the cable, tap Pair here instead.")
        } header: {
            Text("Use this iPad as a screen for your PC")
        }
        .listRowBackground(Theme.group)
        Answers {
            Button("Add a PC", action: pair)
                .mainButton()
        }
    }

    private func step(_ number: Int, _ title: LocalizedStringKey, _ detail: LocalizedStringKey) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 0) {
            Text(verbatim: String(number))
                .monospacedDigit()
                .foregroundColor(.secondary)
                .frame(width: numberWidth, alignment: .leading)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                Text(title)
                Text(detail)
                    .font(.subheadline)
                    .foregroundColor(.secondary)
            }
            .fixedSize(horizontal: false, vertical: true)
        }
        .padding(.vertical, 2)
        .accessibilityElement(children: .combine)
    }
}
