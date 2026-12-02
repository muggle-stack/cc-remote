import AppKit
import ApplicationServices
import ScreenCaptureKit

struct Request: Decodable {
    let action: String
    let app_id: String?
    let window_id: UInt32?
    let query: String?
    let screenshot: Bool?
    let snapshot_id: String?
    let control_id: Int?
    let expected_text: String?
    let text: String?
    let point: WindowPoint?
    let to: WindowPoint?
    let button: MouseButton?
    let click_count: Int?
    let direction: ScrollDirection?
    let pixels: Int?
    let key: String?
    let prefix: String?
    let suffix: String?
    let selection: TextSelection?
    let ax_action: String?
}

enum TextSelection: String, Decodable {
    case text, cursor_before, cursor_after
}

private func attribute<T>(_ element: AXUIElement, _ name: String) -> T? {
    var value: CFTypeRef?
    guard AXUIElementCopyAttributeValue(element, name as CFString, &value) == .success else {
        return nil
    }
    return value as? T
}

private func elementAttribute(_ element: AXUIElement, _ name: String) -> AXUIElement? {
    guard let value: CFTypeRef = attribute(element, name),
          CFGetTypeID(value) == AXUIElementGetTypeID() else { return nil }
    return (value as! AXUIElement)
}

private func bounds(_ element: AXUIElement) -> CGRect? {
    guard let rawPosition: CFTypeRef = attribute(element, kAXPositionAttribute),
          let rawSize: CFTypeRef = attribute(element, kAXSizeAttribute),
          CFGetTypeID(rawPosition) == AXValueGetTypeID(),
          CFGetTypeID(rawSize) == AXValueGetTypeID() else { return nil }
    var position = CGPoint.zero
    var size = CGSize.zero
    guard AXValueGetValue(rawPosition as! AXValue, .cgPoint, &position),
          AXValueGetValue(rawSize as! AXValue, .cgSize, &size) else { return nil }
    return CGRect(origin: position, size: size)
}

private func sameBounds(_ left: CGRect, _ right: CGRect) -> Bool {
    abs(left.minX - right.minX) <= 2 && abs(left.minY - right.minY) <= 2 &&
        abs(left.width - right.width) <= 2 && abs(left.height - right.height) <= 2
}

private func actionNames(_ element: AXUIElement) -> [String] {
    var values: CFArray?
    guard AXUIElementCopyActionNames(element, &values) == .success,
          let names = values as? [String] else { return [] }
    return names
}

private func canEdit(_ element: AXUIElement) -> Bool {
    var settable: DarwinBoolean = false
    return AXUIElementIsAttributeSettable(element, kAXValueAttribute as CFString, &settable) == .success &&
        settable.boolValue
}

private func comparableText(_ text: String) -> String {
    // Some contentEditable fields expose zero-width placeholders when empty.
    let empty = text.unicodeScalars.allSatisfy {
        CharacterSet.whitespacesAndNewlines.contains($0) || $0.value == 0x200B || $0.value == 0xFEFF
    }
    return empty ? "" : text
}

private struct ControlSignature: Equatable {
    let role: String
    let subrole: String?
    let title: String?
    let details: String?
    let identifier: String?

    init(_ element: AXUIElement, role: String) {
        self.role = role
        subrole = attribute(element, kAXSubroleAttribute)
        title = attribute(element, kAXTitleAttribute)
        details = attribute(element, kAXDescriptionAttribute)
        identifier = attribute(element, kAXIdentifierAttribute)
    }

    var textInput: Bool {
        subrole != kAXSecureTextFieldSubrole && (role == kAXTextAreaRole || role == kAXTextFieldRole)
    }
}

private struct Control {
    let element: AXUIElement
    let signature: ControlSignature
    let value: String?
    let actions: [String]
    let editable: Bool

    var pressable: Bool { actions.contains(kAXPressAction) }

