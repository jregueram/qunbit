import XCTest
@testable import Qunbit

final class PortalTests: XCTestCase {
    func testActualQwenFixture() async throws {
        let file = try XCTUnwrap(Bundle(for:Self.self).url(forResource:"fixture",withExtension:"gguf"))
        let answer = try await LocalQwen.shared.testFixture(file)
        XCTAssertTrue(["UP","DOWN","FLAT"].contains(answer))
    }

    @MainActor func testForegroundWorkRequiresConsentPowerAndCooldown() {
        let now = Date(timeIntervalSince1970: 1000)
        let old = now.addingTimeInterval(-60)
        XCTAssertTrue(Contribution.foregroundDue(now: now, last: old, active: true,
                                                 permitted: true, limit: 4, busy: false))
        for (active, power, limit, busy) in [(false,true,4,false), (true,false,4,false),
                                            (true,true,0,false), (true,true,4,true)] {
            XCTAssertFalse(Contribution.foregroundDue(now: now, last: old, active: active,
                                                      permitted: power, limit: limit, busy: busy))
        }
        XCTAssertFalse(Contribution.foregroundDue(now: now, last: now.addingTimeInterval(-59),
                                                  active: true, permitted: true, limit: 4, busy: false))
    }

    private func withFixtureOrigin(_ body: () throws -> Void) rethrows {
        let old = UserDefaults.standard.object(forKey: Portal.originKey)
        UserDefaults.standard.set("https://fixture.tailtest.ts.net", forKey: Portal.originKey)
        defer {
            if let old { UserDefaults.standard.set(old, forKey: Portal.originKey) }
            else { UserDefaults.standard.removeObject(forKey: Portal.originKey) }
        }
        try body()
    }

    func testPrivateOriginValidation() {
        XCTAssertNotNil(Portal.validatedOrigin("https://fixture.tailtest.ts.net"))
        for invalid in ["http://fixture.tailtest.ts.net","https://fixture.tailtest.ts.net/",
                        "https://fixture.tailtest.ts.net:443","https://fixture.tailtest.ts.net?x=1",
                        "https://fixture.tailtest.ts.net#x","https://fixture.tailtest.ts.net.evil.example",
                        "https://user@fixture.tailtest.ts.net","https://ts.net","https://public.example",
                        "https://qunbit-relay.onrender.com","https://fixture.tailtest.ts.net/path"] {
            XCTAssertNil(Portal.validatedOrigin(invalid), invalid)
        }
    }

    func testAndroidEntryAndOriginBoundary() throws {
      try withFixtureOrigin {
        XCTAssertEqual(Portal.entry?.absoluteString, "https://fixture.tailtest.ts.net/")
        let member = try XCTUnwrap(Portal.member)
        XCTAssertEqual(member.path, "/mi-cuenta.html")
        XCTAssertTrue(Portal.contains(member))
        let host = try XCTUnwrap(Portal.origin?.host)
        for text in ["http://\(host)/", "https://login.\(host)/", "https://\(host):444/",
                     "https://\(host)@invalid.example/", "https://a:b@\(host)/", "file:///index.html"] {
            XCTAssertFalse(Portal.contains(try XCTUnwrap(URL(string: text))), text)
        }
      }
    }

    func testNativeComputeBridgeIsScopedToVolunteerPage() throws {
      try withFixtureOrigin {
        let base = try XCTUnwrap(Portal.origin).absoluteString
        XCTAssertTrue(Portal.volunteerPage(URL(string: base + "/aportacion.html")!))
        for url in [base + "/aportacion.html#panel", base + "/aportacion.html?test=1",
                    base + "/mi-cuenta.html", base + "/", "https://example.org/aportacion.html"] {
            XCTAssertFalse(Portal.volunteerPage(try XCTUnwrap(URL(string:url))), url)
        }
        XCTAssertNotNil(Bundle.main.url(forResource:"SharedPortal", withExtension:"js"))
      }
    }

    func testEnrollmentSendsOnlyTheServerIssuedMemberCookie() throws {
      try withFixtureOrigin {
        let host = try XCTUnwrap(Portal.origin?.host)
        func cookie(_ name: String, _ domain: String) throws -> HTTPCookie {
            try XCTUnwrap(HTTPCookie(properties: [.domain: domain, .path: "/", .secure: "TRUE", .name: name, .value: "fixture"]))
        }
        let member = try cookie("__Host-qunbit-community", host)
        let owner = try cookie("__Host-qunbit-session", host)
        let other = try cookie("__Host-qunbit-community", "elsewhere.example")
        XCTAssertThrowsError(try Portal.memberCookieHeader([owner, other]))
        XCTAssertEqual(try Portal.memberCookieHeader([member, owner, other]), "__Host-qunbit-community=fixture")
      }
    }

    @MainActor func testNumericalWorkerDoesNotAdvertiseUnmeasuredModel() {
        let p = Contribution.numericProfile()
        XCTAssertEqual(p["protocol"] as? Int, 1)
        XCTAssertEqual(p["context_tokens"] as? Int, 0)
        XCTAssertEqual(p["counting_mode"] as? String, "none")
        XCTAssertTrue(p["runtime_id"] is NSNull)
        XCTAssertTrue(p["model_sha256"] is NSNull)
    }

    func testInstallationIdentifierIsOptionalForExistingKeychainRecords() throws {
        let legacy = Data(#"{"phase":"active","credential":"fixture"}"#.utf8)
        let item = try JSONDecoder().decode(Installation.self, from: legacy)
        XCTAssertEqual(item.phase, .active)
        XCTAssertNil(item.device)
    }

    func testBackgroundTaskIsDeclaredWithoutContinuousModes() {
        XCTAssertEqual(Bundle.main.object(forInfoDictionaryKey: "UIBackgroundModes") as? [String], ["processing"])
        XCTAssertEqual(Bundle.main.object(forInfoDictionaryKey: "BGTaskSchedulerPermittedIdentifiers") as? [String], [Portal.taskID])
    }
}
