import AppKit
import ApplicationServices
import Carbon.HIToolbox

func sameBounds(_ left: CGRect, _ right: CGRect) -> Bool {
    abs(left.minX - right.minX) <= 2 && abs(left.minY - right.minY) <= 2 &&
        abs(left.width - right.width) <= 2 && abs(left.height - right.height) <= 2
}

enum CoordinateSpace: String, Decodable {
    case screenshot, normalized
}

struct WindowPoint: Decodable {
    let x: Double
    let y: Double

    func local(in windowSize: CGSize, imageSize: CGSize, space: CoordinateSpace = .screenshot) throws -> CGPoint {
        let reference = space == .normalized ? CGSize(width: 1, height: 1) : imageSize
        guard x.isFinite, y.isFinite, x >= 0, y >= 0,
              x < reference.width, y < reference.height else {
            throw ComputerError("The point is outside the latest window screenshot.")
        }
        return CGPoint(x: x * windowSize.width / reference.width,
                       y: y * windowSize.height / reference.height)
    }
}

enum MouseButton: String, Decodable {
    case left, right, middle

    var events: (CGMouseButton, NSEvent.EventType, NSEvent.EventType) {
        switch self {
        case .left: return (.left, .leftMouseDown, .leftMouseUp)
        case .right: return (.right, .rightMouseDown, .rightMouseUp)
        case .middle: return (.center, .otherMouseDown, .otherMouseUp)
        }
    }
}

enum ScrollDirection: String, Decodable {
    case up, down, left, right

    func deltas(_ amount: Int32) -> (Int32, Int32) {
        switch self {
        case .up: return (amount, 0)
        case .down: return (-amount, 0)
        case .left: return (0, amount)
        case .right: return (0, -amount)
        }
    }
}

struct AppShortcut {
    let key: CGKeyCode
    let flags: CGEventFlags

    var isReturn: Bool { key == CGKeyCode(kVK_Return) || key == CGKeyCode(kVK_ANSI_KeypadEnter) }

    init(_ input: String) throws {
        let tokens = input.lowercased().split(separator: "+", omittingEmptySubsequences: false)
        guard let name = tokens.last, let code = Self.keyCodes[String(name)] else {
            throw ComputerError("Unknown key. Use a key such as a, Return, Tab, Left, F5 or Command+a.")
        }
        key = CGKeyCode(code)
        var modifiers: CGEventFlags = []
        for token in tokens.dropLast() {
            switch token {
            case "command", "cmd", "super", "meta": modifiers.insert(.maskCommand)
            case "control", "ctrl": modifiers.insert(.maskControl)
            case "option", "opt", "alt": modifiers.insert(.maskAlternate)
            case "shift": modifiers.insert(.maskShift)
            default: throw ComputerError("Unknown shortcut modifier.")
            }
        }
        flags = modifiers
    }

    private static let keyCodes: [String: Int] = {
        let letters = [kVK_ANSI_A, kVK_ANSI_B, kVK_ANSI_C, kVK_ANSI_D, kVK_ANSI_E, kVK_ANSI_F,
                       kVK_ANSI_G, kVK_ANSI_H, kVK_ANSI_I, kVK_ANSI_J, kVK_ANSI_K, kVK_ANSI_L,
                       kVK_ANSI_M, kVK_ANSI_N, kVK_ANSI_O, kVK_ANSI_P, kVK_ANSI_Q, kVK_ANSI_R,
                       kVK_ANSI_S, kVK_ANSI_T, kVK_ANSI_U, kVK_ANSI_V, kVK_ANSI_W, kVK_ANSI_X,
                       kVK_ANSI_Y, kVK_ANSI_Z]
        let digits = [kVK_ANSI_0, kVK_ANSI_1, kVK_ANSI_2, kVK_ANSI_3, kVK_ANSI_4, kVK_ANSI_5,
                      kVK_ANSI_6, kVK_ANSI_7, kVK_ANSI_8, kVK_ANSI_9]
        let keypad = [kVK_ANSI_Keypad0, kVK_ANSI_Keypad1, kVK_ANSI_Keypad2, kVK_ANSI_Keypad3,
                      kVK_ANSI_Keypad4, kVK_ANSI_Keypad5, kVK_ANSI_Keypad6, kVK_ANSI_Keypad7,
                      kVK_ANSI_Keypad8, kVK_ANSI_Keypad9]
        let functionKeys = [kVK_F1, kVK_F2, kVK_F3, kVK_F4, kVK_F5, kVK_F6, kVK_F7, kVK_F8,
                            kVK_F9, kVK_F10, kVK_F11, kVK_F12, kVK_F13, kVK_F14, kVK_F15,
                            kVK_F16, kVK_F17, kVK_F18, kVK_F19, kVK_F20]
        var keys = [
            "return": kVK_Return, "enter": kVK_Return, "escape": kVK_Escape, "esc": kVK_Escape,
            "tab": kVK_Tab, "space": kVK_Space, "backspace": kVK_Delete, "delete": kVK_ForwardDelete,
            "home": kVK_Home, "end": kVK_End, "pageup": kVK_PageUp, "pagedown": kVK_PageDown,
            "up": kVK_UpArrow, "down": kVK_DownArrow, "left": kVK_LeftArrow, "right": kVK_RightArrow,
            "equal": kVK_ANSI_Equal, "minus": kVK_ANSI_Minus, "comma": kVK_ANSI_Comma,
            "period": kVK_ANSI_Period, "slash": kVK_ANSI_Slash, "backslash": kVK_ANSI_Backslash,
            "semicolon": kVK_ANSI_Semicolon, "quote": kVK_ANSI_Quote, "grave": kVK_ANSI_Grave,
            "leftbracket": kVK_ANSI_LeftBracket, "rightbracket": kVK_ANSI_RightBracket,
            "kp_enter": kVK_ANSI_KeypadEnter, "kp_add": kVK_ANSI_KeypadPlus,
            "kp_subtract": kVK_ANSI_KeypadMinus, "kp_multiply": kVK_ANSI_KeypadMultiply,
            "kp_divide": kVK_ANSI_KeypadDivide, "kp_decimal": kVK_ANSI_KeypadDecimal,
        ]
        for (name, code) in zip("abcdefghijklmnopqrstuvwxyz", letters) {
            keys[String(name)] = code
        }
        for (index, code) in digits.enumerated() { keys[String(index)] = code }
        for (index, code) in keypad.enumerated() { keys["kp_\(index)"] = code }
        for (index, code) in functionKeys.enumerated() { keys["f\(index + 1)"] = code }
        return keys
    }()
}

