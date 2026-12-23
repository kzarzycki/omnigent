import AuthenticationServices
import SwiftUI
import UIKit
import WebKit
import XCTest

@testable import Omnigent

final class AccountsPasskeyGatingTests: XCTestCase {
  func testAccountsServerWithPasskeyLoginAndACookieUsesTheSheet() {
    XCTAssertEqual(cookieName(mode: "accounts", passkeyLogin: "true"), "__Host-ap_session")
  }

  func testEveryOtherServerKeepsItsOwnSignIn() {
    XCTAssertNil(cookieName(mode: "accounts", passkeyLogin: "false"))
    XCTAssertNil(cookieName(mode: "accounts", passkeyLogin: "true", cookie: "null"))
    for mode in ["oidc", "header", "custom", "none"] {
      XCTAssertNil(cookieName(mode: mode, passkeyLogin: "true"), mode)
    }
    XCTAssertNil(ServerManifest.baseline.passkeySignInCookieName)
  }

  private func cookieName(
    mode: String, passkeyLogin: String, cookie: String = #""__Host-ap_session""#
  ) -> String? {
    ServerManifest.parse(
      Data(
        (#"{"manifest_version": 1, "auth": {"mode": "\#(mode)", "session_cookie": \#(cookie)},"#
          + #" "passkey_login": \#(passkeyLogin)}"#).utf8),
      serverURL: URL(string: "https://omnigent.example.com")!
    ).passkeySignInCookieName
  }
}

@MainActor
final class AccountsPasskeyLoginTests: XCTestCase {
  // MARK: Sign-in

  func testSignInOpensTheMountedLoginAndExchangesWithPKCE() async throws {
    let harness = try HandoffHarness()
    harness.server.respond(
      "/omnigent/auth/mobile-handoff/exchange", json: ["token": "session-1", "expires_in": 3600])
    let (task, sheet) = try await harness.startSignIn()

    let login = try XCTUnwrap(URLComponents(url: sheet.url, resolvingAgainstBaseURL: false))
    XCTAssertEqual(login.scheme, "http")
    XCTAssertEqual(login.host, "localhost")
    XCTAssertEqual(login.port, harness.http.port)
    XCTAssertEqual(login.path, "/omnigent/login")
    let query = sheet.query
    XCTAssertEqual(
      Set(query.keys),
      ["mobile_handoff", "redirect_uri", "code_challenge", "code_challenge_method"])
    XCTAssertEqual(query["mobile_handoff"], "1")
    XCTAssertEqual(query["code_challenge_method"], "S256")
    // The formats the login page accepts (web/src/lib/mobileHandoff.ts).
    let challenge = try XCTUnwrap(query["code_challenge"])
    XCTAssertNotNil(challenge.range(of: "^[A-Za-z0-9_-]{43}$", options: .regularExpression))
    XCTAssertNotNil(
      query["redirect_uri"]?.range(
        of: "^omnigent://auth/callback\\?state=[A-Za-z0-9_-]{43}$", options: .regularExpression))
    XCTAssertTrue(sheet.callback.matchesURL(URL(string: "omnigent://auth/callback?code=c")!))
    XCTAssertFalse(sheet.callback.matchesURL(URL(string: "ai.omnigent.ios:/oauth/callback")!))

    sheet.finish(code: "the-code_1")
    let minted = try await task.value
    XCTAssertEqual(
      minted,
      OidcSessionToken(
        token: "session-1", expiresAt: HandoffHarness.now.addingTimeInterval(3600)))

    XCTAssertEqual(harness.server.requests.count, 1)
    let exchange = try XCTUnwrap(harness.server.requests.last)
    XCTAssertEqual(exchange.method, "POST")
    XCTAssertEqual(exchange.path, "/omnigent/auth/mobile-handoff/exchange")
    XCTAssertEqual(exchange.headers["content-type"], "application/json")
    XCTAssertNil(exchange.headers["cookie"])
    let body = try XCTUnwrap(
      JSONSerialization.jsonObject(with: exchange.body) as? [String: String])
    XCTAssertEqual(Set(body.keys), ["code", "code_verifier"])
    XCTAssertEqual(body["code"], "the-code_1")
    let verifier = try XCTUnwrap(body["code_verifier"])
    XCTAssertNotNil(
      verifier.range(of: "^[A-Za-z0-9._~-]{43,128}$", options: .regularExpression))
    XCTAssertEqual(OAuthSupport.challenge(for: verifier), challenge)
  }

  func testChallengeMatchesTheRFC7636Example() {
    XCTAssertEqual(
      OAuthSupport.challenge(for: "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
      "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")
  }

  func testEachSignInHasItsOwnChallengeAndState() async throws {
    let harness = try HandoffHarness()
    var challenges: Set<String> = []
    var redirects: Set<String> = []
    for _ in 0..<3 {
      let (task, sheet) = try await harness.startSignIn()
      challenges.insert(try XCTUnwrap(sheet.query["code_challenge"]))
      redirects.insert(try XCTUnwrap(sheet.query["redirect_uri"]))
      sheet.close()
      _ = try? await task.value
    }
    XCTAssertEqual(challenges.count, 3)
    XCTAssertEqual(redirects.count, 3)
  }

  func testInvalidCallbacksAndCancellationNeverExchange() async throws {
    let harness = try HandoffHarness()
    harness.server.respond(
      "/omnigent/auth/mobile-handoff/exchange", json: ["token": "unexpected"])
    let invalid = OidcSignInError.invalidCallback(host: harness.host)
    let cases: [(String, (FakeHandoffSheet) -> Void, OidcSignInError?)] = [
      ("missing code", { $0.finish("omnigent://auth/callback?state=\($0.state)") }, invalid),
      ("empty code", { $0.finish("omnigent://auth/callback?state=\($0.state)&code=") }, invalid),
      (
        "two codes", { $0.finish("omnigent://auth/callback?state=\($0.state)&code=a&code=b") },
        invalid
      ),
      ("missing state", { $0.finish("omnigent://auth/callback?code=c") }, invalid),
      ("wrong state", { $0.finish("omnigent://auth/callback?state=other&code=c") }, invalid),
      (
        "malformed escape", { $0.finish("omnigent://auth/callback?state=\($0.state)&code=%FF") },
        invalid
      ),
      ("wrong host", { $0.finish("omnigent://other/callback?state=\($0.state)&code=c") }, invalid),
      ("wrong path", { $0.finish("omnigent://auth/other?state=\($0.state)&code=c") }, invalid),
      ("no host", { $0.finish("omnigent:/callback?state=\($0.state)&code=c") }, invalid),
      (
        "a port", { $0.finish("omnigent://auth:1/callback?state=\($0.state)&code=c") }, invalid
      ),
      (
        "wrong scheme", { $0.finish("https://auth/callback?state=\($0.state)&code=c") }, invalid
      ),
      ("no callback", { $0.completion(nil, nil) }, invalid),
      (
        "sheet failed", { $0.completion(nil, NSError(domain: "test", code: 1)) },
        .browserUnavailable(host: harness.host)
      ),
      ("sheet closed", { $0.close() }, nil),
    ]
    for (name, finish, expected) in cases {
      let (task, sheet) = try await harness.startSignIn()
      finish(sheet)
      do {
        _ = try await task.value
        XCTFail("\(name): expected failure")
      } catch {
        if let expected {
          XCTAssertEqual(error as? OidcSignInError, expected, name)
        } else {
          XCTAssertTrue(error is CancellationError, "\(name): \(error)")
        }
      }
    }
    XCTAssertTrue(harness.server.requests.isEmpty)
  }

  func testCancellingTheTaskClosesTheSheet() async throws {
    let harness = try HandoffHarness()
    let (task, sheet) = try await harness.startSignIn()
    task.cancel()
    do {
      _ = try await task.value
      XCTFail("Expected cancellation")
    } catch {
      XCTAssertTrue(error is CancellationError, "\(error)")
    }
    XCTAssertEqual(sheet.cancelCount, 1)
    XCTAssertTrue(harness.server.requests.isEmpty)
  }

  func testUnusableServerURLOpensNoSheet() async throws {
    let harness = try HandoffHarness()
    do {
      _ = try await harness.login.signIn(
        serverURL: URL(string: "ftp://omnigent.example.com")!, anchor: harness.anchor)
      XCTFail("Expected failure")
    } catch {
      XCTAssertEqual(error as? OidcSignInError, .invalidServerURL)
    }
    XCTAssertTrue(harness.sheets.isEmpty)
  }

  // MARK: Exchange

  func testRefusedOrUnusableExchangesFail() async throws {
    let harness = try HandoffHarness()
    let answers: [(Int, [String: Any])] = [
      (401, ["error": "sign-in code invalid or expired"]),
      (401, ["token": "session-1"]),
      (500, [:]),
      (200, [:]),
      (200, ["token": ""]),
      (200, ["token": "a; Domain=evil.example"]),
      (200, ["token": 7]),
    ]
    for (status, json) in answers {
      harness.server.respond(
        "/omnigent/auth/mobile-handoff/exchange", status: status, json: json)
      let (task, sheet) = try await harness.startSignIn()
      sheet.finish(code: "c")
      await assertExchangeFailure(task, harness, "\(status) \(json)")
    }
    XCTAssertEqual(harness.server.requests.count, answers.count, "A used code is never retried")
  }

  func testExchangeDoesNotFollowRedirects() async throws {
    let harness = try HandoffHarness()
    harness.server.respond(
      "/omnigent/auth/mobile-handoff/exchange", status: 307, headers: ["location": "/elsewhere"],
      json: [:])
    harness.server.respond("/elsewhere", json: ["token": "session-1"])
    let (task, sheet) = try await harness.startSignIn()
    sheet.finish(code: "c")
    await assertExchangeFailure(task, harness, "307")
    XCTAssertEqual(
      harness.server.requests.map(\.path), ["/omnigent/auth/mobile-handoff/exchange"])
  }

  // MARK: Routing

  func testOnlyASignedOutPageOpensTheSheet() {
    let server = URL(string: "https://example.com:8443/omnigent/")!
    let login = "https://example.com:8443/omnigent/login"
    let page = "https://example.com:8443/omnigent/c/conv_1?view=terminal"
    XCTAssertEqual(
      returnURL("\(login)?return_to=%2Fomnigent%2Fc%2Fconv_1%3Fview%3Dterminal", server), page)
    // Never leave the server for a page the link names.
    for outside in ["https%3A%2F%2Fevil.example%2F", "%2F%2Fevil.example%2F", "%2Fother", ""] {
      XCTAssertEqual(
        returnURL("\(login)?return_to=\(outside)", server), server.absoluteString, outside)
    }
    for other in [
      login,  // Signed out by the user.
      "\(login)?magic=expired",
      "\(login)?return_to=%2Fomnigent%2F&reauth=1",
      "\(login)?mobile_handoff=1&redirect_uri=omnigent%3A%2F%2Fauth%2Fcallback",
      "https://example.com:8443/login?return_to=%2F",
      "https://example.com:8443/omnigent/auth/login?return_to=%2F",
      "https://example.com:8443/omnigent/register?return_to=%2F",
      "https://example.com/omnigent/login?return_to=%2F",
      "http://example.com:8443/omnigent/login?return_to=%2F",
    ] {
      XCTAssertNil(returnURL(other, server), other)
    }
  }

  func testTheCallbackIsNotADeepLink() {
    // The app's deep links share the scheme: a callback opened outside the sheet does nothing.
    XCTAssertNil(DeepLink.parse(URL(string: "omnigent://auth/callback?state=s&code=c")!))
  }

  // MARK: In the web view

  func testSignedOutPageSignsInThroughTheSheetAndReturns() async throws {
    let app = try await HandoffApp()
    let sheet = try await app.sheet()
    XCTAssertEqual(sheet.query["mobile_handoff"], "1")

    sheet.finish(code: "the-code")

    try await app.waitForRequest("/c/conv_1")
    let page = try XCTUnwrap(app.harness.server.requests.last { $0.path == "/c/conv_1" })
    XCTAssertEqual(
      page.headers["cookie"]?.contains("ap_session=session-1"), true,
      "The page loads with the handed-off session")
    XCTAssertFalse(app.harness.server.requests.contains { $0.path.hasPrefix("/login") })
    let cookies = await app.sessionCookies()
    XCTAssertEqual(cookies.map(\.value), ["session-1"])
    XCTAssertEqual(cookies.map(\.isHTTPOnly), [true])
    await app.close()
  }

  func testClosingTheSheetOpensTheServersOwnLoginForm() async throws {
    let app = try await HandoffApp()
    let sheet = try await app.sheet()

    sheet.close()

    try await app.waitForRequest("/login?return_to=%2Fc%2Fconv_1")
    XCTAssertEqual(app.harness.sheets.count, 1, "The form must not reopen the sheet")
    XCTAssertFalse(
      app.harness.server.requests.contains { $0.path == "/auth/mobile-handoff/exchange" })
    let cookies = await app.sessionCookies()
    XCTAssertTrue(cookies.isEmpty)
    XCTAssertTrue(app.failures.isEmpty)
    await app.close()
  }

  func testAFailedHandoffReturnsToSetupWithTheReason() async throws {
    let app = try await HandoffApp()
    app.harness.server.respond("/auth/mobile-handoff/exchange", status: 401, json: [:])
    let sheet = try await app.sheet()

    sheet.finish(code: "used")

    try await waitUntil("the connect screen") { !app.failures.isEmpty }
    XCTAssertEqual(
      app.failures,
      [OidcSignInError.exchangeFailed(host: app.harness.host).localizedDescription])
    let cookies = await app.sessionCookies()
    XCTAssertTrue(cookies.isEmpty)
    await app.close()
  }

  func testAccountsServerWithoutPasskeyLoginKeepsItsOwnLoginForm() async throws {
    let app = try await HandoffApp(passkeyLogin: false)
    try await app.waitForRequest("/login?return_to=%2Fc%2Fconv_1")
    XCTAssertTrue(app.harness.sheets.isEmpty)
    await app.close()
  }

  // MARK: Helpers

  private func returnURL(_ address: String, _ server: URL) -> String? {
    AccountsPasskeyLogin.returnURL(forLoginPage: URL(string: address)!, serverURL: server)?
      .absoluteString
  }

  private func assertExchangeFailure(
    _ task: Task<OidcSessionToken, Error>, _ harness: HandoffHarness, _ message: String
  ) async {
    do {
      _ = try await task.value
      XCTFail("\(message): expected failure")
    } catch {
      XCTAssertEqual(
        error as? OidcSignInError, .exchangeFailed(host: harness.host), message)
    }
  }
}

/// A server, a fake system sheet, and the sign-in between them.
@MainActor
private final class HandoffHarness {
  nonisolated static let now = Date(timeIntervalSince1970: 1_700_000_000)

  let server = MockAccountsServer()
  let http: MockHTTPServer
  let anchor: ASPresentationAnchor
  let serverURL: URL
  private(set) var sheets: [FakeHandoffSheet] = []
  private let now: Date
  lazy var login = AccountsPasskeyLogin(
    sessionFactory: { [unowned self] url, callback, _, completion in
      let sheet = FakeHandoffSheet(url: url, callback: callback, completion: completion)
      sheets.append(sheet)
      return sheet
    }, now: { [now = self.now] in now })

  var host: String { serverURL.omnigentHostLabel }

  init(mount: String = "/omnigent/", now: Date = HandoffHarness.now) throws {
    let server = server
    let http = try MockHTTPServer(requestHandler: { server.handle($0) })
    self.http = http
    serverURL = URL(string: "http://localhost:\(http.port)\(mount)")!
    self.now = now
    let scene = try XCTUnwrap(
      UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.first)
    anchor = ASPresentationAnchor(windowScene: scene)
  }

  /// Starts a sign-in and waits until its sheet is presented.
  func startSignIn() async throws -> (Task<OidcSessionToken, Error>, FakeHandoffSheet) {
    let presented = sheets.count
    let login = login
    let serverURL = serverURL
    let anchor = anchor
    let task = Task { try await login.signIn(serverURL: serverURL, anchor: anchor) }
    try await waitUntil("the sign-in sheet") { self.sheets.count > presented }
    return (task, try XCTUnwrap(sheets.last))
  }
}

/// The real shell view on a server whose pages send a signed-out user to `/login?return_to=…`,
/// as the web app does.
@MainActor
private final class HandoffApp {
  let harness: HandoffHarness
  private let failureReport = FailureReport()
  private let defaultsName: String

  /// The messages the shell returned to the connect screen with.
  var failures: [String?] { failureReport.messages }

  init(passkeyLogin: Bool = true) async throws {
    // WebKit drops a cookie that is already expired, so this server's clock is the real one.
    let harness = try HandoffHarness(mount: "", now: Date())
    self.harness = harness
    let defaultsName = "omnigent-test-\(UUID().uuidString)"
    self.defaultsName = defaultsName
    harness.server.respond(
      "/.well-known/omnigent.json",
      json: [
        "manifest_version": 1, "passkey_login": passkeyLogin,
        "auth": ["mode": "accounts", "session_cookie": "ap_session"],
      ])
    harness.server.respond(
      "/", html: "<script>location.href = '/login?return_to=%2Fc%2Fconv_1'</script>")
    harness.server.respond("/login", html: "<p>Sign in</p>")
    harness.server.respond("/c/conv_1", html: "<p>Conversation</p>")
    harness.server.respond("/v1/me", json: ["user_id": "alice"])
    harness.server.respond(
      "/auth/mobile-handoff/exchange", json: ["token": "session-1", "expires_in": 3600])
    await deleteSessionCookies()

    let report = failureReport
    let shell = WebShellView(
      initialURL: harness.serverURL, connectToNewServer: {}, switchToServer: { _ in },
      loadFailed: { _, message in report.messages.append(message) }, loadSucceeded: {},
      serverURL: harness.serverURL, accountsLogin: harness.login)
    let defaults = try XCTUnwrap(UserDefaults(suiteName: defaultsName))
    harness.anchor.rootViewController = UIHostingController(
      rootView:
        shell
        .environmentObject(SettingsStore(defaults: defaults))
        .environmentObject(AppRouter())
        .environmentObject(ManagedConfigurationProvider(serverURLs: [])))
    harness.anchor.isHidden = false
  }

  func sheet() async throws -> FakeHandoffSheet {
    try await waitUntil("the sign-in sheet") { !self.harness.sheets.isEmpty }
    return try XCTUnwrap(harness.sheets.last)
  }

  func waitForRequest(_ path: String) async throws {
    try await waitUntil("a request for \(path)") {
      self.harness.server.requests.contains { $0.path == path }
    }
  }

  /// Cookies ignore the port, so any test server on localhost shares them.
  func sessionCookies() async -> [HTTPCookie] {
    await WKWebsiteDataStore.default().httpCookieStore.allCookies()
      .filter { $0.name == "ap_session" && $0.domain.hasSuffix("localhost") }
  }

  func close() async {
    harness.anchor.isHidden = true
    harness.anchor.rootViewController = nil
    await deleteSessionCookies()
    UserDefaults.standard.removePersistentDomain(forName: defaultsName)
  }

  private func deleteSessionCookies() async {
    for cookie in await sessionCookies() {
      await WKWebsiteDataStore.default().httpCookieStore.deleteCookie(cookie)
    }
  }

  private final class FailureReport {
    var messages: [String?] = []
  }
}

/// Canned answers by path without its query, recording every request.
private final class MockAccountsServer: @unchecked Sendable {
  private let lock = NSLock()
  private var responses: [String: (Int, [String: String], Data)] = [:]
  private var received: [MockHTTPServer.Request] = []

  var requests: [MockHTTPServer.Request] { lock.withLock { received } }

  func respond(
    _ path: String, status: Int = 200, headers: [String: String] = [:], json: [String: Any]
  ) {
    let data = try! JSONSerialization.data(withJSONObject: json)
    let headers = headers.merging(["content-type": "application/json"]) { given, _ in given }
    lock.withLock { responses[path] = (status, headers, data) }
  }

  func respond(_ path: String, html: String) {
    lock.withLock {
      responses[path] = (200, ["content-type": "text/html"], Data(html.utf8))
    }
  }

  func handle(_ request: MockHTTPServer.Request) -> (Int, [String: String], Data) {
    lock.withLock {
      received.append(request)
      let path = String(request.path.split(separator: "?", maxSplits: 1).first ?? "")
      return responses[path] ?? (404, [:], Data())
    }
  }
}

@MainActor
private final class FakeHandoffSheet: WebAuthenticationSession {
  let url: URL
  let callback: ASWebAuthenticationSession.Callback
  let completion: ASWebAuthenticationSession.CompletionHandler
  private(set) var cancelCount = 0

  init(
    url: URL, callback: ASWebAuthenticationSession.Callback,
    completion: @escaping ASWebAuthenticationSession.CompletionHandler
  ) {
    self.url = url
    self.callback = callback
    self.completion = completion
  }

  var query: [String: String] {
    let items = URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems ?? []
    return Dictionary(items.map { ($0.name, $0.value ?? "") }) { first, _ in first }
  }

  /// The random state this sign-in expects back.
  var state: String {
    query["redirect_uri"]?.components(separatedBy: "state=").last ?? ""
  }

  func start() -> Bool { true }

  func cancel() { cancelCount += 1 }

  /// Ends as the login page does: the app's redirect with the code added to its query.
  func finish(code: String) { finish("\(query["redirect_uri"] ?? "")&code=\(code)") }

  func finish(_ callback: String) { completion(URL(string: callback), nil) }

  /// The user closes the sheet.
  func close() {
    completion(
      nil,
      NSError(
        domain: ASWebAuthenticationSessionErrorDomain,
        code: ASWebAuthenticationSessionError.Code.canceledLogin.rawValue))
  }
}

@MainActor
private func waitUntil(_ what: String, _ condition: @MainActor () -> Bool) async throws {
  let deadline = Date().addingTimeInterval(30)
  while !condition() {
    guard Date() < deadline else {
      throw URLError(.timedOut, userInfo: [NSLocalizedDescriptionKey: "timed out on \(what)"])
    }
    try await Task.sleep(nanoseconds: 10_000_000)
  }
}