import CoreGraphics
import Foundation

/// When the bar over the picture goes away. No SwiftUI in here, so Tests/BarCheck can run it on a Mac.
enum BarRules {
    /// Seconds until the bar hides, or nil while it has to stay.
    static func hideDelay(shown: Bool, onScreen: Bool, voiceOver: Bool, pressing: Bool,
                          firstShow: Bool) -> TimeInterval? {
        guard shown, onScreen, !voiceOver, !pressing else { return nil }
        return firstShow ? 6 : 3
    }

    /// Where a tap shows the hidden bar: along the top of the glass, but not at the right, where Windows has the
    /// buttons of a full-screen window.
    static func strip(glass: CGRect, picture: CGRect) -> CGRect {
        let right = min(glass.maxX, picture.maxX) - 150
        return CGRect(x: glass.minX, y: glass.minY, width: max(0, right - glass.minX), height: 24)
    }

    /// The bar opens right below the finger that tapped the top, so a quick second tap must not press a button.
    static func takesPress(afterTop seconds: TimeInterval) -> Bool { seconds > 0.35 }
}
