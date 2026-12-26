import AVFoundation
import os

/// Plays the PC's sound: 48 kHz stereo, signed 16 bit, about 30 ms behind and never further.
///
/// `play` may be called on any one queue. Starting and stopping the sound system can take a moment, so
/// that happens on a queue of its own and never holds up the picture.
final class AudioPlayer {
    static let rate: Double = 48_000

    private let queue = DispatchQueue(label: "airbridge.audio", qos: .userInitiated)
    private let ring = AudioRing()
    // Only used on `queue`.
    private var wanted: Bool = false
    private var engine: AVAudioEngine?
    private var observers: [NSObjectProtocol] = []

    // Only used by the caller of play, start and stop.
    private var started: Bool = false

    init() {
        let center = NotificationCenter.default
        let session = AVAudioSession.sharedInstance()
        observers.append(center.addObserver(forName: AVAudioSession.interruptionNotification, object: session,
                                            queue: nil) { [weak self] (note: Notification) in
            let raw: UInt = (note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt) ?? 0
            let over: Bool = raw == AVAudioSession.InterruptionType.ended.rawValue
            self?.queue.async { [weak self] in
                if over { self?.rebuild() } else { self?.tearDown() }
            }
        })
        observers.append(center.addObserver(forName: AVAudioSession.mediaServicesWereResetNotification,
                                            object: session, queue: nil) { [weak self] _ in
            self?.queue.async { [weak self] in self?.rebuild() }
        })
        // Headphones came or went: the engine stops by itself and has to be started afresh.
        observers.append(center.addObserver(forName: .AVAudioEngineConfigurationChange, object: nil,
                                            queue: nil) { [weak self] (note: Notification) in
            let changed: AVAudioEngine? = note.object as? AVAudioEngine
            self?.queue.async { [weak self] in
                guard let self = self, let changed = changed, changed === self.engine else { return }
                self.rebuild()
            }
        })
    }

    deinit {
        for observer in observers { NotificationCenter.default.removeObserver(observer) }
    }

    func play(_ pcm: Data) {
        if !started { start() }
        ring.write(pcm)
    }

    private func start() {
        started = true
        ring.clear()
        queue.async { [weak self] in
            guard let self = self else { return }
            self.wanted = true
            self.rebuild()
        }
    }

    func stop() {
        guard started else { return }
        started = false
        queue.async { [weak self] in
            guard let self = self else { return }
            self.wanted = false
            self.tearDown()
            try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
        }
    }

    private func tearDown() {
        engine?.stop()
        engine = nil
        ring.clear()
    }

    private func rebuild() {
        tearDown()
        guard wanted else { return }
        let session = AVAudioSession.sharedInstance()
        do {
            try session.setCategory(.playback, mode: .default, options: [.mixWithOthers])
            try? session.setPreferredSampleRate(AudioPlayer.rate)
            try? session.setPreferredIOBufferDuration(0.005)
            try session.setActive(true)
            try startEngine()
        } catch {
            engine = nil
            // a call may be going on, or the sound system is just restarting
            queue.asyncAfter(deadline: .now() + 2) { [weak self] in
                guard let self = self, self.wanted, self.engine == nil else { return }
                self.rebuild()
            }
        }
    }

    private func startEngine() throws {
        guard let format = AVAudioFormat(standardFormatWithSampleRate: AudioPlayer.rate, channels: 2) else { return }
        let ring: AudioRing = self.ring
        let source = AVAudioSourceNode(format: format) {
            (silent: UnsafeMutablePointer<ObjCBool>, _: UnsafePointer<AudioTimeStamp>,
             frames: AVAudioFrameCount, output: UnsafeMutablePointer<AudioBufferList>) -> OSStatus in
            let buffers = UnsafeMutableAudioBufferListPointer(output)
            if !ring.read(Int(frames), into: buffers) { silent.pointee = true }
            return noErr
        }
        let new = AVAudioEngine()
        new.attach(source)
        new.connect(source, to: new.mainMixerNode, format: format)
        new.prepare()
        try new.start()
        engine = new
    }
}

