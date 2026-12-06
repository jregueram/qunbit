import XCTest
@testable import Qunbit

final class PortalTests: XCTestCase {
    func testMemberLandingPageAndOriginBoundary() throws {
        XCTAssertEqual(Portal.member.path, "/mi-cuenta.html")
        XCTAssertTrue(Portal.contains(Portal.member))
        let host = try XCTUnwrap(Portal.origin.host)
        for text in ["http://\(host)/", "https://login.\(host)/", "https://\(host):444/",
                     "https://\(host)@invalid.example/", "https://a:b@\(host)/", "file:///index.html"] {
            XCTAssertFalse(Portal.contains(try XCTUnwrap(URL(string: text))), text)
        }
    }

    func testEnrollmentSendsOnlyTheServerIssuedMemberCookie() throws {
        let host = try XCTUnwrap(Portal.origin.host)
        func cookie(_ name: String, _ domain: String) throws -> HTTPCookie {
            try XCTUnwrap(HTTPCookie(properties: [.domain: domain, .path: "/", .secure: "TRUE", .name: name, .value: "fixture"]))
        }
        let member = try cookie("__Host-qunbit-community", host)
        let owner = try cookie("__Host-qunbit-session", host)
        let other = try cookie("__Host-qunbit-community", "elsewhere.example")
        XCTAssertThrowsError(try Portal.memberCookieHeader([owner, other]))
        XCTAssertEqual(try Portal.memberCookieHeader([member, owner, other]), "__Host-qunbit-community=fixture")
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
