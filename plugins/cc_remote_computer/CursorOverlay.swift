import AppKit

@MainActor
final class CursorOverlay {
    private struct TargetWindow {
        let id: CGWindowID
        let owner: pid_t
        let frame: CGRect

        init?(_ id: CGWindowID) {
            guard let windows = CGWindowListCopyWindowInfo(.optionIncludingWindow, id) as? [[String: Any]],
                  let window = windows.first,
                  (window[kCGWindowNumber as String] as? CGWindowID) == id,
                  window[kCGWindowIsOnscreen as String] as? Bool == true,
                  let owner = window[kCGWindowOwnerPID as String] as? pid_t,
                  let bounds = window[kCGWindowBounds as String] as? NSDictionary,
                  let frame = CGRect(dictionaryRepresentation: bounds as CFDictionary) else { return nil }
            self.id = id
            self.owner = owner
            self.frame = frame
        }

        func matches(_ other: TargetWindow) -> Bool {
            id == other.id && owner == other.owner && sameBounds(frame, other.frame)
        }
    }

    private struct Placement {
        let window: TargetWindow
        let offset: CGPoint
        let deadline: ContinuousClock.Instant?
    }

    private let clock = ContinuousClock()
    private let idleTimeout: Duration
    private var panel: CursorPanel?
    private var placement: Placement?
    private var visibilityTask: Task<Void, Never>?
    // nil is standalone MCP. An empty string means there is no active Wrapper turn.
    private var run: String?

    init(idleTimeout: Duration = .seconds(20)) {
        self.idleTimeout = idleTimeout
    }

    func bind(run: String?) {
        guard self.run != run else { return }
        hide()
        self.run = run
    }

    func end(run: String) {
        if self.run == run { bind(run: "") }
    }

    func show(at point: CGPoint? = nil, in frame: CGRect, windowID: CGWindowID) {
        let displayTop = CGDisplayBounds(CGMainDisplayID()).maxY
        let screens = NSScreen.screens.map { screen in
            CGRect(x: screen.frame.minX, y: displayTop - screen.frame.maxY,
                   width: screen.frame.width, height: screen.frame.height)
        }
        guard run != "", DesktopSession.current == .active, let window = TargetWindow(windowID),
              let visible = screens.lazy.map({ $0.intersection(frame) }).first(where: { !$0.isEmpty }) else {
            hide()
            return
        }

        let offset = placement.flatMap { $0.window.matches(window) ? $0.offset : nil }
        let previousPoint = offset.map { CGPoint(x: frame.minX + $0.x, y: frame.minY + $0.y) }
        let fallback = CGPoint(x: visible.minX + min(24, visible.width / 2),
                               y: visible.minY + min(24, visible.height / 2))
        let location = [point, previousPoint].compactMap { $0 }.first { candidate in
            frame.contains(candidate) && screens.contains(where: { $0.contains(candidate) })
        } ?? fallback
        let canvas = CGRect(x: location.x - 9, y: location.y - 9, width: 36, height: 36)
        let clipped = canvas.intersection(frame)
        let panel = self.panel ?? CursorPanel()
        self.panel = panel
        let cocoaFrame = CGRect(x: clipped.minX, y: displayTop - clipped.maxY,
                                width: clipped.width, height: clipped.height)
        panel.setFrame(cocoaFrame, display: false)
        panel.cursor.tip = CGPoint(x: location.x - clipped.minX, y: location.y - clipped.minY)
        panel.cursor.needsDisplay = true
        // Keep the cursor between the target and any windows covering it.
        panel.order(.above, relativeTo: Int(windowID))
        panel.displayIfNeeded()

        placement = Placement(window: window, offset: CGPoint(x: location.x - frame.minX,
                                                                y: location.y - frame.minY),
                              deadline: run == nil ? clock.now.advanced(by: idleTimeout) : nil)
        guard visibilityTask == nil else { return }
        visibilityTask = Task { [weak self] in
            while !Task.isCancelled {
                do { try await Task.sleep(for: .milliseconds(250)) }
                catch { return }
                guard self?.checkVisibility() == true else { return }
            }
        }
    }

    private func checkVisibility() -> Bool {
        // Once the target moves or goes away, the old position is no longer valid.
        guard let placement, placement.deadline.map({ clock.now < $0 }) ?? true,
              DesktopSession.current == .active,
              let window = TargetWindow(placement.window.id), placement.window.matches(window) else {
            hide()
            return false
        }
        return true
    }

    func hide() {
        visibilityTask?.cancel()
        visibilityTask = nil
        placement = nil
        panel?.orderOut(nil)
    }
}

private final class CursorPanel: NSPanel {
    let cursor = CursorView()
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }

    init() {
        super.init(contentRect: .zero, styleMask: [.borderless, .nonactivatingPanel],
                   backing: .buffered, defer: false)
        backgroundColor = .clear
        isOpaque = false
        hasShadow = false
        level = .normal
        animationBehavior = .none
        ignoresMouseEvents = true
        hidesOnDeactivate = false
        isExcludedFromWindowsMenu = true
        collectionBehavior = [.transient, .ignoresCycle, .fullScreenAuxiliary]
        cursor.autoresizingMask = [.width, .height]
        contentView = cursor
    }
}

private final class CursorView: NSView {
    var tip = CGPoint.zero
    override var isFlipped: Bool { true }

    override func draw(_ dirtyRect: NSRect) {
        let path = NSBezierPath()
        path.move(to: tip)
        path.line(to: CGPoint(x: tip.x + 4, y: tip.y + 17))
        path.line(to: CGPoint(x: tip.x + 9, y: tip.y + 11.5))
        path.line(to: CGPoint(x: tip.x + 16, y: tip.y + 10))
        path.close()
        path.lineJoinStyle = .round
        path.lineWidth = 1.6

        NSGraphicsContext.saveGraphicsState()
        let glow = NSShadow()
        glow.shadowColor = NSColor(srgbRed: 0.59, green: 0.50, blue: 1, alpha: 0.87)
        glow.shadowBlurRadius = 6
        glow.set()
        NSColor(srgbRed: 0.20, green: 0.16, blue: 0.34, alpha: 0.83).setFill()
        path.fill()
        NSColor(srgbRed: 0.95, green: 0.93, blue: 1, alpha: 1).setStroke()
        path.stroke()
        NSGraphicsContext.restoreGraphicsState()
    }
}
