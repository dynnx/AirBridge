import CoreGraphics

/// Where the PC's picture lies on the glass, and from there to the numbers the PC understands.
struct PictureMap {
    /// The part of the view that is free for the picture (without the on-screen keyboard).
    var area: CGRect = .zero
    var video: CGSize = .zero
    var fill = false

    /// The whole picture; with Fill it reaches beyond the area.
    var picture: CGRect {
        guard video.width > 0, video.height > 0, area.width > 0, area.height > 0 else { return area }
        let wide = area.width / video.width
        let high = area.height / video.height
        let scale = fill ? max(wide, high) : min(wide, high)
        let size = CGSize(width: video.width * scale, height: video.height * scale)
        return CGRect(x: area.midX - size.width / 2, y: area.midY - size.height / 2,
                      width: size.width, height: size.height)
    }

    /// False on the black bars. A little beside the picture still counts, so its edges are easy to hit.
    func contains(_ point: CGPoint) -> Bool {
        picture.intersection(area).insetBy(dx: -12, dy: -12).contains(point)
    }

    /// 0 to 65535 across the picture.
    func numbers(_ point: CGPoint) -> (x: UInt16, y: UInt16) {
        let rect = picture
        guard rect.width > 0, rect.height > 0 else { return (0, 0) }
        return (Self.number((point.x - rect.minX) / rect.width), Self.number((point.y - rect.minY) / rect.height))
    }

    private static func number(_ part: CGFloat) -> UInt16 {
        let limited = min(max(part, 0), 1)
        return UInt16((limited * 65_535).rounded())
    }
}