@MainActor
struct DesktopInput {
    let pid: pid_t
    let windowID: CGWindowID
    let frame: CGRect
    private let source: CGEventSource

    // Core Graphics has no public setter for the window-local point.
    // Keep the dependency optional so keyboard and Accessibility actions still work without it.
    private typealias SetWindowLocation = @convention(c) (CGEvent, CGPoint) -> Void
    private static let setWindowLocation: SetWindowLocation? = {
        // Swift cannot import Darwin's RTLD_DEFAULT pointer macro.
        guard let symbol = dlsym(UnsafeMutableRawPointer(bitPattern: -2), "CGEventSetWindowLocation") else {
            return nil
        }
        return unsafeBitCast(symbol, to: SetWindowLocation.self)
    }()

    static var supportsPointerEvents: Bool { setWindowLocation != nil && CGPreflightPostEventAccess() }

    static func unchangedEditorText(observed: String?, current: String?) -> Bool {
        guard let observed, let current else { return false }
        return observed.utf8.elementsEqual(current.utf8)
    }

    static func matchesSubmissionText(observed: String?, current: String?, expected: String?) -> Bool {
        guard let current, unchangedEditorText(observed: observed, current: current),
              let expected, expected.utf8.count <= 4_096 else { return false }
        // Compare the live field to the snapshot before allowing for editor placeholders
        // that a harness may omit from its tool argument.
        let visible = current.replacingOccurrences(of: "\u{200B}", with: "")
                             .replacingOccurrences(of: "\u{FEFF}", with: "")
        guard visible.rangeOfCharacter(from: CharacterSet.whitespacesAndNewlines.inverted) != nil else { return false }
        return expected == current || expected == visible
    }

    init(pid: pid_t, windowID: CGWindowID, frame: CGRect) throws {
        guard CGPreflightPostEventAccess(), let source = CGEventSource(stateID: .privateState) else {
            throw ComputerError("macOS did not allow input events from this helper.")
        }
        self.pid = pid
        self.windowID = windowID
        self.frame = frame
        self.source = source
    }

    private func post(_ event: CGEvent) {
        event.setIntegerValueField(.mouseEventWindowUnderMousePointer, value: Int64(windowID))
        event.setIntegerValueField(.mouseEventWindowUnderMousePointerThatCanHandleThisEvent, value: Int64(windowID))
        event.postToPid(pid)
    }

    func screenPoint(for point: CGPoint) -> CGPoint {
        CGPoint(x: frame.minX + point.x, y: frame.minY + point.y)
    }

    private func mouse(_ type: NSEvent.EventType, at point: CGPoint, button: CGMouseButton,
                       number: Int, clicks: Int, pressure: Float) throws -> CGEvent {
        guard let setWindowLocation = Self.setWindowLocation else {
            throw ComputerError("This macOS build cannot direct pointer events to a window. Use Accessibility controls.")
        }
        let appKitPoint = CGPoint(x: point.x, y: frame.height - point.y)
        // Setting the CG mouse-window fields alone does not associate an event with an NSWindow.
        guard let event = NSEvent.mouseEvent(with: type, location: appKitPoint, modifierFlags: [],
                                             timestamp: ProcessInfo.processInfo.systemUptime,
                                             windowNumber: Int(windowID), context: nil,
                                             eventNumber: number, clickCount: clicks, pressure: pressure)?.cgEvent
        else {
            throw ComputerError("Could not create a pointer event for the target window.")
        }
        event.location = screenPoint(for: point)
        setWindowLocation(event, point)
        event.setIntegerValueField(.mouseEventButtonNumber, value: Int64(button.rawValue))
        return event
    }

