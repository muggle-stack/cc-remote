import AppKit
import ApplicationServices
import Security

struct ComputerError: LocalizedError {
    let errorDescription: String?

    init(_ message: String) {
        errorDescription = message
    }
}

enum DesktopSession: String {
    case active, locked, unavailable

    static var current: Self {
        guard let session = CGSessionCopyCurrentDictionary() as? [String: Any],
              session[kCGSessionOnConsoleKey as String] as? Bool == true else {
            return .unavailable
        }
        // The lock flag is an additional check. Every operation still has to
        // resolve a current window in the console session.
        return (session["CGSSessionScreenIsLocked"] as? Bool == true) ? .locked : .active
    }

    static func requireActive() throws {
        switch current {
        case .active: return
        case .locked:
            throw ComputerError("The Mac is locked. Unlock it and inspect the window again.")
        case .unavailable:
            throw ComputerError("The helper cannot reach the active macOS desktop.")
        }
    }
}

func validAppID(_ id: String) -> Bool {
    !id.isEmpty && id.utf8.count <= 255 && id != "." && id != ".." &&
        id.range(of: #"\A[A-Za-z0-9._-]+\z"#, options: .regularExpression) != nil
}

struct DesktopApp {
    let id: String
    let name: String
    let url: URL

    init?(_ url: URL) {
        let resolved = url.resolvingSymlinksInPath().standardizedFileURL
        guard resolved.pathExtension.lowercased() == "app",
              let bundle = Bundle(url: resolved), let id = bundle.bundleIdentifier, validAppID(id),
              bundle.executableURL != nil, bundle.object(forInfoDictionaryKey: "CFBundlePackageType") as? String == "APPL"
        else { return nil }
        self.id = id
        self.url = resolved
        name = (bundle.object(forInfoDictionaryKey: "CFBundleDisplayName") as? String)
            ?? (bundle.object(forInfoDictionaryKey: "CFBundleName") as? String)
            ?? resolved.deletingPathExtension().lastPathComponent
    }
}

struct AppGrant: Codable, Equatable {
    let path: String
    let requirement: Data

    init?(for app: DesktopApp) {
        var code: SecStaticCode?
        var requirement: SecRequirement?
        var data: CFData?
        guard SecStaticCodeCreateWithPath(app.url as CFURL, [], &code) == errSecSuccess,
              let code, SecStaticCodeCheckValidity(code, [], nil) == errSecSuccess,
              SecCodeCopyDesignatedRequirement(code, [], &requirement) == errSecSuccess,
              let requirement, SecRequirementCopyData(requirement, [], &data) == errSecSuccess,
              let data else { return nil }
        path = app.url.path
        self.requirement = data as Data
    }

    func permits(_ app: NSRunningApplication) -> Bool {
        guard !app.isTerminated,
              app.bundleURL?.resolvingSymlinksInPath().standardizedFileURL.path == path else { return false }
        var code: SecCode?
        var requirement: SecRequirement?
        let attributes = [kSecGuestAttributePid as String: app.processIdentifier] as CFDictionary
        guard SecCodeCopyGuestWithAttributes(nil, attributes, [], &code) == errSecSuccess,
              SecRequirementCreateWithData(self.requirement as CFData, [], &requirement) == errSecSuccess,
              let code, let requirement else { return false }
        return SecCodeCheckValidity(code, [], requirement) == errSecSuccess
    }

    func permits(_ app: DesktopApp) -> Bool {
        guard app.url.path == path else { return false }
        var code: SecStaticCode?
        var requirement: SecRequirement?
        guard SecStaticCodeCreateWithPath(app.url as CFURL, [], &code) == errSecSuccess,
              SecRequirementCreateWithData(self.requirement as CFData, [], &requirement) == errSecSuccess,
              let code, let requirement else { return false }
        return SecStaticCodeCheckValidity(code, [], requirement) == errSecSuccess
    }
}

enum AppApproval: Codable {
    case once(AppGrant)
    case always(AppGrant)
    case denied
    case unavailable

    static func request(_ app: DesktopApp, controller: ControllerIdentity?, remember: Bool) async throws -> Self {
        guard let grant = AppGrant(for: app) else {
            throw ComputerError("macOS could not verify this application’s code signature.")
        }
        let title = "Allow Computer Use in \(app.name)?"
        let caller = controller?.name ?? "An unverified local MCP client"
        let message = "\(caller) requested access to this app on your Mac.\n\(app.id)\n\(app.url.path)"
        // Leave the main run loop available while the user responds to the system alert.
        let selected: Self = await Task.detached {
            var response: CFOptionFlags = 0
            let error = CFUserNotificationDisplayAlert(30, kCFUserNotificationNoteAlertLevel,
                nil, nil, nil, title as CFString, message as CFString,
                "Deny" as CFString, "Allow Once" as CFString,
                remember ? "Always Allow" as CFString : nil, &response)
            guard error == 0 else { return .unavailable }
            switch response {
            case kCFUserNotificationAlternateResponse: return .once(grant)
            case kCFUserNotificationOtherResponse where remember: return .always(grant)
            case kCFUserNotificationDefaultResponse: return .denied
            default: return .unavailable
            }
        }.value
        guard grant.permits(app) else {
            throw ComputerError("The application changed while waiting for approval.")
        }
        return selected
    }
}

#if !APPROVAL_SERVICE
@MainActor
final class AppAccess {
    let restrictedApps: Set<String>
    let connection: ControllerConnection
    private var rememberedGrants: [String: AppGrant] = [:]
    private(set) var storeAvailable = false
    private var sessionGrants: [String: AppGrant] = [:]
    private var declined: Set<String> = []
    private let workspace = NSWorkspace.shared
    private let systemApps: Set<String> = [
        "com.apple.loginwindow", "com.apple.SecurityAgent", "com.apple.CoreServicesUIAgent",
        "com.apple.Terminal", "com.googlecode.iterm2", "com.openai.chat",
    ]

    init(restrictedApps: Set<String>, connection: ControllerConnection) {
        self.restrictedApps = restrictedApps
        self.connection = connection
    }

    func refreshGrants() async throws {
        try connection.requireLive()
        let grants: [String: AppGrant]?
        if let controller = connection.identity {
            grants = try? await ApprovalStoreClient.list(controller)
        } else {
            grants = nil
        }
        try connection.requireLive()
        storeAvailable = grants != nil
        rememberedGrants = grants ?? [:]
    }

    private func eligible(_ id: String) -> Bool {
        id != Bundle.main.bundleIdentifier && !systemApps.contains(id) &&
            (restrictedApps.isEmpty || restrictedApps.contains(id))
    }

    private func grant(for id: String) -> AppGrant? {
        sessionGrants[id] ?? rememberedGrants[id]
    }

    func permits(_ app: NSRunningApplication) -> Bool {
        guard let id = app.bundleIdentifier, eligible(id) else { return false }
        return grant(for: id)?.permits(app) == true
    }

    func permits(_ app: DesktopApp) -> Bool {
        eligible(app.id) && grant(for: app.id)?.permits(app) == true
    }

    func resolve(_ name: String) -> [DesktopApp] {
        if validAppID(name), let url = workspace.urlForApplication(withBundleIdentifier: name),
           let app = DesktopApp(url), app.id == name, eligible(app.id) {
            return [app]
        }
        let running = workspace.runningApplications.filter {
            !$0.isTerminated && $0.localizedName?.caseInsensitiveCompare(name) == .orderedSame
        }.compactMap { $0.bundleURL.flatMap(DesktopApp.init) }.filter { eligible($0.id) }
        if !running.isEmpty { return running }

        let apps = catalog()
        let exact = apps.filter {
            $0.id.caseInsensitiveCompare(name) == .orderedSame ||
            $0.name.caseInsensitiveCompare(name) == .orderedSame
        }
        if !exact.isEmpty { return exact }
        return apps.filter { $0.name.localizedCaseInsensitiveContains(name) || $0.id.localizedCaseInsensitiveContains(name) }
    }

    private func catalog() -> [DesktopApp] {
        var urls = workspace.runningApplications
            .filter { $0.activationPolicy != .prohibited && !$0.isTerminated }
            .compactMap(\.bundleURL)
        let roots = ["/System/Applications", "/Applications", NSHomeDirectory() + "/Applications"]
        for root in roots {
            guard let items = FileManager.default.enumerator(
                at: URL(fileURLWithPath: root), includingPropertiesForKeys: [.isDirectoryKey],
                options: [.skipsHiddenFiles, .skipsPackageDescendants]
            ) else { continue }
            for case let url as URL in items where url.pathExtension.lowercased() == "app" {
                urls.append(url)
            }
        }
        var seen: Set<String> = []
        return urls.compactMap(DesktopApp.init).filter { eligible($0.id) && seen.insert($0.id).inserted }
    }

    func list(query: String) -> [[String: Any]] {
        let running = Set(workspace.runningApplications.filter { !$0.isTerminated }.compactMap(\.bundleIdentifier))
        return catalog()
            .filter { query.isEmpty || $0.name.localizedCaseInsensitiveContains(query)
                || $0.id.localizedCaseInsensitiveContains(query) }
            .sorted {
                let leftRunning = running.contains($0.id), rightRunning = running.contains($1.id)
                return leftRunning != rightRunning ? leftRunning
                    : $0.name.localizedStandardCompare($1.name) == .orderedAscending
            }
            .prefix(100)
            .map { ["app_id": $0.id, "name": $0.name, "running": running.contains($0.id)] }
    }

    func open(_ id: String) async throws -> [String: Any] {
        try DesktopSession.requireActive()
        guard validAppID(id), eligible(id) else {
            throw ComputerError("This application is outside the configured access policy.")
        }
        try await refreshGrants()
        let running = NSRunningApplication.runningApplications(withBundleIdentifier: id)
        if let permitted = running.first(where: permits) {
            return ["app_id": id, "pid": permitted.processIdentifier, "status": "already_running"]
        }
        let url = running.compactMap(\.bundleURL).first
            ?? workspace.urlForApplication(withBundleIdentifier: id)
            ?? catalog().first(where: { $0.id == id })?.url
        guard let url, let app = DesktopApp(url), app.id == id else {
            throw ComputerError("No installed application matches this app id.")
        }
        if grant(for: id)?.permits(app) != true {
            guard !declined.contains(id) else {
                throw ComputerError("Access to this application was declined for this connection.")
            }
            try DesktopSession.requireActive()
            let response: AppApproval
            if let controller = connection.identity, storeAvailable {
                response = try await ApprovalStoreClient.authorize(controller, app: app)
            } else {
                response = try await AppApproval.request(app, controller: connection.identity, remember: false)
            }
            try connection.requireLive()
            switch response {
            case .once(let grant):
                sessionGrants[id] = grant
            case .always:
                sessionGrants.removeValue(forKey: id)
                try await refreshGrants()
            case .denied:
                declined.insert(id)
                throw ComputerError("Access to this application was declined on the Mac.")
            case .unavailable:
                throw ComputerError("No approval was received on the Mac.")
            }
        }
        try DesktopSession.requireActive()
        try connection.requireLive()
        guard grant(for: id)?.permits(app) == true else {
            throw ComputerError("The application changed after access was approved.")
        }
        if let permitted = NSRunningApplication.runningApplications(withBundleIdentifier: id).first(where: permits) {
            return ["app_id": id, "pid": permitted.processIdentifier, "status": "already_running"]
        }
        let config = NSWorkspace.OpenConfiguration()
        config.activates = false
        config.addsToRecentItems = false
        config.allowsRunningApplicationSubstitution = false
        config.promptsUserIfNeeded = false
        let result = try await workspace.openApplication(at: app.url, configuration: config)
        try await refreshGrants()
        guard result.bundleIdentifier == id, permits(result) else {
            throw ComputerError("The running application no longer matches the approved application.")
        }
        return ["app_id": id, "pid": result.processIdentifier, "status": "opened"]
    }
}
#endif
