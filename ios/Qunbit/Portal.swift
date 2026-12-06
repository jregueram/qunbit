import Foundation
import WebKit

enum Portal {
    static let origin = URL(string: "https://qunbit-relay.onrender.com")!
    // Android TerminalActivity starts at the same HTTPS root. The server,
    // not the app shell, chooses the authenticated role and destination.
    static let entry = URL(string: origin.absoluteString + "/")!
    static let member = origin.appendingPathComponent("mi-cuenta.html")
    static func volunteerPage(_ url: URL) -> Bool {
        contains(url) && url.path == "/aportacion.html" &&
            (url.fragment == nil || url.fragment == "") && url.query == nil
    }
    static let taskID = "ch.qunbit.terminal.contribution"

    static func contains(_ url: URL) -> Bool {
        url.scheme?.lowercased() == "https" && url.host?.lowercased() == origin.host &&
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
        let host = origin.host!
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
        let url = Portal.origin.appendingPathComponent("api/contributions/totals")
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
        let url = Portal.origin.appendingPathComponent("api/contributions/" + action)
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue(Portal.origin.absoluteString, forHTTPHeaderField: "Origin")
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
