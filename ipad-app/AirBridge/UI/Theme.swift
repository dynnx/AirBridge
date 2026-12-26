import SwiftUI

/// Small parts shared by all screens. Nearly all colours are the system's own. Window, groups and blue are
/// those of AirBridge on the PC, because iPadOS would make the window pure black in dark mode.
enum Theme {
    /// Set in the asset catalog, so that alerts and the start of the app use them too.
    static let window = Color("LaunchBackground")
    static let group = Color("GroupBackground")
    /// The main button, the same in light and dark.
    static let main = Color(red: 0, green: 0x71 / 255, blue: 0xE3 / 255)
}

/// Keeps grouped lists at a comfortable width in the middle of a wide window; the sides still scroll.
private struct ReadableList: ViewModifier {
    @Environment(\.dynamicTypeSize) private var typeSize

    func body(content: Content) -> some View {
        GeometryReader { space in
            let widest: CGFloat = typeSize.isAccessibilitySize ? 960 : 680
            let side = max(space.size.width < 500 ? 16 : 20, (space.size.width - widest) / 2)
            if #available(iOS 17.0, *) {
                content.contentMargins(.horizontal, side, for: .scrollContent)
            } else {
                content
            }
        }
        .groupColors()
    }
}

extension View {
    func mainButton() -> some View { buttonStyle(.borderedProminent).tint(Theme.main) }

    func readableList() -> some View { modifier(ReadableList()) }

    /// The window colour behind a grouped list. Its sections need `listRowBackground(Theme.group)`.
    func groupColors() -> some View {
        scrollContentBackground(.hidden).background(Theme.window.ignoresSafeArea())
    }
}

/// The large title of a screen, in line with the groups below it.
struct ListTitle: View {
    let title: LocalizedStringKey
    var detail: Text?

    var body: some View {
        Section {
            VStack(alignment: .leading, spacing: 8) {
                Text(title)
                    .font(.largeTitle.bold())
                    .accessibilityAddTraits(.isHeader)
                if let detail = detail {
                    detail.foregroundColor(.secondary)
                }
            }
            .fixedSize(horizontal: false, vertical: true)
            .frame(maxWidth: .infinity, alignment: .leading)
            .listRowInsets(EdgeInsets(top: 0, leading: 4, bottom: 4, trailing: 4))
            .listRowBackground(Color.clear)
            .listRowSeparator(.hidden)
        }
    }
}

/// One or two answers below a question, side by side or below each other when the text is large.
struct Answers<Buttons: View>: View {
    @ViewBuilder let buttons: Buttons

    var body: some View {
        Section {
            ViewThatFits(in: .horizontal) {
                HStack(spacing: 12) { buttons }
                VStack(alignment: .leading, spacing: 12) { buttons }
            }
            .controlSize(.large)
            .frame(maxWidth: .infinity, alignment: .leading)
            .listRowInsets(EdgeInsets(top: 0, leading: 4, bottom: 0, trailing: 4))
            .listRowBackground(Color.clear)
            .listRowSeparator(.hidden)
        }
    }
}

/// A problem or a hint in plain words, with an optional button. A group of its own.
struct Banner: View {
    let title: LocalizedStringKey
    let message: Text
    var buttonTitle: LocalizedStringKey?
    var action: (() -> Void)?

    var body: some View {
        Section {
            VStack(alignment: .leading, spacing: 4) {
                Text(title).font(.headline)
                message
                    .font(.subheadline)
                    .foregroundColor(.secondary)
            }
            .fixedSize(horizontal: false, vertical: true)
            .padding(.vertical, 4)
            .accessibilityElement(children: .combine)
            if let buttonTitle = buttonTitle, let action = action {
                Button(buttonTitle, action: action)
            }
        }
        .listRowBackground(Theme.group)
    }
}
