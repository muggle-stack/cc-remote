import AppKit
import ApplicationServices
import ScreenCaptureKit

struct Request: Decodable {
    let action: String
    let cursor_run: String?
    let app: String?
    let app_id: String?
    let window_id: UInt32?
    let open: Bool?
    let query: String?
    let table: TableFilter?
    let screenshot: Bool?
    let wait_for: ClickExpectation?
    let snapshot_id: String?
    let control_id: Int?
    let expected_text: String?
    let text: String?
    let blur: Bool?
    let point: WindowPoint?
    let to: WindowPoint?
    let coordinate_space: CoordinateSpace?
    let button: MouseButton?
    let click_count: Int?
    let direction: ScrollDirection?
    let pixels: Int?
    let key: String?
    let prefix: String?
    let suffix: String?
    let selection: TextSelection?
    let ax_action: String?
    let actions: [Request]?
}

enum TextSelection: String, Decodable {
    case text, cursor_before, cursor_after
}

struct TableFilter: Decodable {
    let table_index: Int?
    let row_text: [String]?
    let column: String?

    func matches(index: Int, labels: [String], heading: String?) -> Bool {
        (table_index == nil || table_index == index)
            && (row_text ?? []).allSatisfy { query in
                labels.contains { $0.localizedCaseInsensitiveContains(query) }
            }
            && (column.map { heading?.localizedCaseInsensitiveContains($0) == true } ?? true)
    }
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

private func displayText(_ value: String) -> String {
    value.trimmingCharacters(in: .whitespacesAndNewlines.union(CharacterSet(charactersIn: "\u{200B}\u{FEFF}")))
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
    let placeholder: String?
    let actions: [String]
    let editable: Bool
    var caption: Caption?
    var tablePath: AXTablePath?
    var cellContext: AXCellContext?

    struct Caption {
        let element: AXUIElement
        let text: String
    }

    var pressable: Bool { actions.contains(kAXPressAction) }

    init?(_ element: AXUIElement) {
        guard let role: String = attribute(element, kAXRoleAttribute) else { return nil }
        let signature = ControlSignature(element, role: role)
        guard signature.subrole != kAXSecureTextFieldSubrole else { return nil }
        self.element = element
        self.signature = signature
        value = signature.textInput || role == kAXStaticTextRole
            ? attribute(element, kAXValueAttribute) : nil
        placeholder = signature.textInput ? attribute(element, kAXPlaceholderValueAttribute) : nil
        actions = actionNames(element)
        editable = signature.textInput && canEdit(element)
    }

    var label: String {
        [signature.title, signature.details].compactMap { $0 }.joined(separator: " ")
            .trimmingCharacters(in: .whitespacesAndNewlines)
    }

    var staticText: String {
        guard signature.role == kAXStaticTextRole else { return "" }
        return comparableText(value ?? label)
    }

    func matches(_ query: String) -> Bool {
        [label, value ?? "", signature.role, caption?.text ?? "", placeholder ?? ""].contains {
            $0.localizedCaseInsensitiveContains(query)
        }
    }

    func row(id: Int, interactive: Bool) -> [String: Any] {
        var row: [String: Any] = ["control_id": id, "role": signature.role,
                                  "pressable": pressable, "editable": editable]
        if !actions.isEmpty { row["actions"] = actions }
        let displayLabel = label.isEmpty ? caption?.text ?? "" : label
        if !displayLabel.isEmpty { row["label"] = String(displayLabel.prefix(300)) }
        if let caption, !label.isEmpty, caption.text != label {
            row["related_text"] = String(caption.text.prefix(300))
        }
        if interactive, let placeholder, !placeholder.isEmpty {
            row["placeholder"] = String(placeholder.prefix(300))
        }
        if let value {
            row["value"] = String(comparableText(value).prefix(2_000))
        }
        if let cellContext { row["table"] = cellContext.output }
        return row
    }
}

private struct AXTablePath {
    let table: Int
    var row: Int? = nil
    var column: Int? = nil
}

private struct AXCellContext {
    let path: AXTablePath
    let rowIndex: Int
    let row: AXUIElement
    let cell: AXUIElement?
    let labels: [Control.Caption]
    let heading: Control.Caption?
    let inferredHeading: Bool

    var output: [String: Any] {
        var result: [String: Any] = [
            "table_index": path.table,
            "row_index": rowIndex,
            "row_text": labels.map { String($0.text.prefix(180)) },
        ]
        if let column = path.column { result["column_index"] = column }
        if let heading {
            result["column"] = String(heading.text.prefix(180))
            if inferredHeading { result["column_inferred"] = true }
        }
        return result
    }
}

private struct AXTableObservation {
    struct Cell {
        let element: AXUIElement
        var labels: [Control.Caption] = []
        let isHeader: Bool
        var editable = false
    }

    struct Row {
        let element: AXUIElement
        var cells: [Int: Cell] = [:]
    }

    var rows: [Row] = []

    func context(at path: AXTablePath) -> AXCellContext? {
        guard let index = path.row else { return nil }
        let row = rows[index]
        let labels = row.cells.keys.sorted().flatMap { column in
            guard let cell = row.cells[column], !cell.editable, column != path.column else { return [Control.Caption]() }
            return cell.labels
        }
        let cell = path.column.flatMap { row.cells[$0] }
        var heading: Control.Caption?
        var inferred = false
        if let column = path.column, let first = rows.first, index > 0,
           let header = first.cells[column], let label = header.labels.first {
            let simpleHeadingRow = row.cells.count >= 2 && first.cells.keys == row.cells.keys
                && first.cells.values.allSatisfy { !$0.editable && !$0.labels.isEmpty }
                && row.cells.values.contains(where: \.editable)
            if header.isHeader || simpleHeadingRow {
                heading = label
                inferred = !header.isHeader
            }
        }
        return AXCellContext(path: path, rowIndex: index, row: row.element, cell: cell?.element,
                             labels: Array(labels.prefix(8)), heading: heading, inferredHeading: inferred)
    }
}

private func columnIndex(_ element: AXUIElement) -> Int? {
    guard let value: CFTypeRef = attribute(element, kAXColumnIndexRangeAttribute),
          CFGetTypeID(value) == AXValueGetTypeID() else { return nil }
    var range = CFRange()
    guard AXValueGetValue(value as! AXValue, .cfRange, &range), range.location >= 0 else { return nil }
    return range.location
}

private func selectedTextRange(_ element: AXUIElement) -> NSRange? {
    guard let value: CFTypeRef = attribute(element, kAXSelectedTextRangeAttribute),
          CFGetTypeID(value) == AXValueGetTypeID() else { return nil }
    var range = CFRange()
    guard AXValueGetValue(value as! AXValue, .cfRange, &range),
          range.location >= 0, range.length >= 0 else { return nil }
    return NSRange(location: range.location, length: range.length)
}

private struct FocusChanged: LocalizedError {
    let before: AXUIElement?
    let after: AXUIElement?

