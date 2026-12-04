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
        try await ClipboardPaste.send(text, on: board) {
            precondition(view.readSelection(from: board, type: .string))
        }
        precondition(view.string == text)
        let restored = board.pasteboardItems ?? []
        precondition(restored.count == 2)
        precondition(restored[0].string(forType: .string) == "First item")
        precondition(restored[0].data(forType: binaryType) == binary)
        precondition(restored[1].string(forType: .string) == "Second item")

        let reader = Process()
        let output = Pipe()
        reader.executableURL = URL(fileURLWithPath: arguments[0])
        reader.arguments = ["--read", board.name.rawValue]
        reader.standardOutput = output
        defer { if reader.isRunning { reader.terminate() } }
        _ = board.clearContents()
        try await ClipboardPaste.send(text, on: board) { try reader.run() }
        let received = output.fileHandleForReading.readDataToEndOfFile()
        reader.waitUntilExit()
        precondition(reader.terminationStatus == 0 && String(data: received, encoding: .utf8) == text)
        precondition(board.pasteboardItems?.isEmpty == true)

        try await ClipboardPaste.send("Agent text", on: board) {
            precondition(board.string(forType: .string) == "Agent text")
            _ = board.clearContents()
            precondition(board.setString("New user copy", forType: .string))
        }
        precondition(board.string(forType: .string) == "New user copy")

        do {
            try await ClipboardPaste.send("Do not send", on: board) {
                throw ComputerError("The target lost focus.")
            }
            preconditionFailure("A focus error must propagate.")
        } catch {
            precondition(error.localizedDescription == "The target lost focus.")
        }
        precondition(board.string(forType: .string) == "New user copy")

        do {
            try await ClipboardPaste.send("Unconfirmed", on: board) {}
            preconditionFailure("An unread clipboard must not be reported as consumed.")
        } catch {
            precondition(error.localizedDescription.contains("consumption is unconfirmed"))
        }
        precondition(board.string(forType: .string) == "New user copy")
        print("PASS native editor paste across processes, clipboard restore, external copy, focus error and missing receipt")
    }
}
