import AuthenticationServices
import Foundation

extension ServerManifest {
  /// The session cookie to install when the server hands a sign-in made in the system sheet to
  /// this app; nil keeps the server's own login form in the web view.
  var passkeySignInCookieName: String? {
    guard passkeyLogin, let auth, auth.mode == .accounts else { return nil }
    return auth.sessionCookie
  }
}

/// Sign-in to an accounts server through the system sign-in sheet, where passkeys work on any host
/// and port. In the web view they need Associated Domains, which a private network can't serve.
///
/// The sheet shows the server's own login page, so a password works there too. The page returns a
/// one-time code on `omnigent://`, a scheme any app can claim, so the code is bound to a PKCE
/// challenge (RFC 7636, S256) and redeems only with the verifier kept here.
@MainActor
final class AccountsPasskeyLogin {
  /// Shared by every web view, so one sign-in sheet is open at a time.
  static let shared = AccountsPasskeyLogin()
  nonisolated static let callbackScheme = "omnigent"
  nonisolated static let callbackHost = "auth"
  nonisolated static let callbackPath = "/callback"
  nonisolated static let redirectURI = "omnigent://auth/callback"

  private let session: URLSession
  private let browser: WebAuthenticationBrowser
  private let now: () -> Date

  init(
    session: URLSession = OidcCredentials.defaultSession,
    sessionFactory: WebAuthenticationBrowser.SessionFactory? = nil,
    now: @escaping () -> Date = Date.init
  ) {
    self.session = session
    browser = WebAuthenticationBrowser(sessionFactory: sessionFactory)
    self.now = now
  }

  /// Signs in through the system sheet and returns the new session token. A closed sheet or a
  /// cancelled task throws `CancellationError`; every other failure is an ``OidcSignInError``.
  func signIn(serverURL: URL, anchor: ASPresentationAnchor) async throws -> OidcSessionToken {
    try Task.checkCancellation()
    let host = serverURL.omnigentHostLabel
    guard let verifier = OAuthSupport.randomValue(), let state = OAuthSupport.randomValue() else {
      throw OidcSignInError.browserUnavailable(host: host)
    }
    guard
      let loginURL = Self.loginURL(
        serverURL: serverURL, state: state, challenge: OAuthSupport.challenge(for: verifier))
    else { throw OidcSignInError.invalidServerURL }

    let callback: URL
    do {
      callback = try await browser.callbackURL(
        for: loginURL, callback: .customScheme(Self.callbackScheme), anchor: anchor)
    } catch let error as WebAuthenticationBrowserError {
      throw OidcSignInError(error, host: host)
    }
    try Task.checkCancellation()
    let code = try Self.handoffCode(from: callback, state: state, host: host)
    return try await exchange(code: code, verifier: verifier, serverURL: serverURL)
  }

  /// Trades the one-time code for a session. The server uses the code up on any attempt, so a
  /// failure needs a new sign-in.
  private func exchange(code: String, verifier: String, serverURL: URL) async throws
    -> OidcSessionToken
  {
    guard let url = serverURL.omnigentEndpoint("/auth/mobile-handoff/exchange") else {
      throw OidcSignInError.invalidServerURL
    }
    let host = serverURL.omnigentHostLabel
    var request = URLRequest(
      url: url, cachePolicy: .reloadIgnoringLocalCacheData,
      timeoutInterval: OidcCredentials.networkTimeout)
    request.httpMethod = "POST"
    request.httpShouldHandleCookies = false
    request.setValue("application/json", forHTTPHeaderField: "Content-Type")
    request.setValue("application/json", forHTTPHeaderField: "Accept")
    request.httpBody = try JSONSerialization.data(
      withJSONObject: ["code": code, "code_verifier": verifier])
    let requestedAt = now()
    let (data, response) = try await OidcCredentials.send(request, over: session, host: host)
    guard response.statusCode == 200,
      let minted = OidcCredentials.sessionToken(
        from: OidcCredentials.jsonObject(data), key: "token", requestedAt: requestedAt)
    else { throw OidcSignInError.exchangeFailed(host: host) }
    return minted
  }

  /// The server's login page, asked to hand its sign-in to this app. Nil for a URL without an
  /// http(s) origin.
  static func loginURL(serverURL: URL, state: String, challenge: String) -> URL? {
    guard let scheme = serverURL.scheme?.lowercased(), scheme == "http" || scheme == "https",
      serverURL.omnigentOrigin != nil, let login = serverURL.omnigentEndpoint("/login"),
      var components = URLComponents(url: login, resolvingAgainstBaseURL: false)
    else { return nil }
    components.queryItems = [
      URLQueryItem(name: "mobile_handoff", value: "1"),
      // The page keeps this query and adds the code to it, so the state comes back with the code.
      URLQueryItem(name: "redirect_uri", value: "\(redirectURI)?state=\(state)"),
      URLQueryItem(name: "code_challenge", value: challenge),
      URLQueryItem(name: "code_challenge_method", value: "S256"),
    ]
    return components.url
  }

  /// The one-time code in a callback for this app's redirect URI and exact `state`.
  static func handoffCode(from callback: URL, state: String, host: String) throws -> String {
    guard let components = URLComponents(url: callback, resolvingAgainstBaseURL: false),
      components.scheme?.lowercased() == callbackScheme, components.host == callbackHost,
      components.user == nil, components.password == nil, components.port == nil,
      components.path == callbackPath, components.fragment == nil,
      let items = OidcCredentials.formItems(components.percentEncodedQuery)
    else { throw OidcSignInError.invalidCallback(host: host) }
    let states = items.filter { $0.name == "state" }
    let codes = items.filter { $0.name == "code" }
    guard states.count == 1, states.first?.value == state,
      codes.count == 1, let code = codes.first?.value, !code.isEmpty
    else { throw OidcSignInError.invalidCallback(host: host) }
    return code
  }

  /// The page to return to when `url` is the web app sending a signed-out user to
  /// `<mount>/login?return_to=…`, or nil for any other page. The plain form (after signing out),
  /// an expired link's and a forced re-authentication's stay in the web view.
  static func returnURL(forLoginPage url: URL, serverURL: URL) -> URL? {
    guard let origin = url.omnigentOrigin, origin == serverURL.omnigentOrigin,
      let components = URLComponents(url: url, resolvingAgainstBaseURL: false),
      components.percentEncodedPath == OidcWebSession.mountPath(of: serverURL) + "/login",
      let items = OidcCredentials.formItems(components.percentEncodedQuery),
      items.count == 1, let returnTo = items.first, returnTo.name == "return_to"
    else { return nil }
    let page = returnTo.value.flatMap { URL(string: $0, relativeTo: serverURL)?.absoluteURL }
    guard let page, OidcWebSession.isPage(page, of: serverURL) else { return serverURL }
    return page
  }
}
