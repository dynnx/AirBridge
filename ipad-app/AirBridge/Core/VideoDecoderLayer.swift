import AVFoundation
import CoreMedia

/// Feeds the PC's pictures to the layer that decodes and shows them at once. Used on one queue.
final class VideoDecoderLayer {
    enum Outcome {
        case shown(first: Bool)                         // `first`: after a new format or an error
        case skipped                                    // waiting for a key frame
        case needsKey                                   // ask the PC for a key frame now
    }

    private let layer: AVSampleBufferDisplayLayer
    private var format: CMVideoFormatDescription?
    private var waitingForKey: Bool = true
    private var askedAt: UInt64 = 0

    init(layer: AVSampleBufferDisplayLayer) {
        self.layer = layer
    }

    /// `record` is an avcC (H.264) or hvcC (HEVC) record. The last picture stays until the next key frame.
    func configure(hevc: Bool, record: Data) -> Bool {
        let bytes = [UInt8](record)
        format = hevc ? VideoDecoderLayer.formatHEVC(bytes) : VideoDecoderLayer.formatH264(bytes)
        waitForKey()
        return format != nil
    }

    /// The next frames belong to another stream or some are missing.
    func waitForKey() {
        waitingForKey = true
        askedAt = DispatchTime.now().uptimeNanoseconds   // a stream starts with one, so do not ask at once
    }

    /// Takes the picture off the screen.
    func clear() {
        format = nil
        waitingForKey = true
        layer.flushAndRemoveImage()
    }

    func show(_ frame: Data, isKey: Bool) -> Outcome {
        guard let format = format, !frame.isEmpty else { return .skipped }
        if layer.status == .failed || layer.requiresFlushToResumeDecoding {
            layer.flush()
            if !waitingForKey {
                waitingForKey = true
                askedAt = 0
            }
        }
        if waitingForKey && !isKey {
            let now: UInt64 = DispatchTime.now().uptimeNanoseconds
            guard now > askedAt + 500_000_000 else { return .skipped }
            askedAt = now
            return .needsKey
        }
        guard let sample = VideoDecoderLayer.sample(frame, format, isKey: isKey) else {
            waitingForKey = true
            askedAt = DispatchTime.now().uptimeNanoseconds
            return .needsKey
        }
        let first: Bool = waitingForKey
        waitingForKey = false
        layer.enqueue(sample)
        return .shown(first: first)
    }

    // MARK: formats

    /// avcC: the parameter sets are in two lists, SPS and PPS, each with its count and 16-bit sizes.
    private static func formatH264(_ record: [UInt8]) -> CMVideoFormatDescription? {
        guard record.count > 6 else { return nil }
        var sets: [[UInt8]] = []
        var at: Int = 5
        let masks: [UInt8] = [0x1F, 0xFF]
        for mask in masks {
            guard at < record.count else { return nil }
            let count = Int(record[at] & mask)
            at += 1
            guard readSets(record, &at, count, into: &sets) else { return nil }
        }
        guard sets.count >= 2 else { return nil }
        var result: CMVideoFormatDescription?
        let sizes: [Int] = sets.map { $0.count }
        let status: OSStatus = withPointers(to: sets) { (pointers: [UnsafePointer<UInt8>]) -> OSStatus in
            CMVideoFormatDescriptionCreateFromH264ParameterSets(
                allocator: kCFAllocatorDefault, parameterSetCount: pointers.count,
                parameterSetPointers: pointers, parameterSetSizes: sizes,
                nalUnitHeaderLength: 4, formatDescriptionOut: &result)
        }
        return status == noErr ? result : nil
    }

