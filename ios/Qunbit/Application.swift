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

    func scene(_ scene: UIScene, willConnectTo session: UISceneSession, options: UIScene.ConnectionOptions) {
        guard let scene = scene as? UIWindowScene else { return }
        let window = UIWindow(windowScene: scene)
        window.rootViewController = UINavigationController(rootViewController: Terminal())
        self.window = window
        window.makeKeyAndVisible()
    }

    func sceneWillResignActive(_ scene: UIScene) {
        guard let window else { return }
        cover.backgroundColor = .systemBackground
        cover.frame = window.bounds
        cover.autoresizingMask = [.flexibleWidth, .flexibleHeight]
        window.addSubview(cover)
    }

    func sceneDidBecomeActive(_ scene: UIScene) {
        cover.removeFromSuperview()
        Task { await Contribution.shared.resume() }
    }
}

final class Terminal: UIViewController, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate {
    private let web: WKWebView = {
        let config = WKWebViewConfiguration()
        config.applicationNameForUserAgent = "QunbitIOS/80"
        config.websiteDataStore = .default()
        return WKWebView(frame: .zero, configuration: config)
    }()
    private let failure = UIButton(type: .system)
    private var observing: NSKeyValueObservation?
    private var exports: [ObjectIdentifier: URL] = [:]

    override func viewDidLoad() {
        super.viewDidLoad()
        title = "Qunbit"
        view.backgroundColor = .systemBackground
        web.navigationDelegate = self
        web.uiDelegate = self
        web.allowsBackForwardNavigationGestures = true
        web.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(web)
        failure.setTitle("No se pudo abrir Qunbit. Reintentar", for: .normal)
        failure.isHidden = true
        failure.addTarget(self, action: #selector(reloadMember), for: .touchUpInside)
        failure.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(failure)
        NSLayoutConstraint.activate([
            web.leadingAnchor.constraint(equalTo: view.leadingAnchor), web.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            web.topAnchor.constraint(equalTo: view.safeAreaLayoutGuide.topAnchor), web.bottomAnchor.constraint(equalTo: view.bottomAnchor),
            failure.centerXAnchor.constraint(equalTo: view.centerXAnchor), failure.centerYAnchor.constraint(equalTo: view.centerYAnchor)
        ])
        let appearance = UINavigationBarAppearance()
        appearance.configureWithOpaqueBackground()
        appearance.backgroundColor = UIColor(red: 20.0/255, green: 45.0/255, blue: 34.0/255, alpha: 1)
        appearance.titleTextAttributes = [.foregroundColor: UIColor.white]
        navigationController?.navigationBar.standardAppearance = appearance
        navigationController?.navigationBar.scrollEdgeAppearance = appearance
        navigationController?.navigationBar.tintColor = .white
        let locations = UIMenu(children: [
            UIAction(title: "Mi cuenta", image: UIImage(systemName: "person")) { [weak self] _ in self?.reloadMember() },
            UIAction(title: "Acceso del administrador", image: UIImage(systemName: "lock")) { [weak self] _ in
                self?.web.load(URLRequest(url: URL(string: Portal.origin.absoluteString + "/#administrador")!))
            }
        ])
        let pages = UIBarButtonItem(image: UIImage(systemName: "ellipsis.circle"), menu: locations)
        pages.accessibilityLabel = "Secciones de Qunbit"
        navigationItem.rightBarButtonItems = [pages, UIBarButtonItem(title: "Cómputo", style: .plain, target: self, action: #selector(settings))]
        navigationItem.leftBarButtonItem = UIBarButtonItem(title: "Atrás", style: .plain, target: self, action: #selector(back))
        observing = web.observe(\.canGoBack, options: [.initial, .new]) { [weak self] web, _ in
            self?.navigationItem.leftBarButtonItem?.isEnabled = web.canGoBack
        }
        reloadMember()
    }

    @objc private func back() { if web.canGoBack { web.goBack() } }
    @objc private func reloadMember() {
        failure.isHidden = true
        web.isHidden = false
        web.load(URLRequest(url: Portal.member))
    }
    @objc private func settings() {
        guard presentedViewController == nil else { return }
        present(UINavigationController(rootViewController: ContributionSettings()), animated: true)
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
        // The member portal's main compute link opens the actual native worker.
        // Leave the administrator's authenticated aggregate report on the portal.
        if Portal.contains(url), url.path == "/aportacion.html", url.fragment != "panel",
           navigationAction.sourceFrame.isMainFrame,
           navigationAction.navigationType == .linkActivated {
            decisionHandler(.cancel)
            settings()
            return
        }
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