    init?(_ element: AXUIElement) {
        guard let role: String = attribute(element, kAXRoleAttribute) else { return nil }
        let signature = ControlSignature(element, role: role)
        guard signature.subrole != kAXSecureTextFieldSubrole else { return nil }
        self.element = element
        self.signature = signature
        value = signature.textInput || role == kAXStaticTextRole
            ? attribute(element, kAXValueAttribute) : nil
        actions = actionNames(element)
        editable = signature.textInput && canEdit(element)
    }

    var label: String {
        [signature.title, signature.details].compactMap { $0 }.joined(separator: " ")
    }

    func row(id: Int) -> [String: Any] {
        var row: [String: Any] = ["control_id": id, "role": signature.role,
                                  "pressable": pressable, "editable": editable]
        if !actions.isEmpty { row["actions"] = actions }
        if !label.isEmpty { row["label"] = String(label.prefix(300)) }
        if let value {
            row["value"] = String(comparableText(value).prefix(2_000))
        }
        return row
    }
}

private struct Window {
    let captured: SCWindow
    let app: NSRunningApplication
    let bundleID: String
    let launchedAt: Date?
    let sharesBounds: Bool

    var id: UInt32 { captured.windowID }

    var row: [String: Any] {
        ["window_id": id, "app": bundleID,
         "title": captured.title ?? "", "width": Int(captured.frame.width),
         "height": Int(captured.frame.height)]
    }

    func accessibilityWindow(in application: AXUIElement) throws -> AXUIElement {
        let windows: [AXUIElement] = attribute(application, kAXWindowsAttribute) ?? []
        let candidates = windows.filter {
            let minimized: Bool? = attribute($0, kAXMinimizedAttribute)
            return minimized != true && bounds($0).map { sameBounds($0, captured.frame) } == true
        }
        if let title = captured.title, !title.isEmpty {
            let titled = candidates.filter { (attribute($0, kAXTitleAttribute) as String?) == title }
            if titled.count == 1 { return titled[0] }
        }
        if !sharesBounds, candidates.count == 1 { return candidates[0] }
        throw ComputerError("The capture could not be matched to a unique accessibility window.")
    }
}

private struct Snapshot {
    let id = UUID().uuidString
    let createdAt = ProcessInfo.processInfo.systemUptime
    let window: Window
    let accessibilityWindow: AXUIElement?
    let focusedControl: AXUIElement?
    let imageSize: CGSize?
    let controls: [Control]
}

@MainActor
final class Computer {
    private let access: AppAccess
    private let cursor = CursorOverlay()
    private var snapshot: Snapshot?

    init(restrictedApps: Set<String>, connection: ControllerConnection) {
        access = AppAccess(restrictedApps: restrictedApps, connection: connection)
        AXUIElementSetMessagingTimeout(AXUIElementCreateSystemWide(), 0.4)
    }

    func handle(_ request: Request) async throws -> [String: Any] {
        switch request.action {
        case "status":
            try await access.refreshGrants()
            return ["accessibility": AXIsProcessTrusted(),
                    "screen_recording": CGPreflightScreenCaptureAccess(),
                    "key_events": CGPreflightPostEventAccess(),
                    "pointer_events": DesktopInput.supportsPointerEvents,
                    "desktop": DesktopSession.current.rawValue,
                    "controller": access.connection.identity?.name as Any? ?? NSNull(),
                    "remembered_approvals_available": access.storeAvailable,
                    "restricted_apps": access.restrictedApps.sorted()]
        case "list_apps":
            return ["apps": access.list(query: request.query ?? "")]
        case "open_app":
            guard let id = request.app_id else { throw ComputerError("Choose an app id from list_apps.") }
            return try await access.open(id)
        case "windows":
            return ["windows": try await windows().filter { request.app_id == nil || $0.bundleID == request.app_id }.map(\.row)]
        case "inspect":
            snapshot = nil
            guard let id = request.window_id,
                  let window = try await windows().first(where: { $0.id == id }) else {
                throw ComputerError("The window is closed or outside the configured apps.")
            }
            return try await inspect(window, query: request.query ?? "", screenshot: request.screenshot ?? true)
        case "click", "set_text", "press_return", "perform_action", "select_text",
             "click_at", "scroll", "drag", "press_key", "type_text", "paste":
            return try await act(request)
        default:
            throw ComputerError("Unknown computer action.")
        }
    }

