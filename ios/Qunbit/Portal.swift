import Foundation
import WebKit

enum Portal {
    static let originKey = "qunbitPinnedTailnetOrigin"
    static func validatedOrigin(_ text: String) -> URL? {
        guard let url = URL(string: text), let host = url.host,
              url.scheme == "https", url.port == nil, url.user == nil, url.password == nil,
              url.path.isEmpty, url.query == nil, url.fragment == nil,
              text == "https://" + host,
              host.range(of: #"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.ts\.net$"#,
                         options: .regularExpression) != nil else { return nil }
        return url
    }
    static var origin: URL? {
        UserDefaults.standard.string(forKey: originKey).flatMap(validatedOrigin)
    }
    static var entry: URL? { origin.flatMap { URL(string: $0.absoluteString + "/") } }
    static var member: URL? { origin?.appendingPathComponent("mi-cuenta.html") }

    // Only the native setup screen can pin a host, after an unauthenticated
    // TLS check. Never copy cookies, tokens, or the old installation secret.
    @MainActor static func verifyAndPin(_ text: String) async throws {
        guard origin == nil, let candidate = validatedOrigin(text) else { throw ClientError.response }
        let configuration = URLSessionConfiguration.ephemeral
        configuration.httpShouldSetCookies = false
        configuration.httpCookieStorage = nil
        configuration.urlCredentialStorage = nil
        configuration.urlCache = nil
        configuration.timeoutIntervalForRequest = 10
        configuration.timeoutIntervalForResource = 15
        let session = URLSession(configuration: configuration, delegate: NoRedirects(), delegateQueue: nil)
        defer { session.finishTasksAndInvalidate() }
        let endpoint = candidate.appendingPathComponent("api/config")
        let (body, raw) = try await session.data(from: endpoint)
        guard let response = raw as? HTTPURLResponse, response.url == endpoint,
              response.statusCode == 200, body.count <= 8192,
              let info = try JSONSerialization.jsonObject(with: body) as? [String: Any],
              info["origin"] as? String == candidate.absoluteString,
              info["mode"] as? String == "paper", info["engine_connected"] as? Bool == true,
              let version = info["release_version"] as? String, !version.isEmpty,
              origin == nil else { throw ClientError.response }
        UserDefaults.standard.set(candidate.absoluteString, forKey: originKey)
    }
    static func volunteerPage(_ url: URL) -> Bool {
        contains(url) && url.path == "/aportacion.html" &&
            (url.fragment == nil || url.fragment == "") && url.query == nil
    }
    static let taskID = "ch.qunbit.terminal.contribution"

    static func contains(_ url: URL) -> Bool {
        guard let host = origin?.host else { return false }
        return url.scheme?.lowercased() == "https" && url.host?.lowercased() == host &&
        (url.port == nil || url.port == 443) && url.user == nil && url.password == nil
    }

    static func exportable(_ url: URL) -> Bool {
        if contains(url) { return true }
        guard url.scheme == "blob", let inner = URL(string: String(url.absoluteString.dropFirst(5))) else { return false }
        return contains(inner)
    }

    @MainActor static func memberCookie() async throws -> String {
        let cookies = await withCheckedContinuation { completion in
            WKWebsiteDataStore.default().httpCookieStore.getAllCookies { completion.resume(returning: $0) }
        }
        return try memberCookieHeader(cookies)
    }

    static func memberCookieHeader(_ cookies: [HTTPCookie]) throws -> String {
        guard let host = origin?.host else { throw ClientError.memberRequired }
        let session = cookies.filter { cookie in
            let domain = cookie.domain.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: "."))
            return domain == host && cookie.name == "__Host-qunbit-community" && cookie.isSecure &&
                (cookie.expiresDate.map { $0 > Date() } ?? true) &&
                cookie.path == "/"
        }
        guard let value = HTTPCookie.requestHeaderFields(with: session)["Cookie"], !value.isEmpty else {
            throw ClientError.memberRequired
        }
        return value
    }
}

enum ClientError: LocalizedError {
    case memberRequired, vault, response, credentials, unavailable, network, expired
    var errorDescription: String? {
        switch self {
        case .memberRequired: return "Accede primero con tu cuenta individual de Qunbit."
        case .vault: return "El llavero del dispositivo no está disponible."
        case .response: return "La plataforma devolvió una respuesta que no se pudo verificar."
        case .credentials: return "La plataforma ha rechazado la credencial del dispositivo."
        case .unavailable: return "La aportación requiere carga externa, ahorro de batería desactivado y temperatura normal."
        case .network: return "No se pudo conectar con la plataforma."
        case .expired: return "La tarea ha caducado."
        }
    }
}

private final class NoRedirects: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) { completionHandler(nil) }
}

enum ContributionAPI {
    private static let session: URLSession = {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.httpShouldSetCookies = false
        configuration.httpCookieStorage = nil
        configuration.urlCredentialStorage = nil
        configuration.urlCache = nil
        configuration.allowsCellularAccess = false
        configuration.allowsExpensiveNetworkAccess = false
        configuration.allowsConstrainedNetworkAccess = false
        configuration.timeoutIntervalForRequest = 12
        configuration.timeoutIntervalForResource = 18
        return URLSession(configuration: configuration, delegate: NoRedirects(), delegateQueue: nil)
    }()

    static func totals(cookie: String) async throws -> ContributionStats {
        guard let origin = Portal.origin else { throw ClientError.network }
        let url = origin.appendingPathComponent("api/contributions/totals")
        var request = URLRequest(url: url)
        request.httpMethod = "GET"
        request.setValue(cookie, forHTTPHeaderField: "Cookie")
        request.cachePolicy = .reloadIgnoringLocalCacheData
        let (body, rawResponse) = try await session.data(for: request)
        guard let response = rawResponse as? HTTPURLResponse, response.url == url,
              response.statusCode == 200, body.count <= 32768 else { throw ClientError.response }
        return try JSONDecoder().decode(ContributionStats.self, from: body)
    }

    static func post<Response: Decodable>(_ action: String, _ fields: [String: Any],
                                          cookie: String? = nil, as: Response.Type) async throws -> Response {
        guard let origin = Portal.origin else { throw ClientError.network }
        let url = origin.appendingPathComponent("api/contributions/" + action)
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue(origin.absoluteString, forHTTPHeaderField: "Origin")
        if let cookie { request.setValue(cookie, forHTTPHeaderField: "Cookie") }
        request.httpBody = try JSONSerialization.data(withJSONObject: fields)
        let (body, rawResponse) = try await session.data(for: request)
        guard let response = rawResponse as? HTTPURLResponse, response.url == url else { throw ClientError.response }
        if response.statusCode == 401 && cookie != nil { throw ClientError.memberRequired }
        if [401,403].contains(response.statusCode) { throw ClientError.credentials }
        guard (200...299).contains(response.statusCode), body.count <= 32768 else { throw ClientError.response }
        return try JSONDecoder().decode(Response.self, from: body)
    }
}
