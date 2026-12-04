import AppKit

struct ComputerError: LocalizedError {
    let errorDescription: String?

    init(_ message: String) {
        errorDescription = message
    }
}

@main
struct ClipboardTests {
    @MainActor
    static func main() async throws {
        // Only a private board and an offscreen editor participate in this test.
        NSApplication.shared.setActivationPolicy(.prohibited)
        let arguments = CommandLine.arguments
        if arguments.count == 3, arguments[1] == "--read" {
            let board = NSPasteboard(name: NSPasteboard.Name(arguments[2]))
            let view = NSTextView()
            precondition(view.readSelection(from: board, type: .string))
            try FileHandle.standardOutput.write(contentsOf: Data(view.string.utf8))
            return
        }
        let board = NSPasteboard.withUniqueName()
        defer { board.releaseGlobally() }
        let binaryType = NSPasteboard.PasteboardType("io.cc-remote.test-data")
        let binary = Data([0, 17, 255])
        let first = NSPasteboardItem()
        let second = NSPasteboardItem()
        precondition(first.setString("First item", forType: .string))
        precondition(first.setData(binary, forType: binaryType))
        precondition(second.setString("Second item", forType: .string))
        precondition(board.writeObjects([first, second]))

        let text = "你好 🙂\n第二行\n" + String(repeating: "abcdefghijklmnopqrstuvwxyz", count: 160)
        let view = NSTextView(frame: NSRect(x: 0, y: 0, width: 240, height: 120))
        try await ClipboardPaste.send(text, on: board, pressPaste: {
            precondition(view.readSelection(from: board, type: .string))
        }, confirmPaste: { view.string == text })
        precondition(view.string == text)
        let restored = board.pasteboardItems ?? []
        precondition(restored.count == 2)
        precondition(restored[0].string(forType: .string) == "First item")
        precondition(restored[0].data(forType: binaryType) == binary)
        precondition(restored[1].string(forType: .string) == "Second item")

        let (reader, output) = makeReader(for: board)
        defer { if reader.isRunning { reader.terminate() } }
        _ = board.clearContents()
        try await ClipboardPaste.send(text, on: board, pressPaste: { try reader.run() }, confirmPaste: {
            guard !reader.isRunning else { return false }
            let received = output.fileHandleForReading.readDataToEndOfFile()
            precondition(reader.terminationStatus == 0 && String(data: received, encoding: .utf8) == text)
            return true
        })
        precondition(board.pasteboardItems?.isEmpty == true)

        try await checkUnrelatedReader(on: board)
        checkInsertionReceipt()

        let copiedInto = NSTextView()
        try await ClipboardPaste.send("Agent text", on: board, pressPaste: {
            precondition(copiedInto.readSelection(from: board, type: .string))
            _ = board.clearContents()
            precondition(board.setString("New user copy", forType: .string))
        }, confirmPaste: { copiedInto.string == "Agent text" })
        precondition(board.string(forType: .string) == "New user copy")

        do {
            try await ClipboardPaste.send("Do not send", on: board, verifyTarget: {
                _ = board.clearContents()
                precondition(board.setString("Copy during validation", forType: .string))
            }, pressPaste: { preconditionFailure("Paste was sent with a newer clipboard.") },
                confirmPaste: { false })
            preconditionFailure("A new copy during validation must stop the paste.")
        } catch {
            precondition(error.localizedDescription.contains("Paste was not sent"))
        }
        precondition(board.string(forType: .string) == "Copy during validation")

        do {
            try await ClipboardPaste.send("Do not send", on: board, verifyTarget: {
                throw ComputerError("The target lost focus.")
            }, pressPaste: { preconditionFailure("Paste was dispatched after a focus error.") },
                confirmPaste: { false })
            preconditionFailure("A focus error must propagate.")
        } catch {
            precondition(error.localizedDescription == "The target lost focus.")
        }
        precondition(board.string(forType: .string) == "Copy during validation")

        do {
            try await ClipboardPaste.send("Unconfirmed", on: board, pressPaste: {
                precondition(board.string(forType: .string) == "Unconfirmed")
            }, confirmPaste: { false })
            preconditionFailure("Reading the pasteboard must not confirm the edit.")
        } catch {
            precondition(error.localizedDescription.contains("consumption is unconfirmed"))
        }
        precondition(board.string(forType: .string) == "Copy during validation")
        print("PASS editor-confirmed paste, unrelated reader, UTF-16 selection, clipboard restoration and timeout")
    }

    private static func makeReader(for board: NSPasteboard) -> (Process, Pipe) {
        let reader = Process()
        let output = Pipe()
        reader.executableURL = URL(fileURLWithPath: CommandLine.arguments[0])
        reader.arguments = ["--read", board.name.rawValue]
        reader.standardOutput = output
        return (reader, output)
    }

    @MainActor
    private static func checkUnrelatedReader(on board: NSPasteboard) async throws {
        let old = "Previous clipboard"
        let text = "Delayed target text"
        precondition(board.setString(old, forType: .string))
        let (observer, output) = makeReader(for: board)
        let editor = NSTextView()
        var target: Task<Void, Error>?
        defer {
            target?.cancel()
            if observer.isRunning { observer.terminate() }
        }
        try await ClipboardPaste.send(text, on: board, pressPaste: {
            try observer.run()
            target = Task { @MainActor in
                while observer.isRunning { try await Task.sleep(for: .milliseconds(10)) }
                try await Task.sleep(for: .milliseconds(150))
                precondition(editor.readSelection(from: board, type: .string))
            }
        }, confirmPaste: { editor.string == text })
        try await target?.value
        let readByObserver = output.fileHandleForReading.readDataToEndOfFile()
        precondition(observer.terminationStatus == 0 && String(data: readByObserver, encoding: .utf8) == text)
        precondition(editor.string == text)
        precondition(board.string(forType: .string) == old)
    }

    @MainActor
    private static func checkInsertionReceipt() {
        let selection = NSRange(location: 1, length: 2)
        let unchanged = ClipboardPaste.TextInsertion(text: "🌿", value: "A🌿B", selection: selection)!
        precondition(!unchanged.changesValue && !unchanged.confirmed(value: "A🌿B"))
        let replaced = ClipboardPaste.TextInsertion(text: "中文", value: "A🌿B", selection: selection)!
        precondition(replaced.changesValue && !replaced.confirmed(value: "A🌿B"))
        precondition(replaced.confirmed(value: "A中文B"))
        precondition(ClipboardPaste.TextInsertion(text: "X", value: "A", selection: selection) == nil)
    }
}
