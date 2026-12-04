import AppKit

@main
struct CursorTests {
    @MainActor
    static func main() async throws {
        try DesktopSession.requireActive()
        guard let screen = NSScreen.screens.first else { throw ComputerError("No test display.") }
        let foreground = NSWorkspace.shared.frontmostApplication?.processIdentifier
        _ = NSApplication.shared.setActivationPolicy(.accessory)
        let frame = CGRect(x: screen.visibleFrame.minX + 48, y: screen.visibleFrame.minY + 48,
                           width: 180, height: 88)
        let window = NSPanel(contentRect: frame, styleMask: [.borderless, .nonactivatingPanel],
                             backing: .buffered, defer: false)
        window.ignoresMouseEvents = true
        window.orderFrontRegardless()
        let cursor = CursorOverlay(idleTimeout: .seconds(2))
        defer {
            cursor.hide()
            window.orderOut(nil)
        }
        let target = CGWindowID(window.windowNumber)
        try await waitUntil("Target appeared on screen") {
            onScreenFrame(target) != nil
        }
        guard let windowFrame = onScreenFrame(target) else { throw ComputerError("No target frame.") }

        cursor.show(in: windowFrame, windowID: target)
        try await waitUntil("An observation without control coordinates shows a cursor") {
            overlayFrame(excluding: target) != nil
        }
        try await Task.sleep(for: .milliseconds(900))
        guard let initial = overlayFrame(excluding: target) else {
            throw ComputerError("The cursor disappeared during a pause between calls.")
        }

        cursor.show(at: CGPoint(x: windowFrame.midX, y: windowFrame.midY), in: windowFrame, windowID: target)
        try await waitUntil("The cursor moved to the last action") {
            overlayFrame(excluding: target).map { $0 != initial } == true
        }
        let actionFrame = overlayFrame(excluding: target)
        cursor.show(in: windowFrame, windowID: target)
        try await Task.sleep(for: .milliseconds(1_250))
        guard overlayFrame(excluding: target) == actionFrame, actionFrame != nil else {
            throw ComputerError("An observation lost the action position or failed to extend visibility.")
        }
        try await waitUntil("The cursor cleared after inactivity") {
            overlayFrame(excluding: target) == nil
        }

        cursor.bind(run: "turn-a")
        cursor.show(in: windowFrame, windowID: target)
        try await waitUntil("The managed cursor appeared on the target") {
            overlayFrame(excluding: target) != nil
        }
        try await Task.sleep(for: .milliseconds(2_300))
        cursor.bind(run: "turn-a")
        guard overlayFrame(excluding: target) != nil else {
            throw ComputerError("A managed cursor expired between calls in the same turn.")
        }
        cursor.end(run: "turn-a")
        try await waitUntil("Turn end cleared the cursor without another tool call") {
            overlayFrame(excluding: target) == nil
        }
        cursor.show(in: windowFrame, windowID: target)
        guard overlayFrame(excluding: target) == nil else {
            throw ComputerError("A window update showed the cursor after the turn ended.")
        }

        cursor.bind(run: "turn-b")
        cursor.show(in: windowFrame, windowID: target)
        cursor.end(run: "turn-a")
        try await waitUntil("The cursor reappeared before moving the target") {
            overlayFrame(excluding: target) != nil
        }
        window.setFrameOrigin(CGPoint(x: frame.minX + 20, y: frame.minY))
        try await waitUntil("The cursor cleared after the target moved") {
            overlayFrame(excluding: target) == nil
        }
        guard let movedFrame = onScreenFrame(target) else { throw ComputerError("No moved target frame.") }
        cursor.show(in: movedFrame, windowID: target)
        try await waitUntil("The cursor reappeared on the moved target") {
            overlayFrame(excluding: target) != nil
        }
        window.orderOut(nil)
        try await waitUntil("The cursor cleared after the target disappeared") {
            overlayFrame(excluding: target) == nil
        }
        guard NSWorkspace.shared.frontmostApplication?.processIdentifier == foreground else {
            throw ComputerError("The overlay or fixture changed the foreground application.")
        }
        print("PASS native cursor placement, standalone timeout, turn lifecycle, movement, close and foreground retention")
    }

    private static func frame(_ row: [String: Any]) -> CGRect? {
        guard let bounds = row[kCGWindowBounds as String] as? NSDictionary else { return nil }
        return CGRect(dictionaryRepresentation: bounds as CFDictionary)
    }

    private static func onScreenFrame(_ id: CGWindowID) -> CGRect? {
        guard let windows = CGWindowListCopyWindowInfo(.optionIncludingWindow, id) as? [[String: Any]],
              let row = windows.first, row[kCGWindowIsOnscreen as String] as? Bool == true else { return nil }
        return frame(row)
    }

    private static func overlayFrame(excluding target: CGWindowID) -> CGRect? {
        let windows = CGWindowListCopyWindowInfo(.optionOnScreenOnly, kCGNullWindowID) as? [[String: Any]] ?? []
        return windows.lazy.filter {
            ($0[kCGWindowOwnerPID as String] as? pid_t) == getpid()
                && ($0[kCGWindowNumber as String] as? CGWindowID) != target
        }.compactMap(frame).first(where: { $0.width <= 36 && $0.height <= 36 })
    }

    @MainActor
    private static func waitUntil(_ description: String, _ ready: () -> Bool) async throws {
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: .milliseconds(1_500))
        while !ready() {
            guard clock.now < deadline else { throw ComputerError(description) }
            try await Task.sleep(for: .milliseconds(25))
        }
    }
}