    private var eventNumber: Int {
        Int(ProcessInfo.processInfo.systemUptime * 10_000) & Int(Int32.max)
    }

    func click(at point: CGPoint, button: MouseButton, count: Int) throws {
        guard (1...3).contains(count) else { throw ComputerError("Use a click count of 1, 2 or 3.") }
        let (kind, down, up) = button.events
        for clicks in 1...count {
            let number = eventNumber
            let press = try mouse(down, at: point, button: kind, number: number, clicks: clicks, pressure: 1)
            let release = try mouse(up, at: point, button: kind, number: number, clicks: clicks, pressure: 0)
            post(press)
            post(release)
        }
    }

    func scroll(at point: CGPoint, direction: ScrollDirection, pixels: Int) throws {
        guard (1...4_000).contains(pixels) else { throw ComputerError("Scroll by 1 to 4000 pixels.") }
        let (vertical, horizontal) = direction.deltas(Int32(pixels))
        guard let wheel = CGEvent(scrollWheelEvent2Source: source, units: .pixel, wheelCount: 2,
                                  wheel1: vertical, wheel2: horizontal, wheel3: 0) else {
            throw ComputerError("Could not create a scroll event.")
        }
        // AppKit can associate a mouse event with a window. Add the public wheel fields to it.
        let event = try mouse(.mouseMoved, at: point, button: .left, number: 0, clicks: 0, pressure: 0)
        event.type = .scrollWheel
        let fields: [CGEventField] = [
            .scrollWheelEventDeltaAxis1, .scrollWheelEventDeltaAxis2,
            .scrollWheelEventFixedPtDeltaAxis1, .scrollWheelEventFixedPtDeltaAxis2,
            .scrollWheelEventPointDeltaAxis1, .scrollWheelEventPointDeltaAxis2, .scrollWheelEventIsContinuous,
        ]
        for field in fields {
            event.setIntegerValueField(field, value: wheel.getIntegerValueField(field))
        }
        post(event)
    }

    func drag(from start: CGPoint, to end: CGPoint, beforeEvent: () throws -> Void,
              didMove: (CGPoint) -> Void) async throws {
        let number = eventNumber
        let press = try mouse(.leftMouseDown, at: start, button: .left, number: number, clicks: 1, pressure: 1)
        post(press)
        didMove(press.location)
        var lastPoint = start
        defer {
            if DesktopSession.current == .active,
               let release = try? mouse(.leftMouseUp, at: lastPoint, button: .left,
                                        number: number, clicks: 1, pressure: 0) {
                post(release)
            }
        }
        for step in 1...12 {
            try await Task.sleep(for: .milliseconds(16))
            try DesktopSession.requireActive()
            try beforeEvent()
            let fraction = CGFloat(step) / 12
            let point = CGPoint(x: start.x + (end.x - start.x) * fraction,
                                y: start.y + (end.y - start.y) * fraction)
            let event = try mouse(.leftMouseDragged, at: point, button: .left, number: number, clicks: 1, pressure: 1)
            post(event)
            didMove(event.location)
            lastPoint = point
        }
    }

    func press(_ key: AppShortcut) throws {
        try keyEvents(code: key.key, flags: key.flags, text: nil)
    }

    func type(_ text: String) throws {
        let hasControlCharacter = text.unicodeScalars.contains {
            $0.value < 0x20 || (0x7f...0x9f).contains($0.value)
        }
        guard !text.isEmpty, text.utf8.count <= 4_096, !hasControlCharacter else {
            throw ComputerError("Use type_text for up to 4096 bytes of printable text, or paste for multiline text.")
        }
        for character in text {
            try keyEvents(code: 0, flags: [], text: Array(String(character).utf16))
        }
    }

    private func keyEvents(code: CGKeyCode, flags: CGEventFlags, text: [UniChar]?) throws {
        guard let down = CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: true),
              let up = CGEvent(keyboardEventSource: source, virtualKey: code, keyDown: false) else {
            throw ComputerError("Could not create a keyboard event.")
        }
        down.flags = flags
        up.flags = flags
        if let text {
            down.keyboardSetUnicodeString(stringLength: text.count, unicodeString: text)
            up.keyboardSetUnicodeString(stringLength: text.count, unicodeString: text)
        }
        down.postToPid(pid)
        up.postToPid(pid)
    }
}
