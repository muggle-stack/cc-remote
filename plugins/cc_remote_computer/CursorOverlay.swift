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

        func isSameWindow(as other: TargetWindow) -> Bool {
            id == other.id && owner == other.owner
        }
    }

    private struct Placement {
        var window: TargetWindow?
        var point: CGPoint
        let deadline: ContinuousClock.Instant?
    }

    private let clock = ContinuousClock()
    private let idleTimeout: Duration
    private var panel: CursorPanel?
    private var placement: Placement?
    private var visibilityTask: Task<Void, Never>?
    // nil is standalone MCP. An empty string means there is no active Wrapper turn.
    private var run: String?

    init(idleTimeout: Duration = .seconds(60)) {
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
        guard run != "", DesktopSession.current == .active else {
            hide()
            return
        }
        let screens = displayFrames()
        guard let window = TargetWindow(windowID),
              let visible = screens.lazy.map({ $0.intersection(frame) }).first(where: { !$0.isEmpty }) else {
            return
        }

        let previousPoint = placement.flatMap { prior -> CGPoint? in
            guard let previous = prior.window, previous.isSameWindow(as: window) else { return nil }
            return shifted(prior.point, from: previous.frame, to: window.frame)
        }
        let location = [point, previousPoint].compactMap { $0 }.first { candidate in
            frame.contains(candidate) && screens.contains(where: { $0.contains(candidate) })
        } ?? fallback(in: visible)
        guard let display = screens.first(where: { $0.contains(location) }) else { return }
        render(at: location, on: display)

        placement = Placement(window: window, point: location,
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
        guard var placement, placement.deadline.map({ clock.now < $0 }) ?? true,
              DesktopSession.current == .active else {
            hide()
            return false
        }
        var location = placement.point
        let screens = displayFrames()
        if let previous = placement.window, let window = TargetWindow(previous.id),
           previous.isSameWindow(as: window) {
            if !sameBounds(previous.frame, window.frame),
               let visible = screens.lazy.map({ $0.intersection(window.frame) }).first(where: { !$0.isEmpty }) {
                let moved = shifted(location, from: previous.frame, to: window.frame)
                let onScreen = window.frame.contains(moved) && screens.contains { $0.contains(moved) }
                location = onScreen ? moved : fallback(in: visible)
            }
            placement.window = window
        } else {
            placement.window = nil
        }
        if !screens.contains(where: { $0.contains(location) }), let screen = screens.first {
            location = fallback(in: screen)
        }
        if location != placement.point, let display = screens.first(where: { $0.contains(location) }) {
            render(at: location, on: display)
        }
        placement.point = location
        self.placement = placement
        return true
    }

    private func displayFrames() -> [CGRect] {
        let displayTop = CGDisplayBounds(CGMainDisplayID()).maxY
        return NSScreen.screens.map {
            CGRect(x: $0.frame.minX, y: displayTop - $0.frame.maxY,
                   width: $0.frame.width, height: $0.frame.height)
        }
    }

    private func fallback(in frame: CGRect) -> CGPoint {
        CGPoint(x: frame.minX + min(24, frame.width / 2), y: frame.minY + min(24, frame.height / 2))
    }

    private func shifted(_ point: CGPoint, from original: CGRect, to next: CGRect) -> CGPoint {
        CGPoint(x: point.x + next.minX - original.minX, y: point.y + next.minY - original.minY)
    }

    private func render(at location: CGPoint, on display: CGRect) {
        let canvas = CGRect(x: location.x - 9, y: location.y - 9, width: 36, height: 36)
        let clipped = canvas.intersection(display)
        let panel = self.panel ?? CursorPanel()
        self.panel = panel
        let displayTop = CGDisplayBounds(CGMainDisplayID()).maxY
        panel.setFrame(CGRect(x: clipped.minX, y: displayTop - clipped.maxY,
                             width: clipped.width, height: clipped.height), display: false)
        panel.cursor.tip = CGPoint(x: location.x - clipped.minX, y: location.y - clipped.minY)
        panel.cursor.needsDisplay = true
        panel.orderFrontRegardless()
        panel.displayIfNeeded()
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
        level = .statusBar
        animationBehavior = .none
        ignoresMouseEvents = true
        hidesOnDeactivate = false
        isExcludedFromWindowsMenu = true
        collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle, .fullScreenAuxiliary]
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
