import SwiftUI
import UIKit
import UniformTypeIdentifiers

/// The sheet for the clipboard and files, opened from the bar.
struct ShareView: View {
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @State private var choosing = false
    @State private var note: LocalizedStringKey?

    var body: some View {
        NavigationStack {
            Form {
                sendSection.listRowBackground(Theme.group)
                TakeSection().listRowBackground(Theme.group)
                if !model.transfers.isEmpty { listSection.listRowBackground(Theme.group) }
            }
            .groupColors()
            .navigationTitle("Clipboard and files")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                }
            }
        }
        .sheet(isPresented: $choosing) {
            FilePicker { model.sendFiles($0) }.ignoresSafeArea()
        }
    }

    private var accepted: Bool { model.liveState?.takesFromHere ?? false }

    private var sendSection: some View {
        Section {
            Button("Send clipboard", action: sendClipboard)
            Button("Send files…") { choosing = true }
        } header: {
            Text("To the PC")
        } footer: {
            if !accepted {
                Text("To send things, turn on \"Clipboard and files from this iPad\" in AirBridge on the PC.")
            } else if let note = note {
                Text(note)
            } else {
                Text("You can also drop files on the picture.")
            }
        }
        .disabled(!accepted)
    }

    private var listSection: some View {
        Section {
            ForEach(model.transfers) { TransferRow(transfer: $0) }
            if model.transfers.contains(where: { $0.item.isOver }) {
                Button("Clear list") { model.clearTransfers() }
            }
        } header: {
            Text("Sent and received")
        }
    }

    private func sendClipboard() {
        switch model.sendClipboard() {
        case .sent: note = nil
        case .empty: note = "There is no text or picture in the clipboard."
        case .concealed: note = "This was copied from a password manager and is not sent."
        }
    }
}

/// The app's own switch, here and in the settings.
struct TakeSection: View {
    @EnvironmentObject private var model: AppModel

    var body: some View {
        Section {
            Toggle("Take clipboard and files", isOn: Binding(get: { model.takesShared }, set: model.setTakesShared))
        } header: {
            Text("From the PC")
        } footer: {
            Text("What you copy on the PC can then be pasted here. Files are saved in the Files app, under On My iPad, AirBridge. It must be on in AirBridge on the PC too.")
        }
    }
}

private struct TransferRow: View {
    @EnvironmentObject private var model: AppModel
    let transfer: AppModel.Transfer

    var body: some View {
        HStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 4) {
                title.lineLimit(1).truncationMode(.middle)
                if item.state == .running && item.size > 0 {
                    ProgressView(value: Double(min(item.done, item.size)), total: Double(item.size))
                }
                Text(status)
                    .font(.subheadline)
                    .foregroundColor(.secondary)
            }
            .accessibilityElement(children: .combine)
            Spacer(minLength: 0)
            if !item.isOver {
                Button {
                    model.cancelTransfer(transfer)
                } label: {
                    Image(systemName: "xmark").frame(minWidth: 44, minHeight: 44)
                }
                .buttonStyle(.borderless)
                .accessibilityLabel(Text("Cancel"))
            }
        }
    }

    private var item: Sharing.Item { transfer.item }

    private var title: Text {
        switch item.kind {
        case .file: return Text(verbatim: item.name)
        case .text: return Text("Text from the clipboard")
        case .image: return Text("Picture from the clipboard")
        }
    }

    private var status: LocalizedStringKey {
        switch item.state {
        case .waiting: return "Waiting"
        case .running: return "\(Self.size(item.done)) of \(Self.size(item.size))"
        case .done:
            if item.outgoing { return "Sent" }
            return item.kind == .file ? "Saved in the Files app" : "In the clipboard"
        case .failed(.cancelled): return "Cancelled"
        case .failed(.off): return "Turned off on the other side"
        case .failed(.tooBig): return "Too large to send"
        case .failed(.busy): return "Something else is being sent"
        case .failed(.noSpace): return "Not enough space"
        case .failed(.failed): return "It did not arrive"
        }
    }

    private static func size(_ bytes: UInt64) -> String {
        ByteCountFormatter.string(fromByteCount: Int64(clamping: bytes), countStyle: .file)
    }
}

/// The system's file picker. It hands over copies, so nothing the person has is touched.
private struct FilePicker: UIViewControllerRepresentable {
    let onPick: ([URL]) -> Void

    func makeCoordinator() -> Coordinator { Coordinator(onPick) }

    func makeUIViewController(context: Context) -> UIDocumentPickerViewController {
        let picker = UIDocumentPickerViewController(forOpeningContentTypes: [.data], asCopy: true)
        picker.allowsMultipleSelection = true
        picker.delegate = context.coordinator
        return picker
    }

    func updateUIViewController(_ picker: UIDocumentPickerViewController, context: Context) {}

    final class Coordinator: NSObject, UIDocumentPickerDelegate {
        private let onPick: ([URL]) -> Void
        init(_ onPick: @escaping ([URL]) -> Void) { self.onPick = onPick }
        func documentPicker(_ picker: UIDocumentPickerViewController, didPickDocumentsAt urls: [URL]) { onPick(urls) }
    }
}

/// Files dropped on the picture.
enum DroppedFiles {
    /// Copies each one, because the system takes its own away at the end of the call.
    static func copy(_ providers: [NSItemProvider], then done: @escaping @MainActor (URL) -> Void) {
        for provider in providers {
            let type = provider.registeredTypeIdentifiers.first { UTType($0)?.conforms(to: .data) == true }
            guard let type = type else { continue }                             // a folder
            _ = provider.loadFileRepresentation(forTypeIdentifier: type) { url, _ in
                guard let url = url else { return }
                let place = FileManager.default.temporaryDirectory
                    .appendingPathComponent("drop-\(UUID().uuidString)", isDirectory: true)
                let copy = place.appendingPathComponent(url.lastPathComponent)
                do {
                    try FileManager.default.createDirectory(at: place, withIntermediateDirectories: true)
                    try FileManager.default.copyItem(at: url, to: copy)
                } catch { return }
                Task { @MainActor in done(copy) }
            }
        }
    }
}