/// The samples between the network and the speaker.
///
/// Nothing plays until the target is there; that evens out the network. If more piles up, because the PC's
/// clock runs a little faster or the network held some back, the surplus is dropped: one sample in some
/// hundreds, which nobody hears, or all of it at once when it is far too much.
final class AudioRing {
    private static let capacity = 48_000                    // frames, one second
    private static let least = 1_440                        // 30 ms
    private static let most = 3_840                         // 80 ms above the target

    private let samples: UnsafeMutablePointer<Float>        // left, right, left, ...
    private let lock: UnsafeMutablePointer<os_unfair_lock>
    // Only used while holding the lock.
    private var readAt: Int = 0
    private var filled: Int = 0
    private var target: Int = AudioRing.least
    private var average: Double = 0
    private var playing: Bool = false

    init() {
        samples = UnsafeMutablePointer<Float>.allocate(capacity: AudioRing.capacity * 2)
        samples.initialize(repeating: 0, count: AudioRing.capacity * 2)
        lock = UnsafeMutablePointer<os_unfair_lock>.allocate(capacity: 1)
        lock.initialize(to: os_unfair_lock())
    }

    deinit {
        samples.deallocate()
        lock.deallocate()
    }

    func clear() {
        os_unfair_lock_lock(lock)
        filled = 0
        playing = false
        os_unfair_lock_unlock(lock)
    }

    func write(_ pcm: Data) {
        let frames: Int = min(pcm.count / 4, AudioRing.capacity / 2)
        guard frames > 0 else { return }
        os_unfair_lock_lock(lock)
        defer { os_unfair_lock_unlock(lock) }
        if filled + frames > AudioRing.capacity { drop(filled + frames - AudioRing.capacity) }
        var at: Int = (readAt + filled) % AudioRing.capacity
        pcm.withUnsafeBytes { (bytes: UnsafeRawBufferPointer) -> Void in
            for frame in 0..<frames {
                let left = Int16(littleEndian: bytes.loadUnaligned(fromByteOffset: frame * 4, as: Int16.self))
                let right = Int16(littleEndian: bytes.loadUnaligned(fromByteOffset: frame * 4 + 2, as: Int16.self))
                samples[at * 2] = Float(left) / 32_768
                samples[at * 2 + 1] = Float(right) / 32_768
                at += 1
                if at == AudioRing.capacity { at = 0 }
            }
        }
        filled += frames
        if filled > target + AudioRing.most {
            drop(filled - target)
            average = Double(target)
        }
    }

    /// Called by the sound system. False if there was only silence to give.
    func read(_ frames: Int, into buffers: UnsafeMutableAudioBufferListPointer) -> Bool {
        os_unfair_lock_lock(lock)
        defer { os_unfair_lock_unlock(lock) }
        target = min(max(AudioRing.least, frames + 960), AudioRing.capacity / 2)
        if !playing && filled >= target {
            if filled > target + 480 { drop(filled - target) }
            playing = true
            average = Double(filled)
        }
        var given: Int = 0
        if playing {
            average += (Double(filled) - average) * 0.02
            if average > Double(target + 480) && filled > frames { drop(1) }
            given = min(frames, filled)
            if given < frames { playing = false }           // ran dry: gather the target again
        }
        for index in 0..<buffers.count {
            guard let memory = buffers[index].mData else { continue }
            let room: Int = Int(buffers[index].mDataByteSize) / MemoryLayout<Float>.size
            let channel: UnsafeMutablePointer<Float> = memory.assumingMemoryBound(to: Float.self)
            var at: Int = readAt
            let side: Int = min(index, 1)
            for frame in 0..<min(frames, room) {
                if frame < given {
                    channel[frame] = samples[at * 2 + side]
                    at += 1
                    if at == AudioRing.capacity { at = 0 }
                } else {
                    channel[frame] = 0
                }
            }
        }
        drop(given)
        return given > 0
    }

    private func drop(_ frames: Int) {
        let count: Int = min(frames, filled)
        readAt = (readAt + count) % AudioRing.capacity
        filled -= count
    }
}
