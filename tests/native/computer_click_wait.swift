import AppKit

private enum TestFailure: Error {
    case delayedUpdate, immediateMatch, timeout, validation
}

@MainActor
private final class ClickTarget: NSObject {
    let editor: NSTextField
    private(set) var clicks = 0

    init(editor: NSTextField) {
        self.editor = editor
    }

    @objc func updateEditor() {
        clicks += 1
        Task { @MainActor in
            try await Task.sleep(for: .milliseconds(350))
            editor.stringValue = "Active item: Review"
        }
    }
}

@main
struct ClickWaitTests {
    @MainActor
    static func main() async throws {
        NSApplication.shared.setActivationPolicy(.accessory)
        let editor = NSTextField(string: "Active item: Draft")
        editor.frame = CGRect(x: 16, y: 12, width: 210, height: 25)
        let target = ClickTarget(editor: editor)
        let window = NSPanel(contentRect: CGRect(x: 80, y: 80, width: 244, height: 62),
                             styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        window.contentView?.addSubview(editor)
        window.ignoresMouseEvents = true
        window.orderFrontRegardless()
        defer { window.orderOut(nil) }

        let expectation = try decode("""
            {"control":{"text":"Active item: Review","role":"AXTextField","scope":"focused"}}
            """)
        guard case .control(let expected) = expectation.condition else { throw TestFailure.validation }

        NSApp.sendAction(#selector(ClickTarget.updateEditor), to: target, from: editor)
        let oldReadback = Task { @MainActor in
            try await Task.sleep(for: .milliseconds(120))
            return editor.stringValue
        }
        let delayed = try await expectation.wait { _ in
            expected.matches(text: editor.stringValue) ? editor.stringValue : nil
        }
        guard try await oldReadback.value == "Active item: Draft", delayed == "Active item: Review",
              target.clicks == 1 else { throw TestFailure.delayedUpdate }

        var probes = 0
        let immediate = try await expectation.wait { _ in
            probes += 1
            return expected.matches(text: editor.stringValue) ? editor.stringValue : nil
        }
        guard immediate == delayed, probes == 1 else { throw TestFailure.immediateMatch }

        let missing = try decode("""
            {"control":{"text":"Missing item","scope":"window"},"timeout_ms":150}
            """)
        let timeout: String? = try await missing.wait { _ in nil }
        guard timeout == nil, target.clicks == 1 else { throw TestFailure.timeout }

        let changedWindow = try decode(#"{"window_changed":true,"timeout_ms":100}"#)
        guard case .windowChanged = changedWindow.condition else { throw TestFailure.validation }
        for malformed in [#"{"window_changed":false}"#, #"{"window_changed":true,"timeout_ms":2001}"#,
                          #"{"control":{"text":" ","scope":"selected"}}"#] {
            do {
                _ = try decode(malformed)
                throw TestFailure.validation
            } catch is DecodingError { }
        }
        print("PASS delayed window state, immediate match, timeout and one click")
    }

    private static func decode(_ json: String) throws -> ClickExpectation {
        try JSONDecoder().decode(ClickExpectation.self, from: Data(json.utf8))
    }
}
