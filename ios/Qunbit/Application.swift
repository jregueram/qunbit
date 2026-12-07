import UIKit
import WebKit

@main
final class AppDelegate: UIResponder, UIApplicationDelegate {
    func application(_ application: UIApplication, didFinishLaunchingWithOptions options: [UIApplication.LaunchOptionsKey: Any]?) -> Bool {
        Contribution.shared.register()
        return true
    }

    func application(_ application: UIApplication, configurationForConnecting session: UISceneSession,
                     options: UIScene.ConnectionOptions) -> UISceneConfiguration {
        let config = UISceneConfiguration(name: "Qunbit", sessionRole: session.role)
        config.delegateClass = SceneDelegate.self
        return config
    }
}

final class SceneDelegate: UIResponder, UIWindowSceneDelegate {
    var window: UIWindow?
    private let cover = UIView()
    private var foregroundLoop: Task<Void, Never>?

    func scene(_ scene: UIScene, willConnectTo session: UISceneSession, options: UIScene.ConnectionOptions) {
        guard let scene = scene as? UIWindowScene else { return }
        let window = UIWindow(windowScene: scene)
        window.rootViewController = Portal.origin == nil ? PortalSetup() : Terminal()
        self.window = window
        window.makeKeyAndVisible()
    }

    func sceneWillResignActive(_ scene: UIScene) {
        foregroundLoop?.cancel()
        foregroundLoop = nil
        guard let window else { return }
        cover.backgroundColor = Terminal.ink
        cover.frame = window.bounds
        cover.autoresizingMask = [.flexibleWidth, .flexibleHeight]
        window.addSubview(cover)
    }

    func sceneDidBecomeActive(_ scene: UIScene) {
        cover.removeFromSuperview()
        foregroundLoop?.cancel()
        foregroundLoop = Task { @MainActor in
            await Contribution.shared.resume()
            while !Task.isCancelled {
                do { try await Task.sleep(nanoseconds: 60_000_000_000) }
                catch { break }
                guard UIApplication.shared.applicationState == .active,
                      !Task.isCancelled else { break }
                await Contribution.shared.foregroundTick()
            }
        }
    }

    func sceneDidDisconnect(_ scene: UIScene) {
        foregroundLoop?.cancel()
        foregroundLoop = nil
    }
}

// The private MagicDNS hostname is entered on the device, never compiled
// into the public source or discovered through an untrusted web page.
final class PortalSetup: UIViewController {
    private let field = UITextField()
    private let status = UILabel()
    private let button = UIButton(type: .system)
    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = Terminal.ink
        let heading = UILabel()
        heading.text = "Conectar Qunbit a tu servidor privado"
        heading.textColor = .white
        heading.font = .preferredFont(forTextStyle: .title2)
        heading.numberOfLines = 0
        let help = UILabel()
        help.text = "Conecta primero Tailscale. Introduce el origen HTTPS exacto de tu HP, sin ruta ni puerto. No se transferirán las credenciales de la instalación anterior."
        help.textColor = .white
        help.numberOfLines = 0
        field.placeholder = "https://equipo.red.ts.net"
        field.textContentType = .URL
        field.keyboardType = .URL
        field.autocapitalizationType = .none
        field.autocorrectionType = .no
        field.spellCheckingType = .no
        field.borderStyle = .roundedRect
        button.setTitle("Validar y fijar servidor", for: .normal)
        button.tintColor = .white
        button.addTarget(self, action: #selector(connect), for: .touchUpInside)
        status.textColor = .white
        status.numberOfLines = 0
        let stack = UIStackView(arrangedSubviews: [heading, help, field, button, status])
        stack.axis = .vertical
        stack.spacing = 16
        stack.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.leadingAnchor, constant: 24),
            stack.trailingAnchor.constraint(equalTo: view.safeAreaLayoutGuide.trailingAnchor, constant: -24),
            stack.topAnchor.constraint(equalTo: view.safeAreaLayoutGuide.topAnchor, constant: 32)
        ])
    }
    @objc private func connect() {
        guard let value = field.text, Portal.validatedOrigin(value) != nil else {
            status.text = "Introduce un origen HTTPS MagicDNS válido, sin barra final."
            return
        }
        view.endEditing(true)
        button.isEnabled = false
        field.isEnabled = false
        status.text = "Comprobando el servidor paper por TLS…"
        Task { @MainActor in
            defer { button.isEnabled = true; field.isEnabled = true }
            do {
                try await Portal.verifyAndPin(value)
                view.window?.rootViewController = Terminal()
            } catch {
                status.text = "No se pudo verificar el servidor. Revisa Tailscale y el origen exacto."
            }
        }
    }
}