    var errorDescription: String? { "The focused control changed. Use the returned state before continuing." }

    var details: [String: Any] {
        func describe(_ element: AXUIElement?) -> Any {
            guard let element, let role: String = attribute(element, kAXRoleAttribute) else { return NSNull() }
            var result = ["role": role]
            if (attribute(element, kAXSubroleAttribute) as String?) != kAXSecureTextFieldSubrole,
               let title: String = attribute(element, kAXTitleAttribute), !title.isEmpty {
                result["label"] = String(title.prefix(120))
            }
            return result
        }
        return ["reason": "focus_changed", "dispatch_status": "not_dispatched",
                "previous_focus": describe(before), "current_focus": describe(after)]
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

    private typealias GetWindowID = @convention(c) (AXUIElement, UnsafeMutablePointer<CGWindowID>) -> AXError
    private static let getWindowID: GetWindowID? = {
        guard let symbol = dlsym(UnsafeMutableRawPointer(bitPattern: -2), "_AXUIElementGetWindow") else {
            return nil
        }
        return unsafeBitCast(symbol, to: GetWindowID.self)
    }()

    static func id(of element: AXUIElement) -> CGWindowID? {
        var id: CGWindowID = 0
        guard let getWindowID, getWindowID(element, &id) == .success, id != 0 else { return nil }
        return id
    }

    func accessibilityWindow(in application: AXUIElement) throws -> AXUIElement {
        var windows: [AXUIElement] = attribute(application, kAXWindowsAttribute) ?? []
        if let focused = elementAttribute(application, kAXFocusedWindowAttribute) {
            if Self.id(of: focused) == id { return focused }
            if !windows.contains(where: { CFEqual($0, focused) }) { windows.insert(focused, at: 0) }
        }
        var withoutWindowID: [AXUIElement] = []
        for window in windows {
            if let number = Self.id(of: window) {
                if number == id { return window }
            } else {
                withoutWindowID.append(window)
            }
        }
        let candidates = withoutWindowID.filter {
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
    let interactive: Bool

    var editor: Control? {
        guard let focusedControl else { return nil }
        return controls.first { $0.signature.textInput && CFEqual($0.element, focusedControl) }
    }
}

private struct ClickMatch {
    let window: AXUIElement
    let control: AXUIElement?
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

    func close() {
        cursor.hide()
    }

    func handle(_ request: Request) async throws -> [String: Any] {
        guard request.wait_for == nil || ["click", "actions", "replace_text"].contains(request.action) else {
            throw ComputerError("Only click, actions, and replace_text accept wait_for.")
        }
        if request.action != "cursor_end" {
            cursor.bind(run: request.cursor_run)
        }
        switch request.action {
        case "capabilities":
            return ["app_state": true, "cursor_lifecycle": true, "click_wait_for": true, "form_workflow": true]
        case "cursor_end":
            if let run = request.cursor_run { cursor.end(run: run) }
            return [:]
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
        case "get_app_state":
            return try await getAppState(request)
        case "open_app":
            guard let id = request.app_id else { throw ComputerError("Choose an app id from list_apps.") }
            return try await access.open(id)
        case "windows":
            return ["windows": try await windows(appID: request.app_id).map(\.row)]
        case "inspect":
            snapshot = nil
            guard let id = request.window_id,
                  let window = try await windows().first(where: { $0.id == id }) else {
                throw ComputerError("The window is closed or outside the configured apps.")
            }
            return try await inspect(window, query: request.query ?? "", screenshot: request.screenshot ?? true)
        case "actions":
            return try await performSequence(request)
        case "click", "set_text", "replace_text", "press_return", "perform_action", "select_text",
             "click_at", "scroll", "drag", "press_key", "type_text", "paste":
            return try await act(request)
        default:
            throw ComputerError("Unknown computer action.")
        }
    }

    private func getAppState(_ request: Request) async throws -> [String: Any] {
        snapshot = nil
        guard let name = request.app?.trimmingCharacters(in: .whitespacesAndNewlines), !name.isEmpty else {
            throw ComputerError("Provide an application name or bundle id.")
        }
        try DesktopSession.requireActive()
        try access.connection.requireLive()
        let matches = access.resolve(name)
        guard matches.count == 1, let app = matches.first else {
            return ["status": matches.isEmpty ? "app_not_found" : "choose_app",
                    "apps": matches.prefix(20).map { ["app_id": $0.id, "name": $0.name] }]
        }
        var visible = try await windows(appID: app.id)
        if visible.isEmpty, request.open == true {
            let result = try await access.open(app.id)
            let clock = ContinuousClock()
            let deadline = clock.now.advanced(by: .milliseconds(900))
            repeat {
                visible = try await windows(appID: app.id)
                if !visible.isEmpty || result["status"] as? String == "already_running" { break }
                try await Task.sleep(for: .milliseconds(120))
            } while clock.now < deadline
        }
        if visible.isEmpty {
            let approved = access.permits(app)
            let running = NSRunningApplication.runningApplications(withBundleIdentifier: app.id)
                .contains { !$0.isTerminated }
            return ["status": approved ? (running ? "no_window" : "app_not_running") : "app_access_required",
                    "app": app.id, "running": running, "remembered_approvals_available": access.storeAvailable,
                    "controller": access.connection.identity?.name as Any? ?? NSNull()]
        }
        return try await observe(visible, requested: request.window_id, query: request.query ?? "",
                                 screenshot: request.screenshot, table: request.table)
    }

    private func windows(appID: String? = nil, pid: pid_t? = nil) async throws -> [Window] {
        try DesktopSession.requireActive()
        guard CGPreflightScreenCaptureAccess() else {
            throw ComputerError("Grant Screen Recording to this helper and start it again.")
        }
        let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
        try await access.refreshGrants()
        try DesktopSession.requireActive()
        var owners: [pid_t: NSRunningApplication] = [:]
        var rejected: Set<pid_t> = []
        var focusedIDs: [pid_t: CGWindowID] = [:]
        for window in content.windows {
            guard let owner = window.owningApplication, appID == nil || owner.bundleIdentifier == appID,
                  pid == nil || owner.processID == pid, owners[owner.processID] == nil,
                  !rejected.contains(owner.processID) else { continue }
            guard let app = NSRunningApplication(processIdentifier: owner.processID),
                  app.bundleIdentifier == owner.bundleIdentifier, access.permits(app) else {
                rejected.insert(owner.processID)
                continue
            }
            owners[owner.processID] = app
            if AXIsProcessTrusted(), let focused = elementAttribute(
                AXUIElementCreateApplication(owner.processID), kAXFocusedWindowAttribute
            ) {
                focusedIDs[owner.processID] = Window.id(of: focused)
            }
        }
        let visible = content.windows.filter { window in
            guard let owner = window.owningApplication, owners[owner.processID] != nil else { return false }
            return window.frame.width >= 1 && window.frame.height >= 1 &&
                (window.windowLayer == 0 || focusedIDs[owner.processID] == window.windowID)
        }
        return visible.compactMap { window in
            guard let owner = window.owningApplication,
                  let app = owners[owner.processID], app.bundleIdentifier == owner.bundleIdentifier else { return nil }
            let sharesBounds = visible.contains {
                $0.windowID != window.windowID && $0.owningApplication?.processID == owner.processID &&
                    sameBounds($0.frame, window.frame)
            }
            return Window(captured: window, app: app, bundleID: owner.bundleIdentifier,
                          launchedAt: app.launchDate, sharesBounds: sharesBounds)
        }
    }

    private func observe(_ visible: [Window], requested: UInt32? = nil, previous: UInt32? = nil,
                         query: String, screenshot: Bool?, table: TableFilter? = nil,
                         receipt: String? = nil) async throws -> [String: Any] {
        guard !visible.isEmpty else { return ["status": "no_window"] }
        let selected: Window?
        if let requested {
            selected = visible.first { $0.id == requested }
        } else {
            selected = (visible.count == 1 ? visible.first : nil)
                ?? matchingWindow(visible, attribute: kAXFocusedWindowAttribute)
                ?? visible.first { $0.id == previous }
                ?? matchingWindow(visible, attribute: kAXMainWindowAttribute)
        }
        guard let selected else {
            return ["status": requested == nil ? "choose_window" : "window_unavailable",
                    "windows": visible.prefix(40).map(\.row)]
        }
        return try await inspect(selected, query: query, screenshot: screenshot, interactive: true,
                                 table: table, receipt: receipt)
    }

    private func matchingWindow(_ visible: [Window], attribute key: String) -> Window? {
        guard AXIsProcessTrusted() else { return nil }
        let matches = Dictionary(grouping: visible, by: { $0.app.processIdentifier }).flatMap { pid, windows in
            let application = AXUIElementCreateApplication(pid)
            guard let target = elementAttribute(application, key) else { return [Window]() }
            if let id = Window.id(of: target) { return windows.filter { $0.id == id } }
            return windows.filter {
                (try? $0.accessibilityWindow(in: application)).map { CFEqual($0, target) } == true
            }
        }
        return matches.count == 1 ? matches.first : nil
    }

    private func inspect(_ window: Window, query: String, screenshot: Bool?, interactive: Bool = false,
                         table: TableFilter? = nil, receipt: String? = nil) async throws -> [String: Any] {
        cursor.show(in: window.captured.frame, windowID: window.id)
        var result = window.row
        let trusted = AXIsProcessTrusted()
        let application = AXUIElementCreateApplication(window.app.processIdentifier)
        let root = trusted ? try? window.accessibilityWindow(in: application) : nil
        let focusedWindow = trusted ? elementAttribute(application, kAXFocusedWindowAttribute) : nil
        let hasFocus = root.map { window in focusedWindow.map { CFEqual($0, window) } == true } ?? false
        let observedFocus = hasFocus ? elementAttribute(application, kAXFocusedUIElementAttribute) : nil
        let focused = observedFocus.flatMap { element in
            root.map { belongs(element, to: $0) } == true ? element : nil
        }
        let (controls, truncated) = root.map {
            inspectControls($0, query: query, focused: focused, interactive: interactive, table: table, receipt: receipt)
        } ?? ([], false)
        var imageSize: CGSize?
        let usable = controls.contains { ($0.pressable || $0.editable) && (query.isEmpty || $0.matches(query)) }
        if screenshot ?? !usable {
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
            // ScreenCaptureKit yielded to the run loop. Recheck grants before exposing the image.
            try await access.refreshGrants()
        }

        try access.connection.requireLive()
        try DesktopSession.requireActive()
        guard access.permits(window.app) else {
            throw ComputerError("The observed app closed or its access changed during inspection.")
        }
        result["accessibility"] = trusted
        if trusted && root == nil {
            result["accessibility_error"] = "The window could not be uniquely matched to accessibility controls."
        }
        let observed = Snapshot(window: window, accessibilityWindow: root, focusedControl: focused,
                                imageSize: imageSize, controls: controls, interactive: interactive)
        snapshot = observed
        result["snapshot_id"] = observed.id
        result["controls"] = controls.enumerated().map { $0.element.row(id: $0.offset, interactive: interactive) }
        if let focused, let index = controls.firstIndex(where: { CFEqual(focused, $0.element) }) {
            result["focused_control_id"] = index
        }
        result["truncated"] = truncated
        if interactive {
            result["status"] = "ready"
            result["window_focused"] = hasFocus
            if let focusedWindow {
                result["focused_window_id"] = Window.id(of: focusedWindow)
                result["focused_window_title"] = attribute(focusedWindow, kAXTitleAttribute) as String?
            }
        }
        return result
    }

    private func inspectControls(_ root: AXUIElement, query: String, focused: AXUIElement?, interactive: Bool,
                                 table: TableFilter?, receipt: String?) -> ([Control], Bool) {
        let deadline = ProcessInfo.processInfo.systemUptime + 3
        var pending: [(element: AXUIElement, parent: Int?, path: AXTablePath?)] = [(root, nil, nil)]
        var tables: [AXTableObservation] = []
        var visited = Set<AXUIElement>()
        var controls: [Control] = []
        var truncated = false
        let maximum = interactive ? (query.isEmpty && table == nil && receipt == nil ? 240 : 4_000) : 160
        while let (element, parent, parentPath) = pending.popLast() {
            if visited.count >= 4_000 || controls.count >= maximum ||
                ProcessInfo.processInfo.systemUptime >= deadline {
                truncated = true
                break
            }
            guard visited.insert(element).inserted else { continue }
            var pressableParent = parent
            var path = parentPath
            if var control = Control(element) {
                if table != nil {
                    path = observeTable(control, parent: path, tables: &tables)
                    control.tablePath = path
                }
                let relevant = !control.actions.isEmpty || control.editable ||
                    !comparableText(control.value ?? "").isEmpty
                if interactive, control.pressable {
                    pressableParent = controls.count
                    controls.append(control)
                } else {
                    if interactive, let parent, !control.staticText.isEmpty {
                        let existing = controls[parent]
                        let useCaption = query.isEmpty ? existing.label.isEmpty && existing.caption == nil :
                            control.staticText.localizedCaseInsensitiveContains(query) && !existing.matches(query)
                        if useCaption {
                            controls[parent].caption = Control.Caption(element: element, text: control.staticText)
                        }
                    }
                    if query.isEmpty ? relevant : control.matches(query) {
                        controls.append(control)
                    }
                }
            }
            let children: [AXUIElement] = attribute(element, kAXChildrenAttribute) ?? []
            pending.append(contentsOf: children.reversed().map { ($0, pressableParent, path) })
        }
        guard interactive else { return (controls, truncated) }

        if let table {
            controls = controls.compactMap { control in
                guard query.isEmpty || control.matches(query), let path = control.tablePath,
                      let cell = tables[path.table].context(at: path),
                      table.matches(index: path.table, labels: cell.labels.map(\.text), heading: cell.heading?.text)
                else { return nil }
                var scoped = control
                scoped.cellContext = cell
                return scoped
            }
            return (Array(controls.prefix(160)), truncated || controls.count > 160)
        }
        // A large sidebar can fill the result before traversal reaches the editor.
        // Keep the focused control and any matching readback visible regardless of tree order.
        let focusedControl = focused.flatMap { element in
            controls.first(where: { CFEqual($0.element, element) }) ?? Control(element)
        }
        if let focusedControl {
            controls.removeAll { CFEqual($0.element, focusedControl.element) }
        }
        if !query.isEmpty { controls = controls.filter { $0.matches(query) } }
        if let receipt, !receipt.isEmpty {
            controls = controls.filter { displayText($0.staticText) == receipt } +
                controls.filter { displayText($0.staticText) != receipt }
        }
        if let focusedControl { controls.insert(focusedControl, at: 0) }
        return (Array(controls.prefix(160)), truncated || controls.count > 160)
    }

    private func observeTable(_ control: Control, parent: AXTablePath?,
                              tables: inout [AXTableObservation]) -> AXTablePath? {
        let role = control.signature.role
        if role == kAXTableRole {
            let path = AXTablePath(table: tables.count)
            tables.append(AXTableObservation())
            return path
        }
        guard var path = parent else { return nil }
        if role == kAXRowRole, path.row == nil {
            path.row = tables[path.table].rows.count
            tables[path.table].rows.append(AXTableObservation.Row(element: control.element))
        }
        guard let row = path.row else { return path }
        if [kAXCellRole, "AXColumnHeader", "AXRowHeader"].contains(role), path.column == nil {
            let next = (tables[path.table].rows[row].cells.keys.max() ?? -1) + 1
            let column = columnIndex(control.element) ?? next
            path.column = column
            tables[path.table].rows[row].cells[column] = AXTableObservation.Cell(
                element: control.element, isHeader: role == "AXColumnHeader"
            )
        }
        if let column = path.column {
            if control.editable { tables[path.table].rows[row].cells[column]?.editable = true }
            let label = displayText(control.staticText)
            if !label.isEmpty, let cell = tables[path.table].rows[row].cells[column], cell.labels.count < 3 {
                tables[path.table].rows[row].cells[column]?.labels.append(
                    Control.Caption(element: control.element, text: label)
                )
            }
        }
        return path
    }

    private func takeSnapshot(_ id: String?) throws -> Snapshot {
        guard let saved = snapshot, id == saved.id,
              ProcessInfo.processInfo.systemUptime - saved.createdAt < 120 else {
            throw ComputerError("Inspect the target window again before acting.")
        }
        // Consume the observation before dispatch so a retry needs a fresh view of the app.
        snapshot = nil
        return saved
    }

    private func act(_ request: Request) async throws -> [String: Any] {
        if request.action == "click", (request.control_id == nil) == (request.point == nil) {
            throw ComputerError("Provide one control_id or one screenshot point.")
        }
        let saved = try takeSnapshot(request.snapshot_id)
        guard saved.interactive || (request.wait_for == nil && request.action != "replace_text") else {
            throw ComputerError("Waiting or replacing text requires a snapshot from computer_get_app_state.")
        }
        if request.action == "replace_text" { return await replaceText(request, after: saved) }
        var result: [String: Any]
        do {
            result = ["status": try await perform(request, observed: saved)]
        } catch {
            guard saved.interactive else { throw error }
            result = stopped(error)
        }
        let isReturn = request.key.flatMap { try? AppShortcut($0) }?.isReturn == true
        let receivedReturn = (isReturn || request.action == "press_return") &&
            result["status"] as? String == "dispatched"
        let receipt = receivedReturn ? saved.editor?.value.map(displayText) : nil
        let shortReceipt = receipt.flatMap { !$0.isEmpty && $0.utf8.count <= 1_024 ? $0 : nil }
        return await withObservation(result, after: saved, request: request, receipt: shortReceipt)
    }

    private func stopped(_ error: Error) -> [String: Any] {
        var result: [String: Any] = ["status": "stopped", "error": error.localizedDescription]
        if let change = error as? FocusChanged { result["failure"] = change.details }
        return result
    }

    private func withObservation(_ action: [String: Any], after saved: Snapshot, request: Request,
                                 receipt: String? = nil) async -> [String: Any] {
        guard saved.interactive else { return action }
        var result = action
        let expectation = action["status"] as? String == "dispatched" ? request.wait_for : nil
        var match: ClickMatch?
        if request.wait_for != nil {
            result["wait_for"] = ["status": expectation == nil ? "not_started" : "unconfirmed"]
        }
        do {
            if action["status"] as? String == "dispatched" {
                if let expectation {
                    let application = AXUIElementCreateApplication(saved.window.app.processIdentifier)
                    match = try await expectation.wait { deadline in
                        try DesktopSession.requireActive()
                        guard !saved.window.app.isTerminated else {
                            throw ComputerError("The app closed while waiting for the click.")
                        }
                        return self.probeClick(expectation, original: saved, application: application, before: deadline)
                    }
                    if match == nil { result["wait_for"] = ["status": "timed_out"] }
                } else {
                    // Posted events are asynchronous, even when the tool call has already returned.
                    try await Task.sleep(for: .milliseconds(120))
                }
            }
            let original = saved.window
            let visible = try await windows(appID: original.bundleID, pid: original.app.processIdentifier)
                .filter { $0.launchedAt == original.launchedAt }
            var state = try await observe(visible, previous: original.id, query: request.query ?? "",
                                          screenshot: request.screenshot, table: request.table, receipt: receipt)
            if let expectation {
                if let match, let snapshot,
                   clickMatchIsCurrent(match, expectation: expectation, beforeClick: saved, in: snapshot) {
                    result["wait_for"] = ["status": "matched"]
                } else {
                    // A diagnostic readback must not authorize a follow-up edit.
                    snapshot = nil
                    if state.removeValue(forKey: "snapshot_id") != nil { state["status"] = "unconfirmed" }
                }
            }
            result["state"] = state
        } catch {
            if expectation != nil { snapshot = nil }
            result["observation_error"] = error.localizedDescription
        }
        return result
    }

    private func probeClick(_ expectation: ClickExpectation, original: Snapshot, application: AXUIElement,
                            before deadline: ContinuousClock.Instant) -> ClickMatch? {
        let focusedWindow = elementAttribute(application, kAXFocusedWindowAttribute)
        guard let root = focusedWindow ?? original.accessibilityWindow else { return nil }
        switch expectation.condition {
        case .windowChanged:
            guard focusedWindow != nil else { return nil }
            let changed = Window.id(of: root).map { $0 != original.window.id }
                ?? original.accessibilityWindow.map { !CFEqual($0, root) } ?? false
            return changed ? ClickMatch(window: root, control: nil) : nil
        case .control(let expected):
            if expected.scope == .focused {
                guard focusedWindow != nil, ContinuousClock().now < deadline,
                      let focused = elementAttribute(application, kAXFocusedUIElementAttribute),
                      clickControlMatches(focused, expected, before: deadline),
                      belongs(focused, to: root, before: deadline) else {
                    return nil
                }
                return ClickMatch(window: root, control: focused)
            }
            let clock = ContinuousClock()
            var pending = [root]
            var visited = Set<AXUIElement>()
            while clock.now < deadline, visited.count < 4_000, let element = pending.popLast() {
                guard visited.insert(element).inserted else { continue }
                if clickControlMatches(element, expected, before: deadline) {
                    return ClickMatch(window: root, control: element)
                }
                if clock.now < deadline {
                    let children: [AXUIElement] = attribute(element, kAXChildrenAttribute) ?? []
                    pending.append(contentsOf: children.reversed())
                }
            }
            return nil
        }
    }

    private func clickControlMatches(_ element: AXUIElement, _ expected: ClickExpectation.Control,
                                     before deadline: ContinuousClock.Instant) -> Bool {
        let clock = ContinuousClock()
        guard clock.now < deadline else { return false }
        if expected.scope == .selected, (attribute(element, kAXSelectedAttribute) as Bool?) != true { return false }
        guard clock.now < deadline,
              let role: String = attribute(element, kAXRoleAttribute), expected.role == nil || expected.role == role,
              clock.now < deadline,
              (attribute(element, kAXSubroleAttribute) as String?) != kAXSecureTextFieldSubrole else { return false }
        for key in [kAXTitleAttribute, kAXDescriptionAttribute, kAXPlaceholderValueAttribute, kAXValueAttribute] {
            guard clock.now < deadline else { return false }
            if let text: String = attribute(element, key), expected.matches(text: text) { return true }
        }
        return false
    }

    private func clickMatchIsCurrent(_ match: ClickMatch, expectation: ClickExpectation,
                                     beforeClick: Snapshot, in snapshot: Snapshot) -> Bool {
        guard let root = snapshot.accessibilityWindow, CFEqual(root, match.window) else { return false }
        let deadline = ContinuousClock().now.advanced(by: .milliseconds(200))
        let application = AXUIElementCreateApplication(snapshot.window.app.processIdentifier)
        let focusedWindow = elementAttribute(application, kAXFocusedWindowAttribute)
        if let focusedWindow, !CFEqual(root, focusedWindow) { return false }
        switch expectation.condition {
        case .windowChanged:
            return focusedWindow != nil && snapshot.window.id != beforeClick.window.id
        case .control(let expected):
            guard let element = match.control, belongs(element, to: root, before: deadline) else { return false }
            if expected.scope == .focused {
                guard focusedWindow != nil, ContinuousClock().now < deadline, let observed = snapshot.focusedControl,
                      let current = elementAttribute(application, kAXFocusedUIElementAttribute),
                      CFEqual(observed, element), CFEqual(current, element) else { return false }
            }
            return clickControlMatches(element, expected, before: deadline)
        }
    }

    private func performSequence(_ request: Request) async throws -> [String: Any] {
        guard let actions = request.actions, (1...6).contains(actions.count),
              actions.allSatisfy({ ["press_key", "type_text", "paste"].contains($0.action) && $0.control_id == nil }) else {
            throw ComputerError("Supply one to six keyboard or paste actions for the observed window.")
        }
        let saved = try takeSnapshot(request.snapshot_id)
        guard request.wait_for == nil || saved.interactive else {
            throw ComputerError("Waiting requires a snapshot from computer_get_app_state.")
        }
        var results: [String] = []
        for action in actions {
            do {
                results.append(try await perform(action, observed: saved))
            } catch {
                var failure = stopped(error)
                failure["actions"] = results
                failure["failed_action_index"] = results.count
                return await withObservation(failure, after: saved, request: request)
            }
        }
        return await withObservation(["status": "dispatched", "actions": results], after: saved, request: request)
    }

    private func currentWindow(_ saved: Snapshot) async throws -> Window {
        try DesktopSession.requireActive()
        guard AXIsProcessTrusted() else {
            throw ComputerError("Grant Accessibility to this helper and start it again.")
        }
        let original = saved.window
        guard let launchedAt = original.launchedAt,
              let current = try await windows(appID: original.bundleID, pid: original.app.processIdentifier).first(where: {
            $0.id == original.id && $0.app.processIdentifier == original.app.processIdentifier &&
                $0.launchedAt == launchedAt && $0.bundleID == original.bundleID
        }) else { throw ComputerError("The observed window is no longer available.") }
        try DesktopSession.requireActive()
        try access.connection.requireLive()
        cursor.show(in: current.captured.frame, windowID: current.id)
        return current
    }

    private func perform(_ request: Request, observed saved: Snapshot) async throws -> String {
        let current = try await currentWindow(saved)
        let application = AXUIElementCreateApplication(current.app.processIdentifier)
        switch request.action {
        case "click" where request.point != nil:
            try await actOnPoint(request, saved: saved, current: current)
            return "dispatched"
        case "click_at", "scroll", "drag":
            try await actOnPoint(request, saved: saved, current: current)
            return "dispatched"
        case "press_key", "type_text", "paste":
            return try await actOnFocus(request, saved: saved, current: current, application: application)
        default:
            return try actOnControl(request, saved: saved, current: current, application: application)
        }
    }

    private func replaceText(_ request: Request, after saved: Snapshot) async -> [String: Any] {
        var steps: [String] = []
        var verified = false
        var result: [String: Any]
        do {
            try await replaceText(request, in: saved, steps: &steps, verified: &verified)
            result = ["status": "dispatched"]
        } catch {
            result = stopped(error)
        }
        result["steps"] = steps
        result["value_observed"] = verified
        return await withObservation(result, after: saved, request: request)
    }

    private func replaceText(_ request: Request, in saved: Snapshot,
                             steps: inout [String], verified: inout Bool) async throws {
        guard let text = request.text, text.utf8.count <= 4_096,
              let id = request.control_id, let expected = request.expected_text else {
            throw ComputerError("Choose an editable control, its previous value, and up to 4096 bytes of text.")
        }
        let current = try await currentWindow(saved)
        let application = AXUIElementCreateApplication(current.app.processIdentifier)
        let root = try requireWindow(saved, current: current, application: application)
        let (observed, live) = try requireControl(id, in: saved, window: root)
        guard live.editable, let original = live.value else { throw ComputerError("The control is no longer editable.") }
        try checkText(observed, expected: expected)
        try checkText(live, expected: expected)
        let initialFocus = try checkFocus(saved.focusedControl, in: application, window: root)
        let target = live.element
        _ = try await focusForPaste(id, in: saved, current: initialFocus, application: application, window: root)
        let input = try DesktopInput(pid: current.app.processIdentifier, windowID: current.id,
                                     frame: current.captured.frame)
        cursor.show(at: cursorPosition(near: target, in: current), in: current.captured.frame, windowID: current.id)

        func currentValue() throws -> String? {
            try DesktopSession.requireActive()
            try access.connection.requireLive()
            _ = try checkFocus(target, in: application, window: root)
            return attribute(target, kAXValueAttribute)
        }
        func checkOriginal() throws {
            guard try currentValue() == original else {
                throw ComputerError("The field changed before replacing its text.")
            }
        }
        func isSelected() -> Bool {
            if original.isEmpty { return true }
            if (attribute(target, kAXSelectedTextAttribute) as String?) == original { return true }
            return selectedTextRange(target) == NSRange(location: 0, length: original.utf16.count)
        }
        func checkSelection() throws {
            _ = try requireControl(id, in: saved, window: root)
            try checkOriginal()
            guard isSelected() else { throw ComputerError("The selection changed before replacing text.") }
        }
        func replacementObserved() throws -> Bool {
            guard let value = try currentValue() else { return false }
            return text.isEmpty ? comparableText(value).isEmpty : value == text
        }

        try checkOriginal()
        if original != text {
            if !original.isEmpty {
                try input.press(AppShortcut("Command+a"))
                steps.append("select_all")
                try await awaitEditorChange("Could not confirm that the full value was selected.") {
                    try checkOriginal()
                    return isSelected()
                }
            }
            if text.isEmpty {
                try checkSelection()
                try input.press(AppShortcut("Backspace"))
                steps.append("clear")
                try await awaitEditorChange("The clear was dispatched but the field value is unconfirmed.",
                                            ready: replacementObserved)
            } else {
                let paste = try AppShortcut("Command+v")
                try await ClipboardPaste.send(text, on: .general, verifyTarget: checkSelection, pressPaste: {
                    try input.press(paste)
                    steps.append("paste")
                }, confirmPaste: replacementObserved)
            }
        }
        verified = true
        if request.blur == true {
            guard try replacementObserved() else {
                throw ComputerError("The field changed before moving focus to the next control.")
            }
            try input.press(AppShortcut("Tab"))
            steps.append("tab")
        }
    }

    private func awaitEditorChange(_ message: String, ready: () throws -> Bool) async throws {
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: .milliseconds(650))
        while try !ready() {
            guard clock.now < deadline else { throw ComputerError(message) }
            try await Task.sleep(for: .milliseconds(20))
        }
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

    private func requireControl(_ id: Int?, in saved: Snapshot, window: AXUIElement) throws -> (observed: Control, live: Control) {
        guard let id, saved.controls.indices.contains(id) else {
            throw ComputerError("Choose a control from the latest inspection.")
        }
        let observed = saved.controls[id]
        let target = observed.element
        guard belongs(target, to: window),
              let live = Control(target), live.signature == observed.signature,
              (attribute(target, kAXEnabledAttribute) as Bool?) != false else {
            throw ComputerError("The control changed or is no longer available. Inspect it again.")
        }
        if let caption = observed.caption {
            guard belongs(caption.element, to: target), Control(caption.element)?.staticText == caption.text else {
                throw ComputerError("The text identifying this clickable control changed. Choose it from the new state.")
            }
        }
        if let context = observed.cellContext {
            guard belongs(target, to: context.row), context.labels.allSatisfy({ label in
                matchesCaption(label, in: context.row)
            }) else {
                throw ComputerError("The table row changed. Choose the control from the new state.")
            }
            if let cell = context.cell {
                guard belongs(target, to: cell), columnIndex(cell).map({ $0 == context.path.column }) ?? true,
                      context.heading.map({ matchesCaption($0, in: window) }) ?? true else {
                    throw ComputerError("The table column changed. Choose the control from the new state.")
                }
            }
        }
        return (observed, live)
    }

    private func matchesCaption(_ caption: Control.Caption, in ancestor: AXUIElement) -> Bool {
        guard belongs(caption.element, to: ancestor) else { return false }
        let text: String? = attribute(caption.element, kAXValueAttribute) ?? Control(caption.element)?.staticText
        return text.map(displayText) == caption.text
    }

    private func actOnControl(_ request: Request, saved: Snapshot, current: Window,
                              application: AXUIElement) throws -> String {
        let root = try requireWindow(saved, current: current, application: application)
        let (observed, live) = try requireControl(request.control_id, in: saved, window: root)
        let target = live.element
        let location = cursorPosition(near: target, in: current)
        cursor.show(at: location, in: current.captured.frame, windowID: current.id)
        var status = "dispatched"
        switch request.action {
        case "click":
            guard live.pressable else { throw ComputerError("This control does not offer an Accessibility press action.") }
            try checkMutation(AXUIElementPerformAction(target, kAXPressAction as CFString))
        case "set_text":
            try checkText(live, expected: request.expected_text)
            guard live.editable, let text = request.text, text.utf8.count <= 4_096 else {
                throw ComputerError("The control must expose a writable text value and input is limited to 4096 bytes.")
            }
            try checkMutation(AXUIElementSetAttributeValue(target, kAXValueAttribute as CFString, text as CFString))
            if let value: String = attribute(target, kAXValueAttribute),
               comparableText(value) == comparableText(text) {
                status = "value_observed"
            }
        case "press_return":
            guard live.signature.textInput, DesktopInput.matchesSubmissionText(
                observed: observed.value, current: live.value, expected: request.expected_text
            ) else {
                throw ComputerError("Return requires an unchanged, explicitly verified nonempty field. Inspect before submitting.")
            }
            let focused = try requireFocus(application, window: root)
            guard let focused, CFEqual(focused, target) else {
                throw ComputerError("The observed text field must have focus in the target window.")
            }
            let input = try DesktopInput(pid: current.app.processIdentifier, windowID: current.id,
                                         frame: current.captured.frame)
            try input.press(AppShortcut("Return"))
        case "perform_action":
            guard let name = request.ax_action, observed.actions.contains(name), live.actions.contains(name) else {
                throw ComputerError("Choose an Accessibility action listed for this control.")
            }
            try checkMutation(AXUIElementPerformAction(target, name as CFString))
        case "select_text":
            try selectText(request, in: live)
        default:
            throw ComputerError("Unknown computer action.")
        }
        return status
    }

    private func cursorPosition(near target: AXUIElement?, in window: Window) -> CGPoint? {
        guard let target, let visible = bounds(target)?.intersection(window.captured.frame),
              !visible.isEmpty else { return nil }
        return CGPoint(x: visible.midX, y: visible.midY)
    }

    private func actOnPoint(_ request: Request, saved: Snapshot, current: Window) async throws {
        guard let size = saved.imageSize, let requestedPoint = request.point else {
            throw ComputerError("Inspect the window with a screenshot before sending a pointer event.")
        }
        guard current.captured.frame == saved.window.captured.frame else {
            throw ComputerError("The window moved or resized. Inspect it again before clicking.")
        }
        // DesktopInput encodes the captured window ID in the event. Window
        // bounds alone cannot distinguish overlapping windows in the same app.
        let windowSize = current.captured.frame.size
        let space = request.action == "click" ? .normalized : request.coordinate_space ?? .screenshot
        let point = try requestedPoint.local(in: windowSize, imageSize: size, space: space)
        let input = try DesktopInput(pid: current.app.processIdentifier, windowID: current.id,
                                     frame: current.captured.frame)
        switch request.action {
        case "click", "click_at":
            cursor.show(at: input.screenPoint(for: point), in: input.frame, windowID: current.id)
            try input.click(at: point, button: request.button ?? .left, count: request.click_count ?? 1)
        case "scroll":
            guard let direction = request.direction else { throw ComputerError("Choose a scroll direction.") }
            cursor.show(at: input.screenPoint(for: point), in: input.frame, windowID: current.id)
            try input.scroll(at: point, direction: direction, pixels: request.pixels ?? 300)
        case "drag":
            guard let to = request.to else { throw ComputerError("Choose an end point for the drag.") }
            try await input.drag(from: point, to: to.local(in: windowSize, imageSize: size, space: space),
                                 beforeEvent: access.connection.requireLive) { point in
                cursor.show(at: point, in: input.frame, windowID: current.id)
            }
        default:
            throw ComputerError("Unknown pointer action.")
        }
    }

    private func actOnFocus(_ request: Request, saved: Snapshot, current: Window,
                            application: AXUIElement) async throws -> String {
        let root = try requireWindow(saved, current: current, application: application)
        let focused = try checkFocus(saved.focusedControl, in: application, window: root)
        let input = try DesktopInput(pid: current.app.processIdentifier, windowID: current.id,
                                     frame: current.captured.frame)
        var cursorControl = focused
        var status = "dispatched"
        if request.action == "press_key", let key = request.key {
            let shortcut = try AppShortcut(key)
            if saved.interactive, shortcut.isReturn, let focused, let control = Control(focused),
               control.signature.textInput {
                guard let editor = saved.editor, editor.signature == control.signature,
                      DesktopInput.unchangedEditorText(observed: editor.value, current: control.value) else {
                    throw ComputerError("The focused editor changed. Verify the text in the new state before submitting.")
                }
            }
            try input.press(shortcut)
        } else if request.action == "type_text", request.control_id == nil, let text = request.text {
            try input.type(text)
        } else if let text = request.text, request.action == "paste" || request.action == "type_text" {
            try ClipboardPaste.validateText(text)
            guard let target = try await focusForPaste(request.control_id, in: saved, current: focused,
                                                        application: application, window: root),
                  let control = Control(target), control.signature.textInput, let value = control.value else {
                throw ComputerError("Paste needs a focused text field with a readable value. Inspect the window first.")
            }
            func selection() -> NSRange? {
                selectedTextRange(target) ?? (value.isEmpty ? NSRange(location: 0, length: 0) : nil)
            }
            guard let range = selection(), let edit = ClipboardPaste.TextInsertion(text: text, value: value,
                                                                                   selection: range) else {
                throw ComputerError("Could not verify the editor selection. Paste was not sent.")
            }
            func currentValue() throws -> String? {
                try DesktopSession.requireActive()
                try access.connection.requireLive()
                _ = try checkFocus(target, in: application, window: root)
                return attribute(target, kAXValueAttribute)
            }
            let shortcut = try AppShortcut("Command+v")
            func verifyTarget() throws {
                if let id = request.control_id {
                    let (observed, live) = try requireControl(id, in: saved, window: root)
                    guard live.value == observed.value else {
                        throw ComputerError("The text field changed before pasting. Check the new state.")
                    }
                }
                guard try currentValue() == edit.value, selection() == edit.selection else {
                    throw ComputerError("The editor value or selection changed. Paste was not sent.")
                }
            }
            if edit.changesValue {
                try await ClipboardPaste.send(text, on: .general, verifyTarget: verifyTarget, pressPaste: {
                    try input.press(shortcut)
                }, confirmPaste: {
                    edit.confirmed(value: try currentValue())
                })
            } else {
                try verifyTarget()
                status = "value_observed"
            }
            cursorControl = target
        } else {
            throw ComputerError("Choose a key or focus a text field in the target window first.")
        }
        cursor.show(at: cursorPosition(near: cursorControl, in: current),
                    in: current.captured.frame, windowID: current.id)
        return status
    }

    private func focusForPaste(_ id: Int?, in saved: Snapshot, current: AXUIElement?,
                               application: AXUIElement, window: AXUIElement) async throws -> AXUIElement? {
        guard let id else {
            if current == nil, saved.controls.contains(where: \.editable) {
                throw ComputerError("Paste needs a focused control. Inspect the window and choose an editable control_id.")
            }
            return current
        }
        let (observed, live) = try requireControl(id, in: saved, window: window)
        guard live.editable, live.value == observed.value else {
            throw ComputerError("Choose an unchanged editable text control from the latest inspection.")
        }
        let target = live.element
        if let focused = try checkFocus(current, in: application, window: window),
           CFEqual(focused, target) { return target }

        try checkMutation(AXUIElementSetAttributeValue(target, kAXFocusedAttribute as CFString, kCFBooleanTrue))
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: .milliseconds(750))
        repeat {
            if let focused = try requireFocus(application, window: window) {
                if CFEqual(focused, target) { return target }
                guard let current, CFEqual(current, focused) else {
                    throw FocusChanged(before: current, after: focused)
                }
            }
            try await Task.sleep(for: .milliseconds(25))
            try DesktopSession.requireActive()
            try access.connection.requireLive()
        } while clock.now < deadline
        throw ComputerError("The chosen text control did not take focus. Inspect the window before pasting.")
    }

    private func checkFocus(_ observed: AXUIElement?, in application: AXUIElement,
                            window: AXUIElement) throws -> AXUIElement? {
        let focused = try requireFocus(application, window: window)
        switch (observed, focused) {
        case (nil, nil): break
        case let (previous?, live?) where CFEqual(previous, live): break
        default: throw FocusChanged(before: observed, after: focused)
        }
        return focused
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

    private func belongs(_ target: AXUIElement, to root: AXUIElement,
                         before deadline: ContinuousClock.Instant? = nil) -> Bool {
        var element: AXUIElement? = target
        for _ in 0..<80 {
            guard let current = element else { return false }
            if CFEqual(current, root) { return true }
            if let deadline, ContinuousClock().now >= deadline { return false }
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
        defer { computer.close() }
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
