import AppKit
import Darwin

private final class PasteText: NSObject, NSPasteboardItemDataProvider {
    let text: String
    private let lock = NSLock()
    private var delivered = false

    var supplied: Bool { lock.withLock { delivered } }

    init(_ text: String) {
        self.text = text
    }

    func pasteboard(_ pasteboard: NSPasteboard?, item: NSPasteboardItem,
                    provideDataForType type: NSPasteboard.PasteboardType) {
        if item.setString(text, forType: type) {
            lock.withLock { delivered = true }
        }
    }
}

@MainActor
enum ClipboardPaste {
    static func validateText(_ text: String) throws {
        guard !text.isEmpty, text.utf8.count <= 64 * 1024 else {
            throw ComputerError("Paste between 1 and 65536 bytes of text.")
        }
    }

    static func send(_ text: String, on board: NSPasteboard, pressPaste: () throws -> Void) async throws {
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
        let provider = PasteText(text)
        let item = NSPasteboardItem()
        guard item.setDataProvider(provider, forTypes: [.string]) else {
            throw ComputerError("Could not prepare the text to paste.")
        }
        guard board.changeCount == original else {
            throw ComputerError("The clipboard changed before pasting. Inspect the window before retrying.")
        }
        let staged = board.prepareForNewContents(with: [.currentHostOnly])
        // Keep the provider alive until the pasteboard item is retired.
        defer { withExtendedLifetime(provider) {} }
        let failure: Error?
        do {
            guard board.writeObjects([item]), board.changeCount == staged else {
                throw ComputerError("Could not stage text on the clipboard.")
            }
            try pressPaste()
            let clock = ContinuousClock()
            let deadline = clock.now.advanced(by: .seconds(2))
            while !provider.supplied, board.changeCount == staged, clock.now < deadline {
                try await Task.sleep(for: .milliseconds(20))
            }
            guard provider.supplied else {
                throw ComputerError("Paste was dispatched, but clipboard consumption is unconfirmed. Inspect before retrying.")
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
