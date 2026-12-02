import AppKit

@MainActor
final class CursorOverlay {
    private var panel: CursorPanel?
    private var hideTask: Task<Void, Never>?

    func show(at location: CGPoint, in frame: CGRect, windowID: CGWindowID) {
        hideTask?.cancel()
        let canvas = CGRect(x: location.x - 9, y: location.y - 9, width: 36, height: 36)
        let clipped = canvas.intersection(frame)
        let displayTop = CGDisplayBounds(CGMainDisplayID()).maxY
        let displayPoint = CGPoint(x: location.x, y: displayTop - location.y)
        guard !clipped.isEmpty, DesktopSession.current == .active,
              NSScreen.screens.contains(where: { $0.frame.contains(displayPoint) }),
              let windows = CGWindowListCopyWindowInfo(.optionIncludingWindow, windowID) as? [[String: Any]],
              windows.first?[kCGWindowIsOnscreen as String] as? Bool == true else {
            panel?.orderOut(nil)
            return
        }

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

        hideTask = Task { [weak panel] in
            do { try await Task.sleep(for: .milliseconds(650)) }
            catch { return }
            panel?.orderOut(nil)
        }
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
