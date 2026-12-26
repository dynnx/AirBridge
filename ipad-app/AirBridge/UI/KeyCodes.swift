import Foundation

/// USB HID usages (keyboard page), the numbers sent to the PC.
enum KeyCode {
    static let enter: UInt16 = 0x28
    static let escape: UInt16 = 0x29
    static let backspace: UInt16 = 0x2A
    static let tab: UInt16 = 0x2B
    static let right: UInt16 = 0x4F
    static let left: UInt16 = 0x50
    static let down: UInt16 = 0x51
    static let up: UInt16 = 0x52
    static let control: UInt16 = 0xE0
    static let shift: UInt16 = 0xE1
    static let alt: UInt16 = 0xE2
    static let windows: UInt16 = 0xE3
    static let rightWindows: UInt16 = 0xE7

    static func isModifier(_ usage: UInt16) -> Bool {
        usage >= 0xE0 && usage <= 0xE7
    }

    /// The key that types a character, for shortcuts such as Ctrl+C from the on-screen keyboard.
    static func usage(for character: Character) -> UInt16? {
        guard let value = character.lowercased().unicodeScalars.first?.value else { return nil }
        if value >= 97 && value <= 122 { return UInt16(value - 97 + 0x04) }      // a to z
        if value >= 49 && value <= 57 { return UInt16(value - 49 + 0x1E) }       // 1 to 9
        return others[character]
    }

    private static let others: [Character: UInt16] = [
        "0": 0x27, " ": 0x2C, "-": 0x2D, "=": 0x2E, "[": 0x2F, "]": 0x30, "\\": 0x31, ";": 0x33,
        "'": 0x34, "`": 0x35, ",": 0x36, ".": 0x37, "/": 0x38
    ]
}
