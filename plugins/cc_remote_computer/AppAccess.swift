import AppKit
import ApplicationServices
import Security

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

private struct DesktopApp {
    let id: String
    let name: String
    let url: URL

    init?(_ url: URL) {
        let resolved = url.resolvingSymlinksInPath().standardizedFileURL
        guard resolved.pathExtension.lowercased() == "app",
              let bundle = Bundle(url: resolved), let id = bundle.bundleIdentifier,
              bundle.executableURL != nil, bundle.object(forInfoDictionaryKey: "CFBundlePackageType") as? String == "APPL"
        else { return nil }
        self.id = id
        self.url = resolved
        name = (bundle.object(forInfoDictionaryKey: "CFBundleDisplayName") as? String)
            ?? (bundle.object(forInfoDictionaryKey: "CFBundleName") as? String)
            ?? resolved.deletingPathExtension().lastPathComponent
    }
}

private struct AppGrant {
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

    init?(_ stored: [String: Any]?) {
        guard let path = stored?["path"] as? String,
              let requirement = stored?["requirement"] as? Data else { return nil }
        self.path = path
        self.requirement = requirement
    }

    var stored: [String: Any] {
        ["path": path, "requirement": requirement]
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

private enum AppApproval {
    case once, always, denied, unavailable
}

@MainActor
final class AppAccess {
    let configured: Set<String>
    let requestsEnabled: Bool
    private var sessionGrants: [String: AppGrant] = [:]
    private var declined: Set<String> = []
    private let workspace = NSWorkspace.shared
    private let defaults = UserDefaults.standard
    private let systemApps: Set<String> = [
        "com.apple.loginwindow", "com.apple.SecurityAgent", "com.apple.CoreServicesUIAgent",
        "com.apple.Terminal", "com.googlecode.iterm2", "com.openai.chat",
    ]

    init(configured: Set<String>, requestsEnabled: Bool) {
        self.configured = configured
        self.requestsEnabled = requestsEnabled
    }

    static func approvalKey(_ id: String) -> String { "approvedApp." + id }

    private func excluded(_ id: String) -> Bool {
        id == Bundle.main.bundleIdentifier || systemApps.contains(id)
    }

    private func grant(for id: String) -> AppGrant? {
        sessionGrants[id] ?? AppGrant(defaults.dictionary(forKey: Self.approvalKey(id)))
    }

    func permits(_ app: NSRunningApplication) -> Bool {
        guard let id = app.bundleIdentifier, !excluded(id), !app.isTerminated else { return false }
        return configured.contains(id) || (requestsEnabled && grant(for: id)?.permits(app) == true)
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
        return urls.compactMap(DesktopApp.init).filter {
            !excluded($0.id) && (requestsEnabled || configured.contains($0.id))
                && seen.insert($0.id).inserted
        }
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
        guard !excluded(id), configured.contains(id) || requestsEnabled else {
            throw ComputerError("This application is outside the configured access policy.")
        }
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
        if !configured.contains(id), grant(for: id)?.permits(app) != true {
            guard !declined.contains(id) else {
                throw ComputerError("Access to this application was declined for this connection.")
            }
            guard let verified = AppGrant(for: app) else {
                throw ComputerError("macOS could not verify this application’s code signature.")
            }
            let response = await approval(for: app)
            switch response {
            case .once, .always:
                try DesktopSession.requireActive()
                guard verified.permits(app) else {
                    throw ComputerError("The application changed while waiting for approval.")
                }
                if response == .once {
                    sessionGrants[id] = verified
                } else {
                    sessionGrants.removeValue(forKey: id)
                    defaults.set(verified.stored, forKey: Self.approvalKey(id))
                }
            case .denied:
                declined.insert(id)
                throw ComputerError("Access to this application was declined on the Mac.")
            case .unavailable:
                throw ComputerError("No approval was received on the Mac.")
            }
        }
        try DesktopSession.requireActive()
        guard configured.contains(id) || grant(for: id)?.permits(app) == true else {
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
        guard result.bundleIdentifier == id, permits(result) else {
            throw ComputerError("The running application no longer matches the approved application.")
        }
        return ["app_id": id, "pid": result.processIdentifier, "status": "opened"]
    }

    private func approval(for app: DesktopApp) async -> AppApproval {
        let title = "Allow Computer Use in \(app.name)?"
        let message = "cc-remote requested access to this app on your Mac.\n\(app.id)"
        // A system alert keeps this helper in the background and does not enter a nested AppKit event loop.
        return await Task.detached {
            var response: CFOptionFlags = 0
            let error = CFUserNotificationDisplayAlert(30, kCFUserNotificationNoteAlertLevel,
                nil, nil, nil, title as CFString, message as CFString,
                "Deny" as CFString, "Allow Once" as CFString, "Always Allow" as CFString, &response)
            guard error == 0 else { return .unavailable }
            switch response {
            case kCFUserNotificationAlternateResponse: return .once
            case kCFUserNotificationOtherResponse: return .always
            case kCFUserNotificationDefaultResponse: return .denied
            default: return .unavailable
            }
        }.value
    }
}
