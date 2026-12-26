import Foundation

/// What travels on a connection, with the numbers of docs/APP-PROTOCOL.md.
enum MessageType {
    // from the PC (ping, hello and pairOK from both)
    static let config: UInt8 = 1
    static let frame: UInt8 = 2
    static let ping: UInt8 = 3
    static let audio: UInt8 = 5
    static let end: UInt8 = 7
    static let hello: UInt8 = 16
    static let secret: UInt8 = 17
    static let pairOK: UInt8 = 18
    static let state: UInt8 = 19
    // from the app
    static let shown: UInt8 = 32
    static let needKey: UInt8 = 33
    static let secretStored: UInt8 = 34
    static let request: UInt8 = 35
    static let touch: UInt8 = 36
    static let pen: UInt8 = 37
    static let pointer: UInt8 = 38
    static let scroll: UInt8 = 39
    static let key: UInt8 = 40
    static let text: UInt8 = 41
    static let size: UInt8 = 42
}

struct Message {
    static let headerSize = 16
    static let maxSize = 16 << 20

    var type: UInt8
    var flags: UInt8 = 0
    var time: UInt64 = 0
    var payload: Data = Data()

    init(_ type: UInt8, payload: Data = Data(), time: UInt64 = 0) {
        self.type = type
        self.payload = payload
        self.time = time
    }

    init(_ type: UInt8, json: [String: Any]) {
        let body: Data = (try? JSONSerialization.data(withJSONObject: json)) ?? Data("{}".utf8)
        self.init(type, payload: body)
    }

    /// A header and its payload in one piece.
    init?(_ data: Data) {
        guard data.count >= Message.headerSize,
              Int(data.integer(at: 0, bytes: 4)) == data.count - Message.headerSize else { return nil }
        type = data[data.startIndex + 4]
        flags = data[data.startIndex + 5]
        time = data.integer(at: 8, bytes: 8)
        payload = Data(data.dropFirst(Message.headerSize))          // starts at index 0 again
    }

    var isKeyFrame: Bool { flags & 1 == 1 }

    var json: [String: Any] {
        let value: Any? = try? JSONSerialization.jsonObject(with: payload)
        return (value as? [String: Any]) ?? [:]
    }

    var packed: Data {
        var data = Data(capacity: Message.headerSize + payload.count)
        data.append(Data(littleEndian: UInt32(payload.count)))
        data.append(type)
        data.append(flags)
        data.append(Data(littleEndian: UInt16(0)))
        data.append(Data(littleEndian: time))
        data.append(payload)
        return data
    }
}

extension Message {
    private static let maxText = 16 << 10

    /// Usually one message; none for an empty text, several for a very long one.
    static func input(_ event: AppModel.InputEvent) -> [Message] {
        var body = Data()
        switch event {
        case .touch(let all):
            let fingers = all.prefix(10)
            guard !fingers.isEmpty else { return [] }
            body.append(UInt8(fingers.count))
            for finger in fingers {
                body.append(finger.id)
                body.append(finger.phase)
                body.append(Data(littleEndian: finger.x))
                body.append(Data(littleEndian: finger.y))
            }
            return [Message(MessageType.touch, payload: body)]
        case .pen(let phase, let buttons, let x, let y, let pressure, let tiltX, let tiltY):
            body.append(phase)
            body.append(buttons)
            body.append(Data(littleEndian: x))
            body.append(Data(littleEndian: y))
            body.append(Data(littleEndian: min(pressure, 1024)))
            body.append(UInt8(bitPattern: tiltX))
            body.append(UInt8(bitPattern: tiltY))
            return [Message(MessageType.pen, payload: body)]
        case .pointer(let buttons, let x, let y):
            body.append(buttons)
            body.append(UInt8(0))
            body.append(Data(littleEndian: x))
            body.append(Data(littleEndian: y))
            return [Message(MessageType.pointer, payload: body)]
        case .scroll(let dx, let dy, let x, let y):
            body.append(Data(littleEndian: dx))
            body.append(Data(littleEndian: dy))
            body.append(Data(littleEndian: x))
            body.append(Data(littleEndian: y))
            return [Message(MessageType.scroll, payload: body)]
        case .key(let usage, let down):
            body.append(Data(littleEndian: usage))
            body.append(down ? UInt8(1) : UInt8(0))
            return [Message(MessageType.key, payload: body)]
        case .text(let text):
            var messages: [Message] = []
            for character in text {                                 // never cut inside a character
                let bytes = Data(String(character).utf8)
                if !body.isEmpty && body.count + bytes.count > maxText {
                    messages.append(Message(MessageType.text, payload: body))
                    body = Data()
                }
                body.append(bytes)
            }
            if !body.isEmpty { messages.append(Message(MessageType.text, payload: body)) }
            return messages
        }
    }
}
