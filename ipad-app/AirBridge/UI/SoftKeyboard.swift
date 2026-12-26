import UIKit

/// An invisible view that has the on-screen keyboard shown and passes on what is typed.
final class SoftKeyboardView: UIView, UIKeyInput {
    weak var stream: StreamView?

    // Windows decides what the text becomes, so the iPad must not improve it
    var autocorrectionType: UITextAutocorrectionType = .no
    var autocapitalizationType: UITextAutocapitalizationType = .none
    var spellCheckingType: UITextSpellCheckingType = .no
    var smartQuotesType: UITextSmartQuotesType = .no
    var smartDashesType: UITextSmartDashesType = .no
    var smartInsertDeleteType: UITextSmartInsertDeleteType = .no
    var keyboardAppearance: UIKeyboardAppearance = .default
    var keyboardType: UIKeyboardType = .default
    var returnKeyType: UIReturnKeyType = .default

    private lazy var bar: KeyBar = {
        let bar = KeyBar()
        bar.onKey = { [weak self] usage in self?.tap(usage) }
        bar.onHide = { [weak self] in _ = self?.resignFirstResponder() }
        return bar
    }()

    override init(frame: CGRect) {
        super.init(frame: frame)
        isAccessibilityElement = false
        inputAssistantItem.leadingBarButtonGroups = []
        inputAssistantItem.trailingBarButtonGroups = []
    }

    required init?(coder: NSCoder) {
        fatalError("not used")
    }

    override var canBecomeFirstResponder: Bool { true }

    override var inputAccessoryView: UIView? { bar }

    override var editingInteractionConfiguration: UIEditingInteractionConfiguration { .none }

    override func resignFirstResponder() -> Bool {
        let resigned = super.resignFirstResponder()
        if resigned {
            stream?.releaseAll()
            stream?.keyboardClosed()
        }
        return resigned
    }

    func clearLatches() {
        bar.clear()
    }

    // MARK: typing

    /// Always true, so that the backspace key keeps working.
    var hasText: Bool { true }

    func insertText(_ text: String) {
        guard let stream = stream, !stream.hardwareKeyHeld else { return }
        if text == "\n" {
            tap(KeyCode.enter)
        } else if text == "\t" {
            tap(KeyCode.tab)
        } else if !bar.latched.isEmpty, text.count == 1, let character = text.first,
                  let usage = KeyCode.usage(for: character) {
            tap(usage, shift: character.isUppercase)
        } else {
            stream.typeText(text)
        }
    }

    func deleteBackward() {
        guard let stream = stream, !stream.hardwareKeyHeld else { return }
        tap(KeyCode.backspace)
    }

    private func tap(_ usage: UInt16, shift: Bool = false) {
        var modifiers = bar.latched
        if shift { modifiers.append(KeyCode.shift) }
        stream?.tapKey(usage, with: modifiers)
        bar.clear()
    }

    // MARK: a real keyboard while the on-screen one is open

    override func pressesBegan(_ presses: Set<UIPress>, with event: UIPressesEvent?) {
        stream?.pressesBegan(presses, with: event)
    }

    override func pressesEnded(_ presses: Set<UIPress>, with event: UIPressesEvent?) {
        stream?.pressesEnded(presses, with: event)
    }

    override func pressesCancelled(_ presses: Set<UIPress>, with event: UIPressesEvent?) {
        stream?.pressesCancelled(presses, with: event)
    }
}

/// The row above the keyboard with the keys an iPad does not have.
///
/// Ctrl, Alt and Win wait for the next key. Tapping one again presses it alone, which opens the Start
/// menu for Win.
final class KeyBar: UIInputView {
    var onKey: ((UInt16) -> Void)?
    var onHide: (() -> Void)?
    private(set) var latched: [UInt16] = []
    private var modifiers: [UInt16: UIButton] = [:]
    private let row = UIStackView()

