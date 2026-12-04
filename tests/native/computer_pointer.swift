import AppKit

private struct Targets: Codable {
    let pid: pid_t
    let first: CGWindowID
    let second: CGWindowID
    let frame: CGRect
    let foreground: pid_t?
}

private struct Click: Codable {
    let windowID: CGWindowID
    let location: CGPoint
}

private final class Receiver: NSView {
    let receipt: URL

    init(receipt: URL) {
        self.receipt = receipt
        super.init(frame: .zero)
    }

    required init?(coder: NSCoder) { fatalError("The fixture is created programmatically.") }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    override func mouseDown(with event: NSEvent) {
        guard let window else { return }
        let point = convert(event.locationInWindow, from: nil)
        let click = Click(windowID: CGWindowID(window.windowNumber),
                          location: CGPoint(x: point.x, y: bounds.height - point.y))
        do {
            try JSONEncoder().encode(click).write(to: receipt, options: .atomic)
        } catch {
            FileHandle.standardError.write(Data((error.localizedDescription + "\n").utf8))
        }
    }
}

@main
struct PointerTests {
    @MainActor
    static func main() throws {
        let arguments = CommandLine.arguments
        if arguments.count == 1 {
            try checkCoordinates()
            checkSubmissionText()
            return
        }
        precondition(arguments.count == 3)
        let root = URL(fileURLWithPath: arguments[2], isDirectory: true)
        let targetsFile = root.appendingPathComponent("windows.json")
        let receipt = root.appendingPathComponent("click.json")
        try DesktopSession.requireActive()
        if arguments[1] == "receiver" {
            let foreground = NSWorkspace.shared.frontmostApplication?.processIdentifier
            let app = NSApplication.shared
            app.setActivationPolicy(.accessory)
            app.finishLaunching()
            let rect = NSRect(x: 160, y: 120, width: 256, height: 160)
            let windows = (0..<2).map { _ in
                let window = NSWindow(contentRect: rect, styleMask: .borderless, backing: .buffered, defer: false)
                window.contentView = Receiver(receipt: receipt)
                window.orderBack(nil)
                return window
            }
            // WindowServer registers ordered windows when AppKit runs its event loop.
            RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.2))
            let first = CGWindowID(windows[0].windowNumber)
            let second = CGWindowID(windows[1].windowNumber)
            let frame = try frameOf(first)
            let secondFrame = try frameOf(second)
            precondition(first != second && frame == secondFrame)
            try JSONEncoder().encode(Targets(pid: getpid(), first: first, second: second,
                                             frame: frame, foreground: foreground)).write(to: targetsFile, options: .atomic)
            withExtendedLifetime(windows) { app.run() }
            return
        }

        let targets = try JSONDecoder().decode(Targets.self, from: Data(contentsOf: targetsFile))
        precondition(DesktopInput.supportsPointerEvents)
        for id in [targets.first, targets.second] {
            try? FileManager.default.removeItem(at: receipt)
            let input = try DesktopInput(pid: targets.pid, windowID: id, frame: targets.frame)
            let image = CGSize(width: targets.frame.width * 2, height: targets.frame.height * 2)
            let point = try WindowPoint(x: 120, y: 72).local(in: targets.frame.size, imageSize: image)
            try input.click(at: point, button: .left, count: 1)
            let clock = ContinuousClock()
            let deadline = clock.now.advanced(by: .seconds(2))
            while !FileManager.default.fileExists(atPath: receipt.path), clock.now < deadline {
                Thread.sleep(forTimeInterval: 0.03)
            }
            let click = try JSONDecoder().decode(Click.self, from: Data(contentsOf: receipt))
            guard click.windowID == id, abs(click.location.x - point.x) <= 2, abs(click.location.y - point.y) <= 2 else {
                throw ComputerError("Expected window \(id) at \(point), received \(click.windowID) at \(click.location).")
            }
        }
        precondition(NSWorkspace.shared.frontmostApplication?.processIdentifier == targets.foreground)
        print("PASS native pointer routing to two overlapping windows, screenshot scaling and foreground retention")
    }

    private static func checkCoordinates() throws {
        let windowSize = CGSize(width: 1_600, height: 900)
        for scale in [0.5, 1.0, 1.5, 2.0] {
            let image = CGSize(width: windowSize.width * scale, height: windowSize.height * scale)
            let point = try WindowPoint(x: 400 * scale, y: 300 * scale).local(in: windowSize, imageSize: image)
            precondition(point == CGPoint(x: 400, y: 300))
            let outside = try? WindowPoint(x: image.width, y: 0).local(in: windowSize, imageSize: image)
            precondition(outside == nil)
            let relative = try WindowPoint(x: 0.25, y: 0.5).local(in: windowSize, imageSize: image, space: .normalized)
            precondition(relative == CGPoint(x: 400, y: 450))
        }
        let outside = try? WindowPoint(x: 1, y: 0).local(in: windowSize, imageSize: windowSize, space: .normalized)
        precondition(outside == nil)
        print("PASS pixel and normalized screenshot coordinates at four scales and out-of-bounds rejection")
    }

    @MainActor
    private static func checkSubmissionText() {
        let draft = "测试 👩‍💻\u{200B}\n\u{200B}\n\u{200B}"
        let expected = "测试 👩‍💻\n\n"
        precondition(DesktopInput.unchangedEditorText(observed: draft, current: draft))
        precondition(!DesktopInput.unchangedEditorText(observed: draft, current: expected))
        precondition(!DesktopInput.unchangedEditorText(observed: nil, current: ""))
        precondition(DesktopInput.matchesSubmissionText(observed: draft, current: draft, expected: draft))
        precondition(DesktopInput.matchesSubmissionText(observed: draft, current: draft, expected: expected))
        precondition(!DesktopInput.matchesSubmissionText(observed: draft, current: expected, expected: expected))
        precondition(!DesktopInput.matchesSubmissionText(observed: draft, current: draft, expected: "测试 👩💻\n\n"))
        precondition(!DesktopInput.matchesSubmissionText(observed: "\u{200B}\n", current: "\u{200B}\n", expected: "\n"))
        print("PASS submission text with editor placeholders, unchanged-field gating and nonempty checks")
    }

    private static func frameOf(_ id: CGWindowID) throws -> CGRect {
        guard let rows = CGWindowListCopyWindowInfo(.optionIncludingWindow, id) as? [[String: Any]],
              let bounds = rows.first?[kCGWindowBounds as String] as? NSDictionary,
              let frame = CGRect(dictionaryRepresentation: bounds as CFDictionary) else {
            throw ComputerError("The fixture window is unavailable.")
        }
        return frame
    }
}
