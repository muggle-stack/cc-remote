import Foundation

struct ClickExpectation: Decodable {
    enum Scope: String, Decodable {
        case window, focused, selected
    }

    struct Control: Decodable {
        let text: String
        let role: String?
        let scope: Scope

        func matches(text candidate: String) -> Bool {
            candidate.localizedCaseInsensitiveContains(text)
        }
    }

    enum Condition {
        case windowChanged
        case control(Control)
    }

    let condition: Condition
    let timeout: Duration

    private enum CodingKeys: String, CodingKey {
        case windowChanged = "window_changed"
        case control
        case timeout = "timeout_ms"
    }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        let changed = try values.decodeIfPresent(Bool.self, forKey: .windowChanged)
        let control = try values.decodeIfPresent(Control.self, forKey: .control)
        let milliseconds = try values.decodeIfPresent(Int.self, forKey: .timeout) ?? 1_200
        guard (50...2_000).contains(milliseconds) else {
            throw DecodingError.dataCorruptedError(forKey: .timeout, in: values,
                                                   debugDescription: "Wait timeout must be 50–2000 ms.")
        }
        switch (changed, control) {
        case (true?, nil):
            condition = .windowChanged
        case (nil, let control?) where !control.text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && control.text.count <= 200 && (control.role.map { (1...80).contains($0.count) } ?? true):
            condition = .control(control)
        default:
            throw DecodingError.dataCorrupted(.init(codingPath: decoder.codingPath,
                                                    debugDescription: "Choose one click wait condition."))
        }
        timeout = .milliseconds(milliseconds)
    }

    @MainActor
    func wait<Value>(_ probe: (ContinuousClock.Instant) throws -> Value?) async throws -> Value? {
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: timeout)
        while clock.now < deadline {
            try Task.checkCancellation()
            let value = try probe(deadline)
            if let value, clock.now < deadline { return value }
            let next = min(deadline, clock.now.advanced(by: .milliseconds(50)))
            if clock.now < next { try await clock.sleep(until: next) }
        }
        return nil
    }
}