final class Terminal: UIViewController, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate {
    static let ink = UIColor(red: 18.0/255, green: 37.0/255, blue: 30.0/255, alpha: 1)
    private let web: WKWebView = {
        let config = WKWebViewConfiguration()
        config.applicationNameForUserAgent = "QunbitIOS/87"
        config.websiteDataStore = .default()
        // The helper sees the shared DOM in an isolated content world; ordinary
        // portal scripts never gain access to the installation credential.
        if let host = Portal.origin?.host,
           let sourceURL = Bundle.main.url(forResource: "SharedPortal", withExtension: "js"),
           let template = try? String(contentsOf: sourceURL, encoding: .utf8) {
            let source = template.replacingOccurrences(of: "__QUNBIT_PINNED_HOST__", with: host)
            let controller = config.userContentController
            controller.addScriptMessageHandler(VolunteerPortalBridge(), contentWorld: .defaultClient, name: "qunbitCompute")
            controller.addUserScript(WKUserScript(source: source, injectionTime: .atDocumentEnd,
                forMainFrameOnly: true, in: .defaultClient))
        }
        let web = WKWebView(frame: .zero, configuration: config)
        web.isOpaque = false
        web.backgroundColor = Terminal.ink
        web.scrollView.backgroundColor = Terminal.ink
        web.scrollView.contentInsetAdjustmentBehavior = .never
        web.scrollView.keyboardDismissMode = .interactive
        return web
    }()
    private let failure = UIButton(type: .system)
    private var retryURL = Portal.entry
    override var preferredStatusBarStyle: UIStatusBarStyle { .lightContent }
    private var exports: [ObjectIdentifier: URL] = [:]