    private func windows() async throws -> [Window] {
        try DesktopSession.requireActive()
        guard CGPreflightScreenCaptureAccess() else {
            throw ComputerError("Grant Screen Recording to this helper and start it again.")
        }
        let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
        try await access.refreshGrants()
        try DesktopSession.requireActive()
        let visible = content.windows.filter { window in
            window.windowLayer == 0 && window.frame.width >= 1 && window.frame.height >= 1
        }
        return visible.compactMap { window in
            guard let owner = window.owningApplication,
                  let app = NSRunningApplication(processIdentifier: owner.processID),
                  app.bundleIdentifier == owner.bundleIdentifier, access.permits(app) else { return nil }
            let sharesBounds = visible.contains {
                $0.windowID != window.windowID && $0.owningApplication?.processID == owner.processID &&
                    sameBounds($0.frame, window.frame)
            }
            return Window(captured: window, app: app, bundleID: owner.bundleIdentifier,
                          launchedAt: app.launchDate, sharesBounds: sharesBounds)
        }
    }

    private func inspect(_ window: Window, query: String, screenshot: Bool) async throws -> [String: Any] {
        var result = window.row
        var imageSize: CGSize?
        if screenshot {
            let configuration = SCStreamConfiguration()
            let frame = window.captured.frame
            let scale = min(1.5, 1_440 / max(frame.width, frame.height))
            configuration.width = max(1, Int(frame.width * scale))
            configuration.height = max(1, Int(frame.height * scale))
            configuration.showsCursor = false
            configuration.ignoreShadowsSingleWindow = true
            configuration.ignoreGlobalClipSingleWindow = true
            let filter = SCContentFilter(desktopIndependentWindow: window.captured)
            let image: CGImage = try await withCheckedThrowingContinuation { continuation in
                SCScreenshotManager.captureImage(contentFilter: filter, configuration: configuration) { image, error in
                    if let image {
                        continuation.resume(returning: image)
                    } else {
                        continuation.resume(throwing: error ?? ComputerError("Window screenshot is unavailable."))
                    }
                }
            }
            guard let jpeg = NSBitmapImageRep(cgImage: image).representation(
                using: .jpeg, properties: [.compressionFactor: 0.8]
            ) else { throw ComputerError("The window screenshot could not be encoded.") }
            result["jpeg_base64"] = jpeg.base64EncodedString()
            result["image_width"] = image.width
            result["image_height"] = image.height
            imageSize = CGSize(width: image.width, height: image.height)
        }

        try await access.refreshGrants()
        try DesktopSession.requireActive()
        guard access.permits(window.app) else {
            throw ComputerError("The observed app closed or its access changed during inspection.")
        }
        let trusted = AXIsProcessTrusted()
        result["accessibility"] = trusted
        let application = AXUIElementCreateApplication(window.app.processIdentifier)
        let root = trusted ? try? window.accessibilityWindow(in: application) : nil
        if trusted && root == nil {
            result["accessibility_error"] = "The window could not be uniquely matched to accessibility controls."
        }
        let (controls, truncated) = root.map { inspectControls($0, query: query) } ?? ([], false)
        let focused = root == nil ? nil : elementAttribute(application, kAXFocusedUIElementAttribute)
        let observed = Snapshot(window: window, accessibilityWindow: root, focusedControl: focused,
                                imageSize: imageSize, controls: controls)
        snapshot = observed
        result["snapshot_id"] = observed.id
        result["controls"] = controls.enumerated().map { $0.element.row(id: $0.offset) }
        if let focused, let index = controls.firstIndex(where: { CFEqual(focused, $0.element) }) {
            result["focused_control_id"] = index
        }
        result["truncated"] = truncated
        return result
    }

