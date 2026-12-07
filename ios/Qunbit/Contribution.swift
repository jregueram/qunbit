import UIKit
import BackgroundTasks
import WebKit

private struct Enrollment: Decodable { let enrolled: Bool; let device: String }
private struct Revocation: Decodable { let revoked: Bool }
private struct Receipt: Decodable { let accepted: Bool }
private struct Claim: Decodable { let job: Job? }
struct ContributionStats: Codable {
    struct Count: Codable {
        let tasks, numerical_tasks, returns, forecasts: Int
        var label: String { "\(numerical_tasks) cálculos · \(returns) rendimientos · \(forecasts) pronósticos" }
    }
    let as_of: Double
    let mine: Count?
    let global_total: Count
}
private struct Job: Decodable {
    struct Payload: Decodable { let returns_bp: [Int32]?; let prompt: String? }
    let kind: String
    let id, token: String
    let expires: Double
    let payload: Payload

    func summary(now: Date) throws -> [String: Int32] {
        guard expires.isFinite, expires > now.timeIntervalSince1970 else { throw ClientError.expired }
        func hex(_ value: String, _ length: Int) -> Bool {
            value.utf8.count == length && value.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
        }
        guard kind == "public_return_summary_v1", hex(id, 32), hex(token, 64), let returns = payload.returns_bp else { throw ClientError.response }
        var result = QunbitSummary()
        guard returns.withUnsafeBufferPointer({ QunbitSummarize($0.baseAddress, $0.count, &result) }) else {
            throw ClientError.response
        }
        return ["count": result.count, "minimum_bp": result.minimum_bp, "maximum_bp": result.maximum_bp,
                "sum_bp": result.sum_bp, "positive": result.positive]
    }
}

@MainActor
final class Contribution {
    static let shared = Contribution()
    private(set) var message = ""
    private(set) var stats: ContributionStats?
    private(set) var statsUnavailable = false
    private var readingStats = false
    private var modelReady = false
    private var modelPreparing = false
    private var modelTask: Task<Void,Never>?
    private var modelSample: [String:Int] = [:]
    private var lastModelAttempt = Date.distantPast
    private var modelAllowed: Bool {
        get {
            guard let host = Portal.origin?.host else { return false }
            return UserDefaults.standard.bool(forKey:"publicQwenAllowed@" + host)
        }
        set {
            guard let host = Portal.origin?.host else { return }
            UserDefaults.standard.set(newValue,forKey:"publicQwenAllowed@" + host)
        }
    }

    func setModelPermission(_ value: Bool) async {
        guard let item = try? DeviceVault.read(), item.phase == .active else { return }
        if !value {
            modelAllowed = false; modelReady = false
            modelTask?.cancel()
            work?.cancel()
            notify("Modelo local desactivado; cálculo numérico disponible.")
            return
        }
        modelAllowed = true
        guard powerPermits else { notify("Conecta el dispositivo a la corriente para preparar el modelo."); return }
        guard !modelPreparing else { return }
        modelTask = Task { @MainActor in
            await prepareModel(download:true)
        }
    }
    private func prepareModel(download: Bool) async {
        guard modelAllowed, !modelPreparing, !modelReady, powerPermits else { return }
        modelPreparing = true
        lastModelAttempt = Date()
        defer { modelPreparing = false; notify() }
        let captured = generation
        notify(download ? "Preparando Qwen local (491 MB si aún no está instalado) por Wi-Fi…" : "Validando modelo local…")
        do {
            let (tokens,ms) = try await LocalQwen.shared.prepare(download:download)
            guard captured == generation, modelAllowed, !Task.isCancelled else { return }
            modelSample = ["sample_input_tokens":tokens,"sample_elapsed_ms":ms,
                           "sample_at":Int(Date().timeIntervalSince1970)]
            modelReady = true
            notify("Qwen local validado. Se anunciará al solicitar una tarea.")
        } catch {
            modelReady = false
            if captured == generation { notify("Modelo local sin validar. Los cálculos numéricos siguen disponibles.") }
        }
    }
    private func advertisedProfile() -> [String:Any] {
        guard modelAllowed, modelReady else { return Self.numericProfile() }
        var profile = Self.numericProfile()
        profile["runtime_id"] = "llama.cpp-b12986-ios-arm64"
        profile["model_id"] = "Qwen2.5-0.5B-Instruct-Q4_K_M"
        profile["model_sha256"] = LocalQwen.digest
        profile["context_tokens"] = 2048
        profile["max_output_tokens"] = 8
        profile["safety_tokens"] = 64
        profile["counting_mode"] = "gguf-exact"
        profile["telemetry"] = modelSample
        return profile
    }