    override func viewDidLoad() {
        super.viewDidLoad()
        title = "Qunbit"
        view.backgroundColor = Terminal.ink
        web.navigationDelegate = self
        web.uiDelegate = self
        web.allowsBackForwardNavigationGestures = true
        web.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(web)
        failure.setTitle("Servidor inaccesible · Reconectar", for: .normal)
        failure.setTitleColor(.white, for: .normal)
        failure.isHidden = true
        failure.addTarget(self, action: #selector(retryPortal), for: .touchUpInside)
        failure.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(failure)
        NSLayoutConstraint.activate([
            web.leadingAnchor.constraint(equalTo: view.leadingAnchor), web.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            web.topAnchor.constraint(equalTo: view.safeAreaLayoutGuide.topAnchor), web.bottomAnchor.constraint(equalTo: view.bottomAnchor),
            failure.centerXAnchor.constraint(equalTo: view.centerXAnchor), failure.centerYAnchor.constraint(equalTo: view.centerYAnchor)
        ])
        retryPortal()
    }

    @objc private func retryPortal() {
        failure.isHidden = true
        web.isHidden = false
        guard let url = retryURL, Portal.contains(url) else { return }
        web.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData))
    }
    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        if let url = webView.url, Portal.contains(url) {
            retryURL = url
            failure.isHidden = true
            web.isHidden = false
        }
    }
    private func reportFailure(_ error: Error) {
        guard (error as NSError).code != NSURLErrorCancelled else { return }
        web.isHidden = true
        failure.isHidden = false
    }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) { reportFailure(error) }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { reportFailure(error) }
    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = navigationAction.request.url else { decisionHandler(.cancel); return }
        // All routes, including voluntary compute and the administrator's
        // report, remain in the canonical Android portal.
        if navigationAction.shouldPerformDownload && Portal.exportable(url) && navigationAction.sourceFrame.isMainFrame {
            decisionHandler(.download)
        } else if Portal.contains(url) {
            if navigationAction.targetFrame == nil { webView.load(navigationAction.request); decisionHandler(.cancel) }
            else { decisionHandler(.allow) }
        } else {
            decisionHandler(.cancel)
            if navigationAction.navigationType == .linkActivated && url.scheme == "https" && url.user == nil && url.password == nil {
                UIApplication.shared.open(url)
            }
        }
    }
    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        guard let url = response.response.url, Portal.contains(url) else { decisionHandler(.cancel); return }
        if response.isForMainFrame, let http = response.response as? HTTPURLResponse, http.statusCode >= 400 {
            reportFailure(ClientError.response)
            decisionHandler(.cancel)
        } else if !response.canShowMIMEType && response.isForMainFrame { decisionHandler(.download) }
        else { decisionHandler(.allow) }
    }
    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }
    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }
    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse, suggestedFilename: String,
                  completionHandler: @escaping (URL?) -> Void) {
        guard let url = response.url, Portal.exportable(url), response.expectedContentLength <= 16 * 1024 * 1024 else {
            completionHandler(nil); return
        }
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        let name = (suggestedFilename as NSString).lastPathComponent
        let safe = name.isEmpty || [".", ".."].contains(name) ? "Qunbit-export" : name
        do {
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false)
            let file = directory.appendingPathComponent(safe)
            exports[ObjectIdentifier(download)] = file
            completionHandler(file)
        } catch { completionHandler(nil) }
    }
    func download(_ download: WKDownload, willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
                  decisionHandler: @escaping (WKDownload.RedirectPolicy) -> Void) {
        decisionHandler(request.url.map(Portal.contains) == true ? .allow : .cancel)
    }
    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        if let file = exports.removeValue(forKey: ObjectIdentifier(download)) {
            try? FileManager.default.removeItem(at: file.deletingLastPathComponent())
        }
    }
    func downloadDidFinish(_ download: WKDownload) {
        guard let file = exports.removeValue(forKey: ObjectIdentifier(download)) else { return }
        let share = UIActivityViewController(activityItems: [file], applicationActivities: nil)
        share.popoverPresentationController?.sourceView = view
        share.popoverPresentationController?.sourceRect = CGRect(x: view.bounds.midX, y: view.bounds.midY, width: 1, height: 1)
        share.completionWithItemsHandler = { _, _, _, _ in try? FileManager.default.removeItem(at: file.deletingLastPathComponent()) }
        present(share, animated: true)
    }
    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping (Bool) -> Void) {
        guard frame.isMainFrame, frame.request.url.map(Portal.contains) == true, presentedViewController == nil else {
            completionHandler(false); return
        }
        let alert = UIAlertController(title: "Qunbit", message: String(message.prefix(1200)), preferredStyle: .alert)
        alert.addAction(UIAlertAction(title: "Cancelar", style: .cancel) { _ in completionHandler(false) })
        alert.addAction(UIAlertAction(title: "Aceptar", style: .default) { _ in completionHandler(true) })
        present(alert, animated: true)
    }
    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) { reportFailure(ClientError.response) }
}

