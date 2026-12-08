import Foundation

private enum ApprovalRequest: Codable {
    case list(ControllerIdentity)
    case authorize(ControllerIdentity, appID: String, bookmark: Data)
    case revoke(String)
}

@objc private protocol ApprovalService {
    func perform(_ payload: Data, reply: @escaping (Data?, String?) -> Void)
}

#if APPROVAL_SERVICE
import CryptoKit

private final class ApprovalStore: NSObject, NSXPCListenerDelegate, ApprovalService {
    private struct Record: Codable {
        let appID: String
        let grant: AppGrant
    }

    func listener(_ listener: NSXPCListener, shouldAcceptNewConnection connection: NSXPCConnection) -> Bool {
        guard connection.effectiveUserIdentifier == geteuid() else { return false }
        connection.exportedInterface = NSXPCInterface(with: ApprovalService.self)
        connection.exportedObject = self
        connection.resume()
        return true
    }

    func perform(_ payload: Data, reply: @escaping (Data?, String?) -> Void) {
        Task { @MainActor in
            do {
                let request = try JSONDecoder().decode(ApprovalRequest.self, from: payload)
                reply(try await perform(request), nil)
            } catch {
                reply(nil, error.localizedDescription)
            }
        }
    }

    @MainActor
    private func perform(_ request: ApprovalRequest) async throws -> Data {
        let files = FileManager.default
        let root = try storeDirectory()
        let encoder = JSONEncoder()
        switch request {
        case .list(let controller):
            let directory = root.appendingPathComponent(controller.rawValue, isDirectory: true)
            try files.createDirectory(at: directory, withIntermediateDirectories: true)
            let records = try files.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil)
            var grants: [String: AppGrant] = [:]
            for url in records where url.pathExtension == "json" {
                guard let data = try? Data(contentsOf: url),
                      let record = try? JSONDecoder().decode(Record.self, from: data),
                      recordURL(record.appID, in: directory) == url else { continue }
                grants[record.appID] = record.grant
            }
            return try encoder.encode(grants)
        case .authorize(let controller, let appID, let bookmark):
            var stale = false
            let url = try URL(resolvingBookmarkData: bookmark, options: [.withoutUI, .withoutMounting],
                              relativeTo: nil, bookmarkDataIsStale: &stale)
            defer { url.stopAccessingSecurityScopedResource() }
            guard !stale, url.isFileURL, let app = DesktopApp(url), app.id == appID else {
                throw ComputerError("The approval service cannot verify this application.")
            }
            // This is the only path that writes a grant. The protected process
            // obtains the user's decision itself, even if an IPC caller is compromised.
            let decision = try await AppApproval.request(app, controller: controller, remember: true)
            if case .always(let grant) = decision {
                let directory = root.appendingPathComponent(controller.rawValue, isDirectory: true)
                try files.createDirectory(at: directory, withIntermediateDirectories: true)
                let record = Record(appID: app.id, grant: grant)
                try encoder.encode(record).write(to: recordURL(app.id, in: directory), options: .atomic)
            }
            return try encoder.encode(decision)
        case .revoke(let id):
            guard validAppID(id) else { throw ComputerError("Provide a valid app bundle identifier.") }
            for controller in ControllerIdentity.allCases {
                let directory = root.appendingPathComponent(controller.rawValue, isDirectory: true)
                do {
                    try files.removeItem(at: recordURL(id, in: directory))
                } catch let error as CocoaError where error.code == .fileNoSuchFile {
                    continue
                }
            }
            return try encoder.encode(true)
        }
    }

    private func storeDirectory() throws -> URL {
        guard let id = Bundle.main.bundleIdentifier,
              ProcessInfo.processInfo.environment["APP_SANDBOX_CONTAINER_ID"] == id else {
            throw ComputerError("The Computer Use approval service is outside its macOS App Sandbox.")
        }
        let support = try FileManager.default.url(for: .applicationSupportDirectory, in: .userDomainMask,
                                                 appropriateFor: nil, create: true)
        guard support.path.contains("/Library/Containers/\(id)/Data/") else {
            throw ComputerError("macOS did not provide a protected directory for Computer Use approvals.")
        }
        return support.appendingPathComponent("ComputerApprovals", isDirectory: true)
    }

    private func recordURL(_ id: String, in directory: URL) -> URL {
        let digest = SHA256.hash(data: Data(id.utf8)).map { String(format: "%02x", $0) }.joined()
        return directory.appendingPathComponent(digest + ".json", isDirectory: false)
    }
}

@main
private struct ApprovalServiceMain {
    static func main() {
        let listener = NSXPCListener.service()
        let store = ApprovalStore()
        listener.delegate = store
        withExtendedLifetime(store) {
            listener.resume()
        }
    }
}
#else
@MainActor
enum ApprovalStoreClient {
    static func list(_ controller: ControllerIdentity) async throws -> [String: AppGrant] {
        try await call(.list(controller))
    }

    static func authorize(_ controller: ControllerIdentity, app: DesktopApp) async throws -> AppApproval {
        // The implicit bookmark lets the sandbox inspect just this app for the
        // duration of the request, including apps outside standard install directories.
        let bookmark = try app.url.bookmarkData(options: [.minimalBookmark], includingResourceValuesForKeys: nil,
                                                relativeTo: nil)
        return try await call(.authorize(controller, appID: app.id, bookmark: bookmark))
    }

    static func revoke(_ id: String) async throws {
        let _: Bool = try await call(.revoke(id))
    }

    private static func call<T: Decodable>(_ request: ApprovalRequest) async throws -> T {
        let payload = try JSONEncoder().encode(request)
        let connection = NSXPCConnection(serviceName: "io.cc-remote.computer.approvals")
        connection.setCodeSigningRequirement("cdhash H\"\(approvalServiceHash)\"")
        connection.remoteObjectInterface = NSXPCInterface(with: ApprovalService.self)
        connection.resume()
        defer { connection.invalidate() }
        let result: Data = try await withCheckedThrowingContinuation { continuation in
            let remote = connection.remoteObjectProxyWithErrorHandler { error in
                continuation.resume(throwing: error)
            } as! ApprovalService
            remote.perform(payload) { data, error in
                if let data {
                    continuation.resume(returning: data)
                } else {
                    continuation.resume(throwing: ComputerError(error ?? "The approval service did not respond."))
                }
            }
        }
        return try JSONDecoder().decode(T.self, from: result)
    }
}
#endif