    private func inspectControls(_ root: AXUIElement, query: String) -> ([Control], Bool) {
        let deadline = ProcessInfo.processInfo.systemUptime + 3
        var pending = [root]
        var visited = Set<AXUIElement>()
        var controls: [Control] = []
        var truncated = false
        while let element = pending.popLast() {
            if visited.count >= 4_000 || controls.count >= 160 ||
                ProcessInfo.processInfo.systemUptime >= deadline {
                truncated = true
                break
            }
            guard visited.insert(element).inserted else { continue }
            if let control = Control(element) {
                let fields = [control.label, control.value ?? "", control.signature.role]
                if query.isEmpty
                    ? !control.actions.isEmpty || control.editable || !comparableText(control.value ?? "").isEmpty
                    : fields.contains(where: { $0.localizedCaseInsensitiveContains(query) }) {
                    controls.append(control)
                }
            }
            let children: [AXUIElement] = attribute(element, kAXChildrenAttribute) ?? []
            pending.append(contentsOf: children.reversed())
        }
        return (controls, truncated)
    }

    private func act(_ request: Request) async throws -> [String: Any] {
        try DesktopSession.requireActive()
        guard AXIsProcessTrusted() else {
            throw ComputerError("Grant Accessibility to this helper and start it again.")
        }
        guard let saved = snapshot, request.snapshot_id == saved.id,
              ProcessInfo.processInfo.systemUptime - saved.createdAt < 120 else {
            throw ComputerError("Inspect the target window again before acting.")
        }
        // Consume the observation before dispatch so a retry needs a fresh view of the app.
        snapshot = nil
        let original = saved.window
        guard let launchedAt = original.launchedAt, let current = try await windows().first(where: {
            $0.id == original.id && $0.app.processIdentifier == original.app.processIdentifier &&
                $0.launchedAt == launchedAt && $0.bundleID == original.bundleID
        }) else { throw ComputerError("The observed window is no longer available.") }
        try DesktopSession.requireActive()
        let application = AXUIElementCreateApplication(current.app.processIdentifier)
        let status: String
        switch request.action {
        case "click_at", "scroll", "drag":
            try await actOnPoint(request, saved: saved, current: current)
            status = "dispatched"
        case "press_key", "type_text", "paste":
            status = try actOnFocus(request, saved: saved, current: current, application: application)
        default:
            status = try actOnControl(request, saved: saved, current: current, application: application)
        }
        return ["status": status]
    }

    private func requireWindow(_ saved: Snapshot, current: Window, application: AXUIElement) throws -> AXUIElement {
        guard let observed = saved.accessibilityWindow else {
            throw ComputerError("Accessibility did not identify this window in the last inspection.")
        }
        let root = try current.accessibilityWindow(in: application)
        guard CFEqual(root, observed) else {
            throw ComputerError("The accessibility window changed. Inspect it again.")
        }
        return root
    }

    private func actOnControl(_ request: Request, saved: Snapshot, current: Window,
                              application: AXUIElement) throws -> String {
        let root = try requireWindow(saved, current: current, application: application)
        guard let id = request.control_id, saved.controls.indices.contains(id) else {
            throw ComputerError("Choose a control from the latest inspection.")
        }
        let control = saved.controls[id]
        let target = control.element
        guard belongs(target, to: root),
              let live = Control(target), live.signature == control.signature,
              (attribute(target, kAXEnabledAttribute) as Bool?) != false else {
            throw ComputerError("The control changed or is no longer available. Inspect it again.")
        }
        switch request.action {
        case "click":
            guard live.pressable else { throw ComputerError("This control does not offer an Accessibility press action.") }
            try pressControl(target, in: current)
        case "set_text":
            try checkText(live, expected: request.expected_text)
            guard live.editable, let text = request.text, text.utf8.count <= 4_096 else {
                throw ComputerError("The control must expose a writable text value and input is limited to 4096 bytes.")
            }
            try checkMutation(AXUIElementSetAttributeValue(target, kAXValueAttribute as CFString, text as CFString))
            if let value: String = attribute(target, kAXValueAttribute),
               comparableText(value) == comparableText(text) {
                return "value_observed"
            }
        case "press_return":
            try checkText(live, expected: request.expected_text)
            guard let expected = request.expected_text, !expected.isEmpty else {
                throw ComputerError("Return requires an explicitly verified nonempty field.")
            }
            let focused = try requireFocus(application, window: root)
            guard let focused, CFEqual(focused, target) else {
                throw ComputerError("The observed text field must have focus in the target window.")
            }
            let input = try DesktopInput(pid: current.app.processIdentifier, windowID: current.id,
                                         frame: current.captured.frame)
            try input.press(AppShortcut("Return"))
        case "perform_action":
            guard let name = request.ax_action, control.actions.contains(name), live.actions.contains(name) else {
                throw ComputerError("Choose an Accessibility action listed for this control.")
            }
            if name == kAXPressAction {
                try pressControl(target, in: current)
            } else {
                try checkMutation(AXUIElementPerformAction(target, name as CFString))
            }
        case "select_text":
            try selectText(request, in: live)
        default:
            throw ComputerError("Unknown computer action.")
        }
        return "dispatched"
    }

