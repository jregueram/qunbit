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

    func testBackgroundTaskIsDeclaredWithoutContinuousModes() {
        XCTAssertEqual(Bundle.main.object(forInfoDictionaryKey: "UIBackgroundModes") as? [String], ["processing"])
        XCTAssertEqual(Bundle.main.object(forInfoDictionaryKey: "BGTaskSchedulerPermittedIdentifiers") as? [String], [Portal.taskID])
    }
}
