import SwiftUI

/// The sheet behind the gear.
struct SettingsView: View {
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @AppStorage("keepAwake") private var keepAwake = true
    @AppStorage("pictureFill") private var fill = false
    @State private var name = ""
    @State private var forgetting: AppModel.PC?

    private static let website = URL(string: "https://github.com/dynnx/AirBridge")

    var body: some View {
        NavigationStack {
            Form {
                nameSection.listRowBackground(Theme.group)
                pictureSection.listRowBackground(Theme.group)
                TakeSection().listRowBackground(Theme.group)
                if !model.pcs.isEmpty { pcSection.listRowBackground(Theme.group) }
                controlsSection.listRowBackground(Theme.group)
                aboutSection.listRowBackground(Theme.group)
            }
            .groupColors()
            .navigationTitle("Settings")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") {
                        saveName()
                        dismiss()
                    }
                }
            }
        }
        .onAppear { name = model.deviceName }
        .onDisappear(perform: saveName)
        .alert("Forget this PC?", isPresented: showForget) {
            Button("Cancel", role: .cancel) {}
            Button("Forget", role: .destructive, action: forgetNow)
        } message: {
            Text("To use \(forgetting?.name ?? "") again, you need to pair with it again.")
        }
    }

    private var nameSection: some View {
        Section {
            TextField("Name", text: $name)
                .submitLabel(.done)
                .onSubmit(saveName)
        } header: {
            Text("Name of this iPad")
        }
    }

    private var pictureSection: some View {
        Section {
            Picker("Picture", selection: $fill) {
                Text("Fit: show everything").tag(false)
                Text("Fill: no black bars").tag(true)
            }
            Toggle("Keep the iPad awake", isOn: $keepAwake)
        } header: {
            Text("Screen")
        } footer: {
            Text("When this is off, the iPad stays awake only while it shows a picture.")
        }
    }

    private var pcSection: some View {
        Section {
            ForEach(model.pcs) { pc in
                HStack {
                    Text(pc.name)
                    Spacer()
                    Button("Forget", role: .destructive) { forgetting = pc }
                        .buttonStyle(.borderless)
                        .accessibilityLabel(Text("Forget \(pc.name)"))
                }
            }
        } header: {
            Text("Your PCs")
        }
    }

    private var controlsSection: some View {
        Section {
            Text("Tap the top of the screen to show the bar, or tap with three fingers to show or hide it.")
            Text("Touch and Pencil work once you allow them for this iPad on the PC.")
            Text("Double-tap the Pencil to switch to the eraser and back.")
        } header: {
            Text("While you see your PC")
        }
    }

    private var aboutSection: some View {
        Section {
            LabeledContent("Version", value: Self.version)
            if let date = AppExpiry.date {
                LabeledContent("Works until", value: date.formatted(date: .abbreviated, time: .omitted))
            }
            if let website = Self.website {
                Link("AirBridge on GitHub", destination: website)
            }
        } header: {
            Text("About")
        } footer: {
            Text("No account, no cloud, no tracking. The picture goes straight from your PC to this iPad.")
        }
    }

    private static var version: String {
        Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? ""
    }

    private var showForget: Binding<Bool> {
        Binding(get: { forgetting != nil }, set: { if !$0 { forgetting = nil } })
    }

    private func saveName() {
        let clean = name.trimmingCharacters(in: .whitespacesAndNewlines)
        if !clean.isEmpty && clean != model.deviceName { model.rename(String(clean.prefix(40))) }
    }

    private func forgetNow() {
        if let pc = forgetting { model.forget(pc.id) }
        forgetting = nil
    }
}