    func refreshStats() async {
        guard !readingStats else { return }
        let captured = generation
        readingStats = true
        defer { readingStats = false; notify() }
        do {
            let item = try DeviceVault.read()
            let value: ContributionStats
            if let item, item.phase == .active {
                value = try await ContributionAPI.post("stats", ["credential":item.credential], as:ContributionStats.self)
                guard let current = try DeviceVault.read(), current.phase == .active,
                      current.credential == item.credential else { return }
            } else {
                let cookie = try await Portal.memberCookie()
                value = try await ContributionAPI.totals(cookie: cookie)
            }
            guard captured == generation else { return }
            let age = Date().timeIntervalSince1970 - value.as_of
            guard age.isFinite, age >= -30, age <= 120 else { throw ClientError.expired }
            stats = value; statsUnavailable = false
        } catch {
            if captured == generation { stats = nil; statsUnavailable = true }
        }
    }
    private(set) var configuring = false
    private(set) var working = false
    private var generation = 0
    private var work: Task<Void, Never>?
    private var lastForegroundRequest: Date = .distantPast

    private func notify(_ text: String? = nil) {
        if let text { message = text }
        NotificationCenter.default.post(name: .contributionChanged, object: nil)
    }

    func register() {
        UIDevice.current.isBatteryMonitoringEnabled = true
        BGTaskScheduler.shared.register(forTaskWithIdentifier: Portal.taskID, using: .main) { task in
            guard let task = task as? BGProcessingTask else { task.setTaskCompleted(success: false); return }
            Task { @MainActor in Contribution.shared.handle(task) }
        }
    }

    private func schedule() {
        guard let item = try? DeviceVault.read(), item.phase == .active else { return }
        let request = BGProcessingTaskRequest(identifier: Portal.taskID)
        request.requiresExternalPower = true
        request.requiresNetworkConnectivity = true
        request.earliestBeginDate = Date(timeIntervalSinceNow: 30 * 60)
        do { try BGTaskScheduler.shared.submit(request) }
        catch { notify("La aportación está activa. iOS no ha admitido esta solicitud de segundo plano.") }
    }

    func resume() async {
        guard !configuring else { return }
        do {
            guard let item = try DeviceVault.read() else { return }
            if item.phase == .active {
                schedule()
                await refreshStats()
                requestForegroundWork()
                return
            }
            await disable()
        } catch { notify(error.localizedDescription) }
    }