    /// hvcC: after 22 bytes a list of arrays, one per NAL type (32 VPS, 33 SPS, 34 PPS; others are left out).
    private static func formatHEVC(_ record: [UInt8]) -> CMVideoFormatDescription? {
        guard record.count > 23 else { return nil }
        var sets: [[UInt8]] = []
        var types: Set<UInt8> = []
        var at: Int = 23
        for _ in 0..<Int(record[22]) {
            guard at + 3 <= record.count else { return nil }
            let type: UInt8 = record[at] & 0x3F
            let count: Int = Int(record[at + 1]) << 8 | Int(record[at + 2])
            at += 3
            var found: [[UInt8]] = []
            guard readSets(record, &at, count, into: &found) else { return nil }
            if type >= 32 && type <= 34 && !found.isEmpty {
                types.insert(type)
                sets.append(contentsOf: found)
            }
        }
        guard types.count == 3 else { return nil }
        var result: CMVideoFormatDescription?
        let sizes: [Int] = sets.map { $0.count }
        let status: OSStatus = withPointers(to: sets) { (pointers: [UnsafePointer<UInt8>]) -> OSStatus in
            CMVideoFormatDescriptionCreateFromHEVCParameterSets(
                allocator: kCFAllocatorDefault, parameterSetCount: pointers.count,
                parameterSetPointers: pointers, parameterSetSizes: sizes,
                nalUnitHeaderLength: 4, extensions: nil, formatDescriptionOut: &result)
        }
        return status == noErr ? result : nil
    }

    private static func readSets(_ record: [UInt8], _ at: inout Int, _ count: Int,
                                 into sets: inout [[UInt8]]) -> Bool {
        for _ in 0..<count {
            guard at + 2 <= record.count else { return false }
            let size: Int = Int(record[at]) << 8 | Int(record[at + 1])
            at += 2
            guard size > 0, at + size <= record.count else { return false }
            sets.append(Array(record[at..<(at + size)]))
            at += size
        }
        return true
    }

    /// The sets back to back, so that one stable buffer backs all the pointers.
    private static func withPointers(to sets: [[UInt8]],
                                     _ body: ([UnsafePointer<UInt8>]) -> OSStatus) -> OSStatus {
        let joined: [UInt8] = sets.flatMap { $0 }
        return joined.withUnsafeBufferPointer { (buffer: UnsafeBufferPointer<UInt8>) -> OSStatus in
            guard let base = buffer.baseAddress else { return -1 }
            var pointers: [UnsafePointer<UInt8>] = []
            var offset: Int = 0
            for set in sets {
                pointers.append(base + offset)
                offset += set.count
            }
            return body(pointers)
        }
    }

    private static func sample(_ frame: Data, _ format: CMVideoFormatDescription, isKey: Bool) -> CMSampleBuffer? {
        var made: CMBlockBuffer?
        guard CMBlockBufferCreateWithMemoryBlock(
            allocator: kCFAllocatorDefault, memoryBlock: nil, blockLength: frame.count,
            blockAllocator: kCFAllocatorDefault, customBlockSource: nil, offsetToData: 0,
            dataLength: frame.count, flags: kCMBlockBufferAssureMemoryNowFlag,
            blockBufferOut: &made) == noErr, let block = made else { return nil }
        let copied: OSStatus = frame.withUnsafeBytes { (bytes: UnsafeRawBufferPointer) -> OSStatus in
            guard let base = bytes.baseAddress else { return -1 }
            return CMBlockBufferReplaceDataBytes(with: base, blockBuffer: block, offsetIntoDestination: 0,
                                                 dataLength: bytes.count)
        }
        guard copied == noErr else { return nil }
        var ready: CMSampleBuffer?
        var size: Int = frame.count
        guard CMSampleBufferCreateReady(
            allocator: kCFAllocatorDefault, dataBuffer: block, formatDescription: format, sampleCount: 1,
            sampleTimingEntryCount: 0, sampleTimingArray: nil, sampleSizeEntryCount: 1,
            sampleSizeArray: &size, sampleBufferOut: &ready) == noErr, let sample = ready else { return nil }
        if let list = CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: true) as? [NSMutableDictionary],
           let attachments = list.first {
            attachments[kCMSampleAttachmentKey_DisplayImmediately] = true
            attachments[kCMSampleAttachmentKey_NotSync] = !isKey
        }
        return sample
    }
}
