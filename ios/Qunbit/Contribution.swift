import UIKit
import BackgroundTasks

private struct Enrollment: Decodable { let enrolled: Bool }
private struct Revocation: Decodable { let revoked: Bool }
private struct Receipt: Decodable { let accepted: Bool }
private struct Claim: Decodable { let job: Job? }
struct ContributionStats: Decodable {
    struct Count: Decodable {
        let tasks, numerical_tasks, returns, forecasts: Int
        var label: String { "\(numerical_tasks) cálculos · \(returns) rendimientos · \(forecasts) pronósticos" }
    }
    let as_of: Double
    let mine: Count?
    let global_total: Count
}
private struct Job: Decodable {
    struct Payload: Decodable { let returns_bp: [Int32] }
    let kind: String
    let id, token: String
    let expires: Double
    let payload: Payload

    func summary(now: Date) throws -> [String: Int32] {
        guard expires.isFinite, expires > now.timeIntervalSince1970 else { throw ClientError.expired }
        func hex(_ value: String, _ length: Int) -> Bool {
            value.utf8.count == length && value.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
        }
        guard kind == "public_return_summary_v1", hex(id, 32), hex(token, 64) else { throw ClientError.response }
        var result = QunbitSummary()
        guard payload.returns_bp.withUnsafeBufferPointer({ QunbitSummarize($0.baseAddress, $0.count, &result) }) else {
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

    func refreshStats() async {
        guard !readingStats else { return }
        guard let item = try? DeviceVault.read(), item.phase == .active else {
            stats = nil
            statsUnavailable = false
            notify()
            return
        }
        let captured = generation
        readingStats = true
        defer { readingStats = false; notify() }
        do {
            let value = try await ContributionAPI.post("stats", ["credential":item.credential], as:ContributionStats.self)
            guard captured == generation else { return }
            stats = value; statsUnavailable = false
        } catch {
            if captured == generation { stats = nil; statsUnavailable = true }
        }
    }
    private(set) var configuring = false
    private(set) var working = false
    private var generation = 0
    private var work: Task<Void, Never>?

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
            if item.phase == .active { return }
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
                "credential": item.credential, "consent": true, "family": family, "cores": bucket
            ], cookie: cookie, as: Enrollment.self)
            guard reply.enrolled else { throw ClientError.response }
            item.phase = .active
            try DeviceVault.write(item)
            notify("Aportación activada en este dispositivo.")
            schedule()
            await refreshStats()
        } catch {
            notify(error.localizedDescription)
        }
    }

    func disable() async {
        guard !configuring else { return }
        configuring = true
        defer { configuring = false; notify() }
        generation += 1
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
    private func processOne() async throws {
        guard let item = try DeviceVault.read(), item.phase == .active else { throw CancellationError() }
        let captured = generation
        func check() throws {
            try Task.checkCancellation()
            guard generation == captured else { throw CancellationError() }
            guard powerPermits else { throw ClientError.unavailable }
        }
        try check()
        guard hourlyLimit > 0 else { return }
        let claim = try await ContributionAPI.post("claim", ["credential": item.credential,
            "limits": ["hourly": hourlyLimit, "model": false] as [String:Any]], as: Claim.self)
        try check()
        guard let job = claim.job else { notify("La plataforma no tiene tareas disponibles ahora."); return }
        let result = try job.summary(now: Date())
        try check()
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