    func enable() async {
        guard !configuring else { return }
        configuring = true
        notify()
        defer { configuring = false; notify() }
        do {
            guard try DeviceVault.read() == nil else { throw ClientError.vault }
            let cookie = try await Portal.memberCookie()
            var item = try Installation.new()
            try DeviceVault.write(item)
            let cpus = ProcessInfo.processInfo.activeProcessorCount
            let bucket = cpus <= 2 ? "1-2" : cpus <= 4 ? "3-4" : cpus <= 8 ? "5-8" : "9+"
            let family = UIDevice.current.userInterfaceIdiom == .pad ? "ipad" : "iphone"
            let reply = try await ContributionAPI.post("enroll", [
                "credential": item.credential, "consent": true, "family": family, "cores": bucket,
                "capacity": Self.numericProfile()
            ], cookie: cookie, as: Enrollment.self)
            guard reply.enrolled, reply.device.utf8.count == 24,
                  reply.device.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) else {
                throw ClientError.response
            }
            item.device = reply.device
            item.phase = .active
            try DeviceVault.write(item)
            notify("Aportación activada en este dispositivo.")
            schedule()
            await refreshStats()
            // After the configuration transaction releases its busy flag,
            // the active scene will request bounded work under the same policy.
            Task { @MainActor in
                requestForegroundWork()
            }
        } catch {
            notify(error.localizedDescription)
        }
    }

    func disable() async {
        guard !configuring else { return }
        configuring = true
        defer { configuring = false; notify() }
        generation += 1
        modelAllowed = false; modelReady = false
        modelTask?.cancel()
        stats = nil; statsUnavailable = false
        work?.cancel()
        BGTaskScheduler.shared.cancel(taskRequestWithIdentifier: Portal.taskID)
        do {
            guard var item = try DeviceVault.read() else { return }
            item.phase = .revoking
            try DeviceVault.write(item)
            notify("Aportación detenida. Confirmando la baja con la plataforma…")
            let reply = try await ContributionAPI.post("revoke", ["credential": item.credential], as: Revocation.self)
            guard reply.revoked else { throw ClientError.response }
            try DeviceVault.clear()
            notify("Aportación desactivada.")
        } catch {
            notify("No se pudo confirmar la baja. Vuelve a intentarlo con conexión. " + error.localizedDescription)
        }
    }

    private var powerPermits: Bool {
        let state = UIDevice.current.batteryState
        let info = ProcessInfo.processInfo
        return (state == .charging || state == .full) && !info.isLowPowerModeEnabled &&
            (info.thermalState == .nominal || info.thermalState == .fair)
    }

    var hourlyLimit: Int {
        get { UserDefaults.standard.object(forKey:"publicHourlyLimit") as? Int ?? 4 }
        set { UserDefaults.standard.set(max(0,min(60,newValue)), forKey:"publicHourlyLimit"); notify() }
    }
    func portalState() -> [String: Any] {
        do {
            let item = try DeviceVault.read()
            let mode: String
            switch item?.phase {
            case .active?: mode = "on"
            case .enrolling?: mode = "pending"
            case .revoking?: mode = "revoke"
            case nil: mode = "off"
            }
            var value: [String: Any] = [
                "mode": mode, "hourly": hourlyLimit, "model": modelAllowed, "modelReady": modelReady, "modelPreparing": modelPreparing,
                "busy": configuring, "working": working, "message": message,
                "statsUnavailable": statsUnavailable
            ]
            if let device = item?.device { value["device"] = device }
            if let stats, abs(Date().timeIntervalSince1970 - stats.as_of) <= 120,
               let data = try? JSONEncoder().encode(stats),
               let json = try? JSONSerialization.jsonObject(with: data) {
                value["stats"] = json
            }
            return value
        } catch {
            return ["mode":"unavailable", "hourly":0, "model":false,
                    "busy":false, "working":false, "message":error.localizedDescription]
        }
    }
    // Shared by automatic foreground polling and the explicit action.
    // The server continues to enforce the user's hourly work limit.
    static func foregroundDue(now: Date, last: Date, active: Bool,
                              permitted: Bool, limit: Int, busy: Bool) -> Bool {
        active && permitted && limit > 0 && !busy &&
            now.timeIntervalSince(last) >= 60
    }

    private func requestForegroundWork() {
        let active = (try? DeviceVault.read())?.phase == .active
        let now = Date()
        guard Self.foregroundDue(now: now, last: lastForegroundRequest,
                                 active: active, permitted: powerPermits,
                                 limit: hourlyLimit, busy: working || configuring) else { return }
        lastForegroundRequest = now
        runNow()
    }

    func foregroundTick() async {
        guard !Task.isCancelled, !configuring,
              let item = try? DeviceVault.read(), item.phase == .active else { return }
        // Never start public work after the scene has resigned or while the
        // device is too hot, on battery, or the user's limit is zero.
        guard UIApplication.shared.applicationState == .active else { return }
        await refreshStats()
        guard !Task.isCancelled, UIApplication.shared.applicationState == .active else { return }
        requestForegroundWork()
    }

    func runFromPortal() {
        guard let item = try? DeviceVault.read(), item.phase == .active,
              powerPermits, hourlyLimit > 0 else {
            notify("Para procesar una tarea, activa la aportación y conecta el móvil a la corriente y a Wi-Fi.")
            return
        }
        guard !working, !configuring else { return }
        guard Date().timeIntervalSince(lastForegroundRequest) >= 60 else {
            notify("Ya se ha solicitado una tarea recientemente.")
            return
        }
        requestForegroundWork()
    }

    static func numericProfile() -> [String: Any] {
        let cpus = ProcessInfo.processInfo.activeProcessorCount
        return ["protocol": 1, "cpu_class": cpus >= 4 ? "extended" : "simple",
            "runtime_id": NSNull(), "model_id": NSNull(), "model_sha256": NSNull(),
            "context_tokens": 0, "max_output_tokens": 0, "safety_tokens": 0, "counting_mode": "none"]
    }

    private func processOne() async throws {
        guard let item = try DeviceVault.read(), item.phase == .active else { throw CancellationError() }
        let captured = generation
        func check() throws {
            try Task.checkCancellation()
            guard generation == captured,
                  let active = try DeviceVault.read(), active.phase == .active,
                  active.credential == item.credential else { throw CancellationError() }
            guard powerPermits else { throw ClientError.unavailable }
        }
        try check()
        guard hourlyLimit > 0 else { return }
        if modelAllowed && !modelReady && !modelPreparing && Date().timeIntervalSince(lastModelAttempt) >= 300 {
            await prepareModel(download:false)
        }
        try check()
        let profile = advertisedProfile()
        let claim = try await ContributionAPI.post("claim", ["credential": item.credential,
            "limits": ["hourly": hourlyLimit, "model": modelAllowed && modelReady] as [String:Any],
            "capacity": profile], as: Claim.self)
        try check()
        guard let job = claim.job else { notify("La plataforma no tiene tareas disponibles ahora."); return }
        let result: [String:Any]
        if job.kind == "public_direction_5m_v1" {
            guard modelAllowed, modelReady, let prompt = job.payload.prompt,
                  job.id.utf8.count == 32, job.token.utf8.count == 64 else { throw ClientError.response }
            let answer = try await LocalQwen.shared.direction(prompt,expires:job.expires)
            guard modelAllowed else { throw CancellationError() }
            result = ["direction":answer]
        } else {
            result = try job.summary(now:Date())
        }
        try check()
        guard Date().timeIntervalSince1970 < job.expires else { throw ClientError.expired }
        let receipt = try await ContributionAPI.post("complete", [
            "credential": item.credential, "id": job.id, "token": job.token, "result": result
        ], as: Receipt.self)
        try Task.checkCancellation()
        guard receipt.accepted else { throw ClientError.response }
        notify("La plataforma ha verificado una tarea de este dispositivo.")
        await refreshStats()
    }

    private func start(completion: @escaping (Bool) -> Void) {
        guard !working, !configuring else { completion(false); return }
        working = true
        notify()
        work = Task {
            var success = false
            defer { working = false; work = nil; notify(); completion(success) }
            do { try await processOne(); success = true }
            catch is CancellationError {}
            catch { notify(error.localizedDescription) }
        }
    }

    func runNow() { start { _ in } }

    private func handle(_ task: BGProcessingTask) {
        guard let item = try? DeviceVault.read(), item.phase == .active else {
            task.setTaskCompleted(success: true)
            return
        }
        schedule()
        guard !working, !configuring else { task.setTaskCompleted(success: false); return }
        start { ok in
            task.expirationHandler = nil
            task.setTaskCompleted(success: ok)
        }
        let operation = work
        task.expirationHandler = { operation?.cancel() }
    }
}