    private func pressControl(_ target: AXUIElement, in window: Window) throws {
        let frame = window.captured.frame
        let visible = bounds(target)?.intersection(frame)
        try checkMutation(AXUIElementPerformAction(target, kAXPressAction as CFString))
        if let visible, !visible.isEmpty {
            cursor.show(at: CGPoint(x: visible.midX, y: visible.midY), in: frame, windowID: window.id)
        }
    }

    private func actOnPoint(_ request: Request, saved: Snapshot, current: Window) async throws {
        guard let size = saved.imageSize, let requestedPoint = request.point,
              !current.sharesBounds, current.captured.frame == saved.window.captured.frame else {
            throw ComputerError("Inspect the window with a screenshot before sending a pointer event.")
        }
        let windowSize = current.captured.frame.size
        let point = try requestedPoint.local(in: windowSize, imageSize: size)
        let input = try DesktopInput(pid: current.app.processIdentifier, windowID: current.id,
                                     frame: current.captured.frame)
        switch request.action {
        case "click_at":
            try input.click(at: point, button: request.button ?? .left, count: request.click_count ?? 1)
            cursor.show(at: input.screenPoint(for: point), in: input.frame, windowID: current.id)
        case "scroll":
            guard let direction = request.direction else { throw ComputerError("Choose a scroll direction.") }
            try input.scroll(at: point, direction: direction, pixels: request.pixels ?? 300)
            cursor.show(at: input.screenPoint(for: point), in: input.frame, windowID: current.id)
        case "drag":
            guard let to = request.to else { throw ComputerError("Choose an end point for the drag.") }
            try await input.drag(from: point, to: to.local(in: windowSize, imageSize: size)) { point in
                cursor.show(at: point, in: input.frame, windowID: current.id)
            }
        default:
            throw ComputerError("Unknown pointer action.")
        }
    }

    private func actOnFocus(_ request: Request, saved: Snapshot, current: Window,
                            application: AXUIElement) throws -> String {
        let root = try requireWindow(saved, current: current, application: application)
        let focused = try requireFocus(application, window: root)
        switch (saved.focusedControl, focused) {
        case (nil, nil): break
        case let (observed?, live?) where CFEqual(observed, live): break
        default: throw ComputerError("The focused control changed. Inspect the window again.")
        }
        if request.action == "paste", let focused, let text = request.text {
            return try pasteText(text, in: focused)
        }
        let input = try DesktopInput(pid: current.app.processIdentifier, windowID: current.id,
                                     frame: current.captured.frame)
        if request.action == "press_key", let key = request.key {
            try input.press(AppShortcut(key))
        } else if request.action == "type_text", let text = request.text, focused != nil {
            try input.type(text)
        } else {
            throw ComputerError("Choose a key or focus a text field in the target window first.")
        }
        return "dispatched"
    }

