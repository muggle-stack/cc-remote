import AppKit
import Darwin

@MainActor
enum ClipboardPaste {
    struct TextInsertion {
        let value: String
        let selection: NSRange
        private let expectedValue: String

        init?(text: String, value: String, selection: NSRange) {
            let content = value as NSString
            guard selection.location >= 0, selection.length >= 0, selection.location <= content.length,
                  selection.length <= content.length - selection.location else { return nil }
            self.value = value
            self.selection = selection
            expectedValue = content.replacingCharacters(in: selection, with: text)
        }

        var changesValue: Bool { expectedValue != value }

        func confirmed(value: String?) -> Bool {
            changesValue && value == expectedValue
        }
    }

    static func validateText(_ text: String) throws {
        guard !text.isEmpty, text.utf8.count <= 64 * 1024 else {
            throw ComputerError("Paste between 1 and 65536 bytes of text.")
        }
    }

    static func send(_ text: String, on board: NSPasteboard, verifyTarget: () throws -> Void = {},
                     pressPaste: () throws -> Void, confirmPaste: () throws -> Bool) async throws {
        try validateText(text)
        // Every MCP connection launches a separate helper. Serialize access to the shared board.
        let path = FileManager.default.temporaryDirectory.appendingPathComponent("cc-remote-computer-paste.lock")
        let fd = open(path.path, O_CREAT | O_RDWR | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else { throw ComputerError("Could not lock the clipboard for pasting.") }
        defer { close(fd) }
        guard flock(fd, LOCK_EX | LOCK_NB) == 0 else {
            throw ComputerError("Another Computer Use paste is in progress.")
        }

        if #available(macOS 15.4, *), board.accessBehavior == .alwaysDeny {
            throw ComputerError("macOS denied clipboard access. Allow it to preserve your clipboard while pasting.")
        }
        let original = board.changeCount
        let previous = try copyItems(on: board)
        let item = NSPasteboardItem()
        guard item.setString(text, forType: .string) else {
            throw ComputerError("Could not prepare the text to paste.")
        }
        guard board.changeCount == original else {
            throw ComputerError("The clipboard changed before pasting. Inspect the window before retrying.")
        }
        let staged = board.prepareForNewContents(with: [.currentHostOnly])
        let failure: Error?
        do {
            guard board.writeObjects([item]), board.changeCount == staged else {
                throw ComputerError("Could not stage text on the clipboard.")
            }
            try verifyTarget()
            guard board.changeCount == staged else {
                throw ComputerError("The clipboard changed before pasting. Paste was not sent.")
            }
            try pressPaste()
            let clock = ContinuousClock()
            let deadline = clock.now.advanced(by: .seconds(2))
            do {
                // The pasteboard cannot identify its readers. Only the target editor can confirm the edit.
                while try !confirmPaste() {
                    guard board.changeCount == staged else { throw ComputerError("The clipboard changed.") }
                    guard clock.now < deadline else { throw ComputerError("The editor did not confirm the text in time.") }
                    try await Task.sleep(for: .milliseconds(20))
                }
            } catch {
                throw ComputerError("Paste was dispatched, but target consumption is unconfirmed. "
                                    + "\(error.localizedDescription) Inspect before retrying.")
            }
            failure = nil
        } catch {
            failure = error
        }
        if board.changeCount == staged {
            let restoring = board.prepareForNewContents(with: [.currentHostOnly])
            if !previous.isEmpty, board.changeCount == restoring, !board.writeObjects(previous) {
                let prefix = failure.map { "\($0.localizedDescription) " } ?? ""
                throw ComputerError(prefix + "Could not restore the previous clipboard. Inspect before retrying.")
            }
        }
        if let failure { throw failure }
    }

    private static func copyItems(on board: NSPasteboard) throws -> [NSPasteboardItem] {
        guard let items = board.pasteboardItems else {
            throw ComputerError("Could not read and preserve the existing clipboard.")
        }
        return try items.map { source in
            let copy = NSPasteboardItem()
            for type in source.types {
                guard let data = source.data(forType: type), copy.setData(data, forType: type) else {
                    throw ComputerError("Could not preserve the existing clipboard. Paste was not sent.")
                }
            }
            return copy
        }
    }
}