extension Notification.Name {
    static let contributionChanged = Notification.Name("ch.qunbit.contribution.changed")
}

// The WebKit bridge is registered only in an isolated content world, not in page JS.
final class VolunteerPortalBridge: NSObject, WKScriptMessageHandlerWithReply {
    func userContentController(_ userContentController: WKUserContentController,
                               didReceive message: WKScriptMessage,
                               replyHandler: @escaping (Any?, String?) -> Void) {
        guard message.name == "qunbitCompute", message.frameInfo.isMainFrame,
              let frameURL = message.frameInfo.request.url, Portal.volunteerPage(frameURL),
              let pageURL = message.webView?.url, Portal.volunteerPage(pageURL),
              let request = message.body as? [String: Any],
              let action = request["action"] as? String else {
            replyHandler(nil, "Ruta de cómputo no autorizada.")
            return
        }
        Task { @MainActor in
            let worker = Contribution.shared
            switch action {
            case "status":
                break
            case "refresh":
                await worker.refreshStats()
            case "enable":
                await worker.enable()
            case "disable":
                await worker.disable()
            case "run":
                worker.runFromPortal()
            case "limits":
                guard let hourly = request["hourly"] as? Int, (0...60).contains(hourly), let model = request["model"] as? Bool else {
                    replyHandler(nil, "Límite fuera de rango.")
                    return
                }
                worker.hourlyLimit = hourly
                await worker.setModelPermission(model)
            default:
                replyHandler(nil, "Acción no permitida.")
                return
            }
            replyHandler(worker.portalState(), nil)
        }
    }
}