final class ContributionSettings: UITableViewController {
    private let worker = Contribution.shared
    override func viewDidLoad() {
        super.viewDidLoad()
        title = "Cómputo compartido"
        tableView.rowHeight = UITableView.automaticDimension
        navigationItem.rightBarButtonItem = UIBarButtonItem(barButtonSystemItem: .done, target: self, action: #selector(close))
        NotificationCenter.default.addObserver(self, selector: #selector(refresh), name: .contributionChanged, object: nil)
        Task { await worker.refreshStats() }
    }
    @objc private func refresh() { tableView.reloadData() }
    @objc private func close() { dismiss(animated: true) }
    override func numberOfSections(in tableView: UITableView) -> Int { 2 }
    override func tableView(_ tableView: UITableView, numberOfRowsInSection section: Int) -> Int { section == 0 ? 2 : 3 }
    override func tableView(_ tableView: UITableView, titleForFooterInSection section: Int) -> String? {
        section == 0 ? (worker.message.isEmpty ? "La aportación es opcional." : worker.message) : nil
    }
    override func tableView(_ tableView: UITableView, cellForRowAt index: IndexPath) -> UITableViewCell {
        let cell = UITableViewCell(style: .default, reuseIdentifier: nil)
        var content = cell.defaultContentConfiguration()
        let item = try? DeviceVault.read()
        if index.section == 0 && index.row == 1 {
            content.text = "Gracias, cerebro de bolsillo"
            if let stats = worker.stats {
                content.secondaryText = "Tú (24 h): " + (stats.mine?.label ?? "Sin aportación activa") +
                    "\nRed global (24 h): " + stats.global_total.label
                if let mine = stats.mine, stats.global_total.tasks > 0 {
                    let share = Double(mine.tasks) / Double(stats.global_total.tasks) * 100
                    content.secondaryText! += String(format: "\n%.1f %% de las tareas públicas recibidas.", share)
                }
            } else {
                content.secondaryText = worker.statsUnavailable ? "Contadores sin conexión." : "Aportación opcional. Pulsa para consultar los recibos."
            }
            if let device = item?.device {
                content.secondaryText = (content.secondaryText ?? "") + "\nIdentificador de aportación: " + device
            }
            content.secondaryTextProperties.numberOfLines = 0
            cell.accessibilityTraits = .button
        } else if index.section == 0 {
            content.text = "Tu móvil, nuestro cerebro global"
            content.secondaryText = "Comparte voluntariamente cálculos de mercado públicos. Con Wi-Fi, carga externa y temperatura adecuada, iOS puede conceder tiempo de trabajo. El administrador solo verá la capacidad y los recibos de una instalación seudonimizada, no tus finanzas. Puedes detenerlo aquí incluso después de cerrar sesión."
            content.secondaryTextProperties.numberOfLines = 0
            cell.selectionStyle = .none
        } else {
            let active = item?.phase == .active
            if index.row == 0 {
                content.text = active ? "Dejar de compartir" : (item != nil ? "Confirmar la baja pendiente" : "Activar aportación")
                cell.isUserInteractionEnabled = !worker.configuring
            } else if index.row == 2 {
                content.text = "Máximo de tareas por hora: " + String(worker.hourlyLimit)
            } else {
                content.text = worker.working ? "Procesando…" : "Procesar una tarea ahora"
                cell.isUserInteractionEnabled = active && !worker.working && !worker.configuring
            }
            content.textProperties.color = cell.isUserInteractionEnabled ? view.tintColor : .secondaryLabel
            cell.accessibilityTraits = .button
        }
        cell.contentConfiguration = content
        return cell
    }
    override func tableView(_ tableView: UITableView, didSelectRowAt index: IndexPath) {
        tableView.deselectRow(at: index, animated: true)
        if index.section == 0 && index.row == 1 { Task { await worker.refreshStats() }; return }
        guard index.section == 1 else { return }
        if index.row == 2 {
            let dialog = UIAlertController(title:"Tareas por hora",message:"Elige el límite de este dispositivo.",preferredStyle:.alert)
            for n in [0,1,2,4,8,16,60] {
                dialog.addAction(UIAlertAction(title:String(n),style:.default){ _ in self.worker.hourlyLimit=n })
            }
            dialog.addAction(UIAlertAction(title:"Cancelar",style:.cancel))
            present(dialog,animated:true)
            return
        }
        if index.row == 1 { worker.runNow(); return }
        Task {
            if (try? DeviceVault.read()) != nil { await worker.disable() } else { await worker.enable() }
        }
    }
}