    private func pasteText(_ text: String, in target: AXUIElement) throws -> String {
        guard !text.isEmpty, text.utf8.count <= 64 * 1024 else {
            throw ComputerError("Paste between 1 and 65536 bytes of text.")
        }
        guard let control = Control(target), control.signature.textInput, let value = control.value,
              let selection: CFTypeRef = attribute(target, kAXSelectedTextRangeAttribute),
              CFGetTypeID(selection) == AXValueGetTypeID() else {
            throw ComputerError("Paste needs a focused text control with an Accessibility selection.")
        }
        let content = value as NSString
        var range = CFRange()
        guard AXValueGetValue(selection as! AXValue, .cfRange, &range),
              range.location >= 0, range.location <= content.length,
              range.length >= 0, range.length <= content.length - range.location else {
            throw ComputerError("The app did not report a valid text selection. Inspect before pasting.")
        }
        let expected = content.replacingCharacters(in: NSRange(location: range.location, length: range.length), with: text)
        try checkMutation(AXUIElementSetAttributeValue(target, kAXSelectedTextAttribute as CFString, text as CFString))
        let after: String? = attribute(target, kAXValueAttribute)
        return after == expected ? "value_observed" : "dispatched"
    }

    private func selectText(_ request: Request, in control: Control) throws {
        guard control.signature.textInput, let value = control.value,
              let text = request.text, !text.isEmpty, text.utf8.count <= 4_096 else {
            throw ComputerError("Choose text in an observed text field.")
        }
        let content = value as NSString
        let prefix = (request.prefix ?? "") as NSString
        let suffix = (request.suffix ?? "") as NSString
        var offset = 0
        var match: NSRange?
        while offset < content.length {
            let range = content.range(of: text, range: NSRange(location: offset, length: content.length - offset))
            if range.location == NSNotFound { break }
            offset = NSMaxRange(range)
            guard range.location >= prefix.length, offset + suffix.length <= content.length,
                  content.substring(with: NSRange(location: range.location - prefix.length, length: prefix.length)) == prefix as String,
                  content.substring(with: NSRange(location: offset, length: suffix.length)) == suffix as String
            else { continue }
            guard match == nil else { throw ComputerError("More than one match. Include adjacent text to select one.") }
            match = range
        }
        guard let match else { throw ComputerError("The text is no longer present in the field.") }
        var range: CFRange
        switch request.selection ?? .text {
        case .text: range = CFRange(location: match.location, length: match.length)
        case .cursor_before: range = CFRange(location: match.location, length: 0)
        case .cursor_after: range = CFRange(location: NSMaxRange(match), length: 0)
        }
        guard let axRange = AXValueCreate(.cfRange, &range) else {
            throw ComputerError("Could not create the selected text range.")
        }
        try checkMutation(AXUIElementSetAttributeValue(control.element, kAXSelectedTextRangeAttribute as CFString, axRange))
    }

    private func belongs(_ target: AXUIElement, to root: AXUIElement) -> Bool {
        var element: AXUIElement? = target
        for _ in 0..<80 {
            guard let current = element else { return false }
            if CFEqual(current, root) { return true }
            element = elementAttribute(current, kAXParentAttribute)
        }
        return false
    }

    private func checkText(_ control: Control, expected: String?) throws {
        guard control.signature.textInput, let value = control.value, let expected,
              expected.utf8.count <= 4_096, comparableText(value) == expected else {
            throw ComputerError("The text field no longer matches the observed text. Inspect before editing.")
        }
    }

    private func checkMutation(_ error: AXError) throws {
        guard error == .success else {
            throw ComputerError("Accessibility did not confirm the action (\(error.rawValue)). Inspect before retrying.")
        }
    }

    private func requireFocus(_ application: AXUIElement, window: AXUIElement) throws -> AXUIElement? {
        guard let focusedWindow = elementAttribute(application, kAXFocusedWindowAttribute),
              CFEqual(window, focusedWindow) else {
            throw ComputerError("The observed window must have focus within the target app.")
        }
        let focused = elementAttribute(application, kAXFocusedUIElementAttribute)
        if let focused, !belongs(focused, to: window)
            || (attribute(focused, kAXSubroleAttribute) as String?) == kAXSecureTextFieldSubrole {
            throw ComputerError("The focused control is outside the observed window or is a secure input.")
        }
        return focused
    }
}