    init() {
        super.init(frame: CGRect(x: 0, y: 0, width: 320, height: 54), inputViewStyle: .keyboard)
        autoresizingMask = [.flexibleWidth]
        row.axis = .horizontal
        row.spacing = 8
        row.translatesAutoresizingMaskIntoConstraints = false
        let scroll = UIScrollView()
        scroll.showsHorizontalScrollIndicator = false
        scroll.translatesAutoresizingMaskIntoConstraints = false
        scroll.addSubview(row)
        addSubview(scroll)
        NSLayoutConstraint.activate([
            scroll.leadingAnchor.constraint(equalTo: leadingAnchor),
            scroll.trailingAnchor.constraint(equalTo: trailingAnchor),
            scroll.topAnchor.constraint(equalTo: topAnchor),
            scroll.bottomAnchor.constraint(equalTo: bottomAnchor),
            row.leadingAnchor.constraint(equalTo: scroll.contentLayoutGuide.leadingAnchor, constant: 12),
            row.trailingAnchor.constraint(equalTo: scroll.contentLayoutGuide.trailingAnchor, constant: -12),
            row.topAnchor.constraint(equalTo: scroll.contentLayoutGuide.topAnchor, constant: 5),
            row.bottomAnchor.constraint(equalTo: scroll.contentLayoutGuide.bottomAnchor, constant: -5),
            row.heightAnchor.constraint(equalTo: scroll.frameLayoutGuide.heightAnchor, constant: -10)
        ])
        addKey("Esc", KeyCode.escape, String(localized: "Escape"))
        addKey("Tab", KeyCode.tab, String(localized: "Tab"))
        addModifier("Ctrl", KeyCode.control, String(localized: "Control"))
        addModifier("Alt", KeyCode.alt, String(localized: "Alt"))
        addModifier("Win", KeyCode.windows, String(localized: "Windows key"))
        addSymbol("arrow.left", String(localized: "Left arrow")) { [weak self] in self?.onKey?(KeyCode.left) }
        addSymbol("arrow.up", String(localized: "Up arrow")) { [weak self] in self?.onKey?(KeyCode.up) }
        addSymbol("arrow.down", String(localized: "Down arrow")) { [weak self] in self?.onKey?(KeyCode.down) }
        addSymbol("arrow.right", String(localized: "Right arrow")) { [weak self] in self?.onKey?(KeyCode.right) }
        addSymbol("keyboard.chevron.compact.down", String(localized: "Hide the keyboard")) { [weak self] in
            self?.onHide?()
        }
    }

    required init?(coder: NSCoder) {
        fatalError("not used")
    }

    func clear() {
        guard !latched.isEmpty else { return }
        latched = []
        refresh()
    }

    private func toggle(_ usage: UInt16) {
        if latched.contains(usage) {
            latched.removeAll { $0 == usage }
            refresh()
            onKey?(usage)
        } else {
            latched.append(usage)
            refresh()
        }
    }

    private func refresh() {
        for (usage, button) in modifiers {
            let on = latched.contains(usage)
            button.isSelected = on
            button.configuration?.baseBackgroundColor = on ? UIColor(named: "AccentColor") : Self.plain
            button.configuration?.baseForegroundColor = on ? .white : .label
        }
    }

    private static let plain = UIColor.secondarySystemFill

    private func addKey(_ title: String, _ usage: UInt16, _ spoken: String) {
        _ = addButton(title: title, symbol: nil, spoken: spoken) { [weak self] in self?.onKey?(usage) }
    }

    private func addModifier(_ title: String, _ usage: UInt16, _ spoken: String) {
        modifiers[usage] = addButton(title: title, symbol: nil, spoken: spoken) { [weak self] in
            self?.toggle(usage)
        }
    }

    private func addSymbol(_ symbol: String, _ spoken: String, _ action: @escaping () -> Void) {
        _ = addButton(title: nil, symbol: symbol, spoken: spoken, action: action)
    }

    private func addButton(title: String?, symbol: String?, spoken: String,
                           action: @escaping () -> Void) -> UIButton {
        var look = UIButton.Configuration.filled()
        look.title = title
        if let symbol = symbol { look.image = UIImage(systemName: symbol) }
        look.baseForegroundColor = .label
        look.baseBackgroundColor = Self.plain
        look.cornerStyle = .medium
        look.contentInsets = NSDirectionalEdgeInsets(top: 6, leading: 16, bottom: 6, trailing: 16)
        let button = UIButton(configuration: look, primaryAction: UIAction { _ in action() })
        button.accessibilityLabel = spoken
        button.isPointerInteractionEnabled = true
        button.widthAnchor.constraint(greaterThanOrEqualToConstant: 52).isActive = true
        row.addArrangedSubview(button)
        return button
    }
}
