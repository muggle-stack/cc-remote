import Darwin
import Foundation
import Security

enum ControllerIdentity: String, Codable, CaseIterable {
    case antigravity, codex, codexDesktop, claude

    var name: String {
        switch self {
        case .antigravity: return "Antigravity"
        case .codex: return "Codex"
        case .codexDesktop: return "Codex Desktop"
        case .claude: return "Claude Code"
        }
    }

    fileprivate static func verify(_ code: SecCode) -> Self? {
        var staticCode: SecStaticCode?
        var information: CFDictionary?
        guard SecCodeCopyStaticCode(code, [], &staticCode) == errSecSuccess, let staticCode,
              SecCodeCopySigningInformation(staticCode, SecCSFlags(rawValue: kSecCSSigningInformation),
                                             &information) == errSecSuccess,
              let fields = information as? [String: Any],
              let team = fields[kSecCodeInfoTeamIdentifier as String] as? String,
              let identifier = fields[kSecCodeInfoIdentifier as String] as? String,
              let flags = fields[kSecCodeInfoFlags as String] as? UInt32,
              flags & 0x10000 != 0, // CS_RUNTIME
              (fields[kSecCodeInfoEntitlementsDict as String] as? [String: Any])?[
                "com.apple.security.get-task-allow"] as? Bool != true
        else { return nil }

        let controller: Self
        switch (team, identifier) {
        case ("EQHXZ8M8AV", "cli"): controller = .antigravity
        case ("2DC432GLL2", "codex"): controller = .codex
        case ("2DC432GLL2", "com.openai.codex"): controller = .codexDesktop
        case ("Q6L2SF6YDW", "com.anthropic.claude-code"): controller = .claude
        default: return nil
        }
        // Signing metadata alone does not establish a Developer ID identity.
        let rule = """
            anchor apple generic and identifier "\(identifier)" and certificate leaf[subject.OU] = "\(team)" \
            and certificate 1[field.1.2.840.113635.100.6.2.6] exists \
            and certificate leaf[field.1.2.840.113635.100.6.1.13] exists
            """
        var requirement: SecRequirement?
        guard SecRequirementCreateWithString(rule as CFString, [], &requirement) == errSecSuccess,
              let requirement, SecCodeCheckValidity(code, [], requirement) == errSecSuccess
        else { return nil }
        return controller
    }
}

private struct ProcessIdentity: Equatable {
    let pid: pid_t
    let parent: pid_t
    let seconds: UInt64
    let microseconds: UInt64

    init?(_ pid: pid_t) {
        guard pid > 1 else { return nil }
        var info = proc_bsdinfo()
        let size = Int32(MemoryLayout<proc_bsdinfo>.size)
        guard proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, size) == size,
              info.pbi_uid == geteuid(), info.pbi_pid == UInt32(pid) else { return nil }
        self.pid = pid
        parent = pid_t(info.pbi_ppid)
        seconds = info.pbi_start_tvsec
        microseconds = info.pbi_start_tvusec
    }
}

struct ControllerConnection {
    let identity: ControllerIdentity?
    private let peer: ProcessIdentity
    private let peerCode: SecCode
    private let controller: ProcessIdentity?
    private let controllerCode: SecCode?

    init(socket: Int32) throws {
        var uid: uid_t = 0
        var gid: gid_t = 0
        var pid: pid_t = 0
        var pidSize = socklen_t(MemoryLayout<pid_t>.size)
        var token = audit_token_t()
        var tokenSize = socklen_t(MemoryLayout<audit_token_t>.size)
        var code: SecCode?
        guard getpeereid(socket, &uid, &gid) == 0, uid == geteuid(),
              getsockopt(socket, SOL_LOCAL, LOCAL_PEERPID, &pid, &pidSize) == 0,
              pidSize == MemoryLayout<pid_t>.size, let peer = ProcessIdentity(pid),
              getsockopt(socket, SOL_LOCAL, LOCAL_PEERTOKEN, &token, &tokenSize) == 0,
              tokenSize == MemoryLayout<audit_token_t>.size,
              SecCodeCopyGuestWithAttributes(nil, [
                  kSecGuestAttributeAudit as String: withUnsafeBytes(of: &token) { Data($0) },
              ] as CFDictionary, [], &code) == errSecSuccess,
              let code, SecCodeCheckValidity(code, [], nil) == errSecSuccess,
              ProcessIdentity(pid) == peer else {
            throw ComputerError("macOS could not verify the local MCP connection.")
        }
        self.peer = peer
        peerCode = code

        // A shell or other intermediary can be started by a tool call. Only
        // the direct, live controller that launched the MCP process can reuse
        // permissions. Unknown controllers can still request a local one-time grant.
        var parentCode: SecCode?
        if let parent = ProcessIdentity(peer.parent),
           SecCodeCopyGuestWithAttributes(nil, [
               kSecGuestAttributePid as String: parent.pid,
           ] as CFDictionary, [], &parentCode) == errSecSuccess,
           let parentCode, let identity = ControllerIdentity.verify(parentCode),
           ProcessIdentity(peer.pid) == peer, ProcessIdentity(parent.pid) == parent {
            self.identity = identity
            controller = parent
            controllerCode = parentCode
        } else {
            identity = nil
            controller = nil
            controllerCode = nil
        }
    }

    func requireLive() throws {
        var socket = pollfd(fd: STDIN_FILENO, events: 0, revents: 0)
        guard poll(&socket, 1, 0) >= 0, socket.revents & Int16(POLLHUP | POLLERR | POLLNVAL) == 0,
              ProcessIdentity(peer.pid) == peer,
              SecCodeCheckValidity(peerCode, [], nil) == errSecSuccess else {
            throw ComputerError("The original MCP connection is no longer available.")
        }
        if let controller, let controllerCode {
            guard ProcessIdentity(controller.pid) == controller,
                  ControllerIdentity.verify(controllerCode) == identity else {
                throw ComputerError("The verified Computer Use controller is no longer available.")
            }
        }
    }
}