@main
struct Main {
    @MainActor
    static func main() async {
        // ScreenCaptureKit uses the process's WindowServer connection even for single-window capture.
        NSApplication.shared.setActivationPolicy(.accessory)
        let arguments = Array(CommandLine.arguments.dropFirst())
        if arguments == ["--request-access"] {
            let options = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
            if !AXIsProcessTrustedWithOptions(options) {
                print("Enable cc-remote Computer under Privacy & Security > Accessibility.")
            }
            if !CGPreflightScreenCaptureAccess() && !CGRequestScreenCaptureAccess() {
                print("Enable cc-remote Computer under Privacy & Security > Screen & System Audio Recording.")
            }
            return
        }
        if arguments.count == 2, arguments[0] == "--revoke-app", validAppID(arguments[1]) {
            do {
                try await ApprovalStoreClient.revoke(arguments[1])
                return
            } catch {
                fail(error)
            }
        }
        guard !arguments.isEmpty, arguments.count.isMultiple(of: 2) else { usage() }
        var apps: Set<String> = []
        var socketPath: String?
        for index in stride(from: 0, to: arguments.count, by: 2) {
            let value = arguments[index + 1]
            switch arguments[index] {
            case "--connect" where socketPath == nil: socketPath = value
            case "--restrict-app" where validAppID(value): apps.insert(value)
            default: usage()
            }
        }
        guard let socketPath else { usage() }
        let connection: ControllerConnection
        do {
            connection = try connectToBridge(socketPath)
        } catch {
            fail(error)
        }
        let computer = Computer(restrictedApps: apps, connection: connection)
        do {
            // Leave the main run loop available for the cursor window while MCP is idle.
            for try await line in FileHandle.standardInput.bytes.lines {
                let reply: [String: Any]
                do {
                    try connection.requireLive()
                    let request = try JSONDecoder().decode(Request.self, from: Data(line.utf8))
                    let result = try await computer.handle(request)
                    try connection.requireLive()
                    reply = ["result": result]
                } catch is DecodingError {
                    reply = ["error": "Invalid computer request."]
                } catch {
                    reply = ["error": error.localizedDescription]
                }
                var data = try JSONSerialization.data(withJSONObject: reply)
                data.append(0x0A)
                try FileHandle.standardOutput.write(contentsOf: data)
            }
        } catch {
            fail(error)
        }
    }

    private static func connectToBridge(_ path: String) throws -> ControllerConnection {
        var address = sockaddr_un()
        let name = path.utf8CString
        guard name.count <= MemoryLayout.size(ofValue: address.sun_path) else {
            throw ComputerError("The local socket path is too long.")
        }
        let addressLength = socklen_t(MemoryLayout<sockaddr_un>.size)
        address.sun_len = UInt8(addressLength)
        address.sun_family = sa_family_t(AF_UNIX)
        withUnsafeMutableBytes(of: &address.sun_path) { buffer in
            name.withUnsafeBytes { bytes in
                buffer.copyMemory(from: bytes)
            }
        }
        let descriptor = socket(AF_UNIX, SOCK_STREAM, 0)
        guard descriptor >= 0 else { throw ComputerError("Unable to create the local socket.") }
        defer { if descriptor > STDERR_FILENO { close(descriptor) } }
        let connected = withUnsafePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                connect(descriptor, $0, addressLength)
            }
        }
        guard connected == 0 else { throw ComputerError("Unable to connect to the local MCP process.") }
        let connection = try ControllerConnection(socket: descriptor)
        guard dup2(descriptor, STDIN_FILENO) >= 0,
              dup2(descriptor, STDOUT_FILENO) >= 0 else {
            throw ComputerError("Unable to connect to the local MCP process.")
        }
        return connection
    }

    private static func fail(_ error: Error) -> Never {
        FileHandle.standardError.write(Data((error.localizedDescription + "\n").utf8))
        exit(1)
    }

    private static func usage() -> Never {
        let usage = "Start from the MCP server, or use --request-access or --revoke-app BUNDLE_ID.\n"
        FileHandle.standardError.write(Data(usage.utf8))
        exit(2)
    }
}
