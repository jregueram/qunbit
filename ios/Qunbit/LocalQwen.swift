import Foundation
import CryptoKit

private final class ModelRedirects: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) {
        guard let url=request.url, url.scheme=="https", url.user==nil, url.password==nil else {
            completionHandler(nil); return
        }
        completionHandler(request)
    }
}

// The model is data, never downloaded executable code. The native framework
// is pinned and linked during CI. No account credentials go to the model host.
actor LocalQwen {
    static let shared = LocalQwen()
    static let digest = "74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db"
    static let bytes = 491400032
    static let remote = URL(string: "https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/9217f5db79a29953eb74d5343926648285ec7e67/qwen2.5-0.5b-instruct-q4_k_m.gguf")!
    private var prepared: URL?
    private var preparing = false
    private let session: URLSession = {
        let c = URLSessionConfiguration.ephemeral
        c.httpShouldSetCookies = false
        c.httpCookieStorage = nil
        c.urlCredentialStorage = nil
        c.allowsCellularAccess = false
        c.allowsExpensiveNetworkAccess = false
        c.allowsConstrainedNetworkAccess = false
        c.timeoutIntervalForRequest = 60
        c.timeoutIntervalForResource = 900
        return URLSession(configuration:c,delegate:ModelRedirects(),delegateQueue:nil)
    }()

    static func verify(_ file: URL) throws {
        let size = try file.resourceValues(forKeys:[.fileSizeKey]).fileSize
        guard size == bytes else { throw ClientError.response }
        let reader = try FileHandle(forReadingFrom:file)
        defer { try? reader.close() }
        var hash = SHA256()
        while let chunk = try reader.read(upToCount: 1024*1024), !chunk.isEmpty {
            try Task.checkCancellation()
            hash.update(data:chunk)
        }
        guard hash.finalize().map({String(format:"%02x",Int($0))}).joined() == digest else {
            throw ClientError.response
        }
    }

    static func infer(file: URL, prompt: String, expires: Double) throws -> (String, Int, Int) {
        try Task.checkCancellation()
        guard expires.isFinite, prompt.utf8.count <= 1816 else { throw ClientError.response }
        let clean = prompt.replacingOccurrences(of:"<|",with:"")
        let formatted = "<|im_start|>system\nReturn UP, FLAT or DOWN from the public market data. No orders.<|im_end|>\n<|im_start|>user\n" + clean + "<|im_end|>\n<|im_start|>assistant"
        let available = min(80, expires-Date().timeIntervalSince1970)
        guard available > 1 else { throw ClientError.expired }
        var out = [CChar](repeating:0,count:16)
        var count: Int32 = 0
        let start = ProcessInfo.processInfo.systemUptime
        let rc = file.path.withCString { path in
            formatted.withCString { input in
                out.withUnsafeMutableBufferPointer { buffer in
                    QunbitDirection(path,input,available,Int32(min(6,ProcessInfo.processInfo.activeProcessorCount)),
                                    buffer.baseAddress,buffer.count,&count)
                }
            }
        }
        try Task.checkCancellation()
        let answer = out.withUnsafeBufferPointer { String(cString:$0.baseAddress!) }
        let ms = max(1, Int((ProcessInfo.processInfo.systemUptime-start)*1000))
        guard rc == 0, ["UP","FLAT","DOWN"].contains(answer), count > 0, count <= 1976,
              Date().timeIntervalSince1970 < expires else { throw ClientError.response }
        return (answer,Int(count),ms)
    }

    // Only an explicit user action can trigger the large download. On later
    // app launches an existing model is rehashed and probed before advertising it.
    func prepare(download: Bool) async throws -> (Int, Int) {
        guard !preparing else { throw ClientError.unavailable }
        preparing = true
        defer { preparing = false }
        let fm = FileManager.default
        var directory = try fm.url(for:.applicationSupportDirectory,in:.userDomainMask,appropriateFor:nil,create:true)
            .appendingPathComponent("QunbitModels",isDirectory:true)
        try fm.createDirectory(at:directory,withIntermediateDirectories:true)
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try directory.setResourceValues(values)
        let model = directory.appendingPathComponent("qwen-\(Self.digest).gguf")
        if fm.fileExists(atPath:model.path), download {
            do { try Self.verify(model) }
            catch is CancellationError { throw CancellationError() }
            catch { try fm.removeItem(at:model) }
        }
        if !fm.fileExists(atPath:model.path) {
            guard download else { throw ClientError.unavailable }
            let (temporary, response) = try await session.download(from:Self.remote)
            defer { try? fm.removeItem(at:temporary) }
            guard let http = response as? HTTPURLResponse, http.statusCode == 200,
                  http.url?.scheme == "https" else { throw ClientError.response }
            try Self.verify(temporary)
            try Task.checkCancellation()
            try fm.moveItem(at:temporary,to:model)
        }
        try Self.verify(model)
        let (_,tokens,ms) = try Self.infer(file:model,prompt:"Local runtime validation. Return FLAT.",
                                           expires:Date().timeIntervalSince1970+75)
        prepared = model
        return (tokens,ms)
    }
    func direction(_ prompt: String, expires: Double) throws -> String {
        guard !preparing, let file = prepared else { throw ClientError.unavailable }
        return try Self.infer(file:file,prompt:prompt,expires:expires).0
    }

    func testFixture(_ file: URL) throws -> String {
        try Self.verify(file)
        return try Self.infer(file:file,prompt:"Local runtime validation. Return FLAT.",
                              expires:Date().timeIntervalSince1970+80).0
    }
}
