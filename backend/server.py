"""Servidor privado Qunbit. Una sola autoridad paper, independiente de las sesiones web."""

import argparse
from collections import deque
from contextlib import contextmanager
import json
from backend.owner_performance import PrivatePerformance
import mimetypes
import os
import signal
from pathlib import Path
import threading
import time
from urllib.parse import urlsplit
from waitress import create_server
from werkzeug.wrappers import Request, Response
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge

from backend.authority import exclusive
from backend.identity import Accounts, Denied, Settings, cookie_age, google_choice, remember_choice
from backend.markets import MarketUniverse
from backend.verdicts import PhysicalVerdicts
from backend import quantum_observer, quantum_supervisor
from engines.quantum import orchestration
from backend import belenos_decisions
from backend.community import Community, POST_BYTES
from agents.registry import Registry

AI_ENGINE_VERSION = "2026.12.23.41"
DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
ASSETS = {".html", ".css", ".js", ".svg", ".png", ".woff2", ".ico"}


def verified_android_release(directory):
    """The local publisher writes this receipt after verifying the public signed download."""
    path = Path(directory) / "verified-android-release.json"
    try:
        import re
        with path.open("rb") as receipt:
            entry = json.loads(receipt.read(1024))
        if (isinstance(entry, dict) and type(entry.get("versionCode")) is int
                and entry["versionCode"] > 0 and isinstance(entry.get("versionName"), str)
                and re.fullmatch(r"[0-9A-Za-z.+_-]{1,60}", entry["versionName"])
                and isinstance(entry.get("sha256"), str)
                and re.fullmatch(r"[a-f0-9]{64}", entry["sha256"])):
            return {"versionName":entry["versionName"],"versionCode":entry["versionCode"]}
    except (OSError, ValueError):
        pass
    return None


class Budget:
    def __init__(self):
        self.lock = threading.Lock()
        self.windows = {}
        self.next_cleanup = 0

    def take(self, key, limit):
        with self.lock:
            now = time.monotonic()
            if now >= self.next_cleanup:
                self.windows = {k: v for k, v in self.windows.items() if v and v[-1] > now - 60}
                self.next_cleanup = now + 60
            times = self.windows.setdefault(key, deque())
            while times and now - times[0] >= 60:
                times.popleft()
            if len(times) >= limit:
                raise Denied(429, "Demasiadas solicitudes. Reintenta en un minuto.")
            times.append(now)


def display_orders(orders):
    # The complete evidence stays in the export. Keep the 100 displayed receipts
    # within the relay envelope, including when all of them have a QPU verdict.
    for order in orders:
        if isinstance(order.get("quantum"),dict):
            order["quantum"].pop("committee",None)
        for contributor in (order.get("committee") or {}).get("contributors",[]):
            for key in ("source","at","data_at"):
                contributor.pop(key,None)
    return orders


class Application:
    def __init__(self, settings, accounts, engine, roles):
        self.settings = settings
        self.accounts = accounts
        self.community = Community(accounts.path.with_name("community.sqlite3"), engine.db)
        self.engine = engine
        self.owner_performance=PrivatePerformance(engine.directory,engine.clock)
        self.physical_verdicts=PhysicalVerdicts(engine.directory,clock=engine.clock)
        if not hasattr(engine,"universe"):
            native=getattr(engine,"native_runtime",None)
            engine.universe=MarketUniverse(accounts.path.parent,reserve_entry_fees=getattr(engine,"reserve_entry_fees",False),
                native_settlement=bool(native is not None and native.authority.operational))
        self.community.native_catalog=engine.universe
        self.roles = roles
        self._study_lock = threading.Lock()
        self._study_cache = {}
        self.budget = Budget()
        self.secure = settings.origin.startswith("https:")
        self.prefix = "__Host-qunbit-" if self.secure else "qunbit-"
        self.host = urlsplit(settings.origin).netloc

    def study_metrics(self, native):
        """Cache only expensive research aggregates, never the portfolio or live decisions."""
        with self._study_lock:
            stamp, data = self._study_cache.get(native, (0, None))
            if data is not None and 0 <= time.monotonic() - stamp < 30:
                return data
            from learning.hybrid_tournament_v93 import report
            from learning.native_feedback94 import public_status
            path = self.engine.directory
            data = dict(research_as_of=self.engine.clock(), hybrid_research=report(path),
                        native_learning=public_status(path))
            if native:
                from learning.securities_research98 import status
                data["securities_research"] = status(path)
            self._study_cache[native] = time.monotonic(), data
            return data

    def cookie(self, res, name, value, age):
        res.set_cookie(
            self.prefix + name,
            value,
            max_age=age,
            secure=self.secure,
            httponly=True,
            samesite="Lax",
            path="/",
        )

    def getcookie(self, req, name):
        return req.cookies.get(self.prefix + name, "")

    def json(self, data):
        return Response(
            json.dumps(data, ensure_ascii=False, allow_nan=False),
            content_type="application/json; charset=utf-8",
        )

    def redirect(self, location):
        return Response(status=303, headers={"Location": location})

    def static(self, path):
        name = path[1:] or "index.html"
        file = DASHBOARD / name
        if (
            not name
            or not all(c.isascii() and (c.isalnum() or c in ".-_") for c in name)
            or name.startswith(".")
            or file.suffix not in ASSETS
            or file.resolve().parent != DASHBOARD
            or not file.is_file()
        ):
            raise Denied(404, "Recurso desconocido")
        return Response(
            file.read_bytes(),
            content_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
        )

    def dispatch(self, req):
        if req.method == "GET" and req.path == "/healthz":
            return self.json({"status": "ok"})
        if req.environ.get("HTTP_HOST") != self.host:
            raise Denied(403, "Origen del servidor no vÃ¡lido")
        path = req.path
        method = req.method
        if method not in ("GET", "POST"):
            raise Denied(405, "MÃ©todo no admitido")
        if method == "POST":
            if req.headers.get("Origin") != self.settings.origin:
                raise Denied(403, "Origen no permitido")
            if req.mimetype != "application/json":
                raise Denied(415, "Se requiere JSON")
            limit = POST_BYTES if path == "/api/community/post" else 8192
            if req.content_length is None or not 1 <= req.content_length <= limit:
                raise Denied(413, "TamaÃ±o no permitido")
            body = req.get_json()
            if type(body) is not dict:
                raise Denied(400, "Objeto JSON requerido")
        else:
            body = {}
        if method == "GET" and path == "/auth/google/start":
            self.budget.take("google", 20)
            preference = req.args.get("remember")
            if preference not in (None, "0", "1"):
                raise Denied(400, "Preferencia de sesiÃ³n no vÃ¡lida")
            browser, url = self.accounts.begin(None if preference is None else preference == "1")
            res = self.redirect(url)
            self.cookie(res, "oidc", browser, 300)
            return res
        if method == "GET" and path == "/auth/google/callback":
            self.budget.take("callback", 30)
            browser = self.getcookie(req, "oidc")
            kind, token = self.accounts.finish(browser, req.args.get("state"), req.args.get("code"))
            res = self.redirect(
                self.settings.origin + ("/#registro" if kind == "signup" else "/")
            )
            self.cookie(res, "oidc", "", 0)
            self.cookie(res, kind, token, 300 if kind == "signup" else cookie_age(google_choice(browser)))
            return res
        if not path.startswith("/api/"):
            if method != "GET":
                raise Denied(404, "Recurso desconocido")
            return self.static(path)
        if path.startswith("/api/cluster/"):
            from backend.cluster_compute import dispatch
            return dispatch(self, req, body)
        if path.startswith("/api/contributions/"):
            from backend.volunteer_compute import dispatch
            return dispatch(self, req, body)
        if path.startswith("/api/community/"):
            return self.community.dispatch(self, req, body)
        if path == "/api/config" and method == "GET":
            owner = self.accounts.has_owner()
            return self.json(
                {
                    "version": "1.1.0-beta.1",  # wire compatibility with deployed desktop clients
                    "release_version": "2.0.0-beta.92",
                    "ai_engine_version": AI_ENGINE_VERSION,
                    "verified_android_release": verified_android_release(self.engine.directory),
                    "allocation_profile": "autonomous_paper" if getattr(self.engine, "autonomous_paper", False) else "legacy_paper",
                    "registration_available": self.settings.email_signup and not owner,
                    "owner_exists": owner,
                    "google_available": self.settings.configured
                    and (
                        owner or self.settings.local or bool(self.settings.owner_email)
                    ),
                    "service_pending": False,
                    "mode": "paper",
                    "origin": self.settings.origin,
                }
            )
        if method == "POST" and path in ("/api/register", "/api/login"):
            self.budget.take("accounts", 20)
            remember = remember_choice(body)
            if path == "/api/register":
                if set(body) == {"email", "password"}:
                    self.budget.take("signup", 8)
                    result = self.accounts.email_register(
                        body["email"], body["password"], remember=remember
                    )
                    if result is None:
                        res = self.json(
                            {
                                "verification_required": True,
                                "message": "Revisa tu correo y abre el enlace para elegir tu contraseÃ±a.",
                            }
                        )
                        res.status_code = 202
                        return res
                    _, token = result
                elif set(body) in (
                    {"password"},
                    {"password", "username"},
                    {"password", "verification_token"},
                ):
                    _, token = self.accounts.register(
                        body.get("verification_token", self.getcookie(req, "signup")),
                        body.get("username"),
                        body["password"],
                        remember=remember,
                    )
                else:
                    raise Denied(400, "Campos de alta no vÃ¡lidos")
            else:
                if set(body) not in ({"email", "password"}, {"username", "password"}):
                    raise Denied(400, "Introduce correo y contraseÃ±a")
                _, token = self.accounts.login(
                    body.get("email", body.get("username")), body["password"], remember=remember
                )
            res = self.json(self.accounts.who(token))
            self.cookie(res, "session", token, cookie_age(remember))
            self.cookie(res, "signup", "", 0)
            return res
        token = self.getcookie(req, "session")
        account = self.accounts.who(token)
        if not (
            path == "/api/control" and method == "POST" and body == {"action": "halt"}
        ):
            self.budget.take("panel", 480)
        if path == "/api/personal-finance" and method in ("GET", "POST"):
            from backend.personal_api import serve
            from backend.personal_finance import FinanceError
            try:
                return self.json(serve(self.engine.directory, account["username"], method, req.args, body))
            except FinanceError as exc:
                raise Denied(400, str(exc)) from exc
        if path == "/api/codex-cycle":
            from backend import codex_monitor
            if method == "GET":
                return self.json(codex_monitor.panel())
            if method == "POST":
                self.budget.take("codex-controls",12)
                return self.json(codex_monitor.control(body))
        if path == "/api/qwen":
            if method=="POST" and body.get("action")=="research_route":
                from engines.quantum.expansion_dispatch import control
                if set(body)!={"action","route","enabled"} or not isinstance(body.get("route"),str):
                    raise Denied(400,"Control de destino inválido")
                try:control(self.engine.directory,body["route"],body["enabled"])
                except ValueError as exc:raise Denied(400,str(exc)) from exc
                return self.json({"route":body["route"],"enabled":body["enabled"]})
            from backend import qwen_panel
            if method == "GET":
                return self.json(qwen_panel.status(self.engine.directory,account["username"]))
            if method == "POST" and body.get("action") in ("role_skills", "installed_skills", "inspect_role_skill", "run_role_skill", "role_skill_receipt"):
                from agents.role_skills import api
                if body["action"] == "run_role_skill":
                    self.budget.take("openclaw-role-info", 4)
                return self.json(api(self.engine.directory, body, account["username"]))
            if method == "POST" and body.get("action") == "device_version_report":
                from backend.android_versions import receive
                receipt = receive(self.engine.directory, account["username"], body, self.engine.clock())
                return self.json({**receipt, "ai_engine_version": AI_ENGINE_VERSION})
            if method == "POST" and body == {"action": "device_versions"}:
                from backend.android_versions import reports
                return self.json({"devices": reports(self.engine.directory, account["username"]),
                                  "ai_engine_version": AI_ENGINE_VERSION})
            if method == "POST" and body=={"action":"compute_share"}:
                from backend.qwen_peer import compute_share
                from backend.cooperative_compute import latest
                report = compute_share(self.engine.directory, account["username"], self.engine.clock())
                report["general"] = latest(self.engine.directory)
                from backend.history_pool132 import latest as latest_history
                report["history_comparison"] = latest_history(self.engine.directory)
                from backend.market_comparisons import report as comparison_report
                report["market_comparisons"] = comparison_report(self.engine.directory,self.engine.clock())
                from backend.compute_team import snapshot
                report["team_capacity"] = snapshot(self.engine.directory,account["username"],report,report["as_of"])
                return self.json(report)
            if method == "POST" and body.get("action")=="peer_task_general":
                from backend.qwen_peer import request as peer_request
                from backend.cooperative_compute import claim_android
                from backend.mobile_capacity import normalize
                request_body=dict(body,action="peer_task")
                history=request_body.pop("history_v1",False) is True
                response = peer_request(self.engine.directory, account["username"],
                                        request_body, self.engine.clock(), public_only=True)
                if response.get("task") is None:
                    profile=normalize(body.get("capacity"))
                    if history:profile=dict(profile or {},history_v1=True)
                    response["general"] = claim_android(self.engine.directory, account["username"], body["device_id"],profile)
                return self.json(response)
            if method == "POST" and body.get("action") == "general_task":
                from backend.cooperative_compute import claim_android
                from backend.mobile_capacity import normalize
                if set(body)-{"capacity"} != {"action", "device_id"}:
                    raise Denied(400, "Solicitud de cálculo incompleta.")
                job = claim_android(self.engine.directory, account["username"], body["device_id"],normalize(body.get("capacity")))
                return self.json({"general": job})
            if method == "POST" and body.get("action")=="general_result":
                from backend.cooperative_compute import accept_android
                return self.json(accept_android(self.engine.directory, account["username"], body))
            if method == "POST" and body.get("action") in ("peer_task","peer_vote","peer_render","peer_observation"):
                from backend.qwen_peer import request as peer_request
                return self.json(peer_request(self.engine.directory,account["username"],body,self.engine.clock(),public_only=True))
            if method == "POST" and body.get("action")=="activity":
                from backend.qwen_activity import activity
                return self.json(activity(self.engine.directory,body))
            if method == "POST" and body.get("action")=="history":
                from backend.qwen_history import page
                return self.json(page(self.engine.directory,body))
            if method == "POST" and body=={"action":"publish_validated"}:
                self.budget.take("qwen-release",2)
                return self.json(qwen_panel.request_release())
            if method == "POST" and body.get("action")=="device_turn" and set(body) in ({"action","id","question","answer"},{"action","id","question","answer","model"}):
                from backend.qwen_conversation import ingest
                self.budget.take("qwen-chat",12)
                from backend.native_activity98 import factual_question
                if isinstance(body["question"], str) and factual_question(body["question"]):
                    return self.json(qwen_panel.ask(self.engine.directory, account["username"],
                                                    body["question"], body["id"]))
                ingest(self.engine.directory,account["username"],body["question"],body["id"],answer=body["answer"],model=body.get("model"))
                return self.json({"accepted":True,"id":body["id"]})
            if method == "POST" and set(body) in ({"question"},{"question","id"}):
                self.budget.take("qwen-chat",12)
                return self.json(qwen_panel.ask(self.engine.directory,account["username"],body["question"],body.get("id")))
        if method == "POST" and path == "/api/export/json":
            from backend.private_exports import request
            if set(body)=={"kind"}:
                self.budget.take("export-init",12)
            return self.json(request(self.engine,account,body,DASHBOARD.parent))
        if method == "GET":
            if path == "/api/committee/opportunities":
                worker = getattr(self.engine, "universe_strategy", None)
                return self.json({"markets": worker.recent_committees() if worker else []})
            if path == "/api/learning/evidence":
                from backend.learning_evidence import report
                result=report(self.engine.directory, self.engine.clock())
                worker=getattr(self.engine,"continuous_learning",None)
                result["optimizer"]["worker"]=worker.status() if worker else {"state":"stopped","checked":None}
                return self.json(result)
            if path == "/api/quantum/orchestration":
                from backend.quantum_dashboard import enrich
                report = orchestration.snapshot(
                    self.engine.directory, observer=quantum_observer.summary(self.engine.directory),
                    physical=getattr(self.roles, "physical", None), now=self.engine.clock(), root=DASHBOARD.parent)
                return self.json(enrich(report, self.engine.directory))
            if path == "/api/me":
                return self.json(account)
            if path == "/api/markets":
                args=req.args
                try:
                    import re
                    if set(args)-{"page","q","category","status","view"} or any(len(args.getlist(k))!=1 for k in args):
                        raise ValueError
                    raw=args.get("q","")
                    pg=args.get("page","1")
                    category,status=args.get("category","all"),args.get("status","all")
                    if not re.fullmatch(r"[1-9][0-9]{0,3}",pg) or not re.fullmatch(r"(?:[a-f0-9]{2}){0,96}",raw) or not all(re.fullmatch(r"[a-z_]{1,32}",v) for v in (category,status)):
                        raise ValueError
                    term=bytes.fromhex(raw).decode("utf-8")
                    view=args.get("view","assets")
                    if view not in ("assets","products"):raise ValueError
                except (ValueError,UnicodeError):
                    raise Denied(400,"BÃºsqueda de mercados no vÃ¡lida")
                return self.json(self.engine.universe.query(page=int(pg),text=term,category=category,status=status,view=view))
            if path == "/api/news":
                return self.json(self.roles.news_panel())
            if path.startswith("/api/news/photo/"):
                try:
                    found=self.roles.news_photo(path.removeprefix("/api/news/photo/"))
                except (OSError,ValueError):
                    raise Denied(502,"La fuente no ha entregado la foto")
                if found is None:raise Denied(404,"Foto desconocida")
                return Response(found[1],content_type=found[0],headers={"Cache-Control":"private, max-age=900"})
            if path == "/api/state":
                from backend.qwen_panel import decision_revision
                from backend.qwen_conversation import revision as chat_revision
                state=self.engine.state()
                from backend.currency_reference import portfolio_reference,display_reference
                if "native_portfolio" not in state:
                    state["currency_reference"]=portfolio_reference(state,self.engine.universe,self.engine.clock())
                    state["display_reference"]=display_reference(state["currency_reference"])
                from backend.paper_display import projection
                state["display_portfolio"]=projection(state,state.get("currency_reference",{}))
                display_orders(state["orders"])
                state.update(self.study_metrics("native_portfolio" in state))
                if "native_portfolio" in state:
                    from learning.intraday_report import public as intraday_public
                    state["intraday_study"]=intraday_public(self.engine.directory,self.engine.clock())
                strategy = getattr(self.engine, "diversified", None)
                return self.json({**state,"qwen_decision_revision":decision_revision(self.engine.directory),"qwen_chat_revision":chat_revision(self.engine.directory,account["username"]),"market_universe":self.engine.universe.summary(),"physical_verdicts":self.physical_verdicts.get(),
                                  "quantum_observer":quantum_observer.summary(self.engine.directory),
                                  "belenos_decisions":belenos_decisions.summary(self.engine.directory,self.engine.clock()),
                                  "provider_qpu_decisions":{provider:belenos_decisions.summary(self.engine.directory,self.engine.clock(),provider)
                                                            for provider in ("IQM Resonance","Open Quantum","Quafu-SQC")},
                                  "diversified_study":dict(strategy.status) if strategy else None})
            if path == "/api/hybrid/capabilities":
                from backend.hybrid_catalogue import catalogue
                return self.json(catalogue())
            if path == "/api/stats":
                result=self.engine.stats()
                if result.get("reference")!="USD":result["owner_performance"]=self.owner_performance.get()
                return self.json(result)
            readers = {
                "/api/agents": self.roles.list,
                "/api/orders": lambda: display_orders(self.engine.orders()),
                "/api/watch": self.engine.watched,
            }
            if path in readers:
                return self.json(readers[path]())
        if method == "POST":
            if path in ("/api/market-order/preview", "/api/market-order/execute"):
                execute=path.endswith("/execute")
                fields={"market_key","side","quantity"} | ({"request_id","quote_id"} if execute else set())
                if set(body)!=fields:
                    raise Denied(400,"Campos de orden manual no vÃ¡lidos")
                self.budget.take("operaciones-manuales",60)
                handler=self.engine.market_orders.execute if execute else self.engine.market_orders.preview
                return self.json(handler(**body))
            if path == "/api/logout" and not body:
                self.accounts.logout(token)
                res = self.json({"logged_out": True})
                self.cookie(res, "session", "", 0)
                return res
            if path == "/api/control" and set(body) == {"action"}:
                if body["action"] == "halt":
                    self.engine.halt()
                elif body["action"] == "resume":
                    self.engine.resume()
                else:
                    raise Denied(400, "AcciÃ³n no admitida")
                return self.json(self.engine.state())
            if path == "/api/paper-fund" and set(body) == {
                "asset",
                "quantity",
                "request_id",
            }:
                return self.json(self.engine.fund(**body))
            if path == "/api/watch" and set(body) == {"asset", "address"}:
                return self.json(self.engine.watch(**body))
            if path == "/api/watch/refresh" and set(body) == {"asset", "address"}:
                return self.json(self.engine.refresh_watch(**body))
        raise Denied(404, "Recurso desconocido")

    @Request.application
    def __call__(self, req):
        try:
            res = self.dispatch(req)
        except Denied as exc:
            res = self.json({"error": exc.reason})
            res.status_code = exc.status
        except BadRequest, ValueError, TypeError, RequestEntityTooLarge:
            res = self.json({"error": "Datos no vÃ¡lidos"})
            res.status_code = 400
        except Exception as exc:
            from backend.local_diagnostics import location
            print("Fallo de servicio:", location(exc), flush=True)
            res = self.json({"error": "No se pudo completar la solicitud"})
            res.status_code = 500
        res.headers.setdefault("Cache-Control","no-store")
        res.headers.update(
            {
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
                "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
            }
        )
        if self.secure:
            res.headers["Strict-Transport-Security"] = "max-age=31536000"
        return res


@contextmanager
def runtime(directory, port, *, host="127.0.0.1", autonomous_paper=False):
    from paper_trading.v2_engine import Engine

    if (
        os.getenv("INVEST_MODE", "paper") != "paper"
        or os.getenv("QUNBIT_MODE", "paper") != "paper"
    ):
        raise ValueError("Solo se admite el modo paper")
    settings = Settings.load(port)
    with exclusive(directory):
        roles = Registry(directory / "agents.sqlite3")
        engine = Engine(directory, roles, autonomous_paper=autonomous_paper)
        engine.cost_guard = True
        engine.reserve_entry_fees = True
        app = Application(
            settings, Accounts(directory / "identity.sqlite3", settings), engine, roles
        )
        server = create_server(
            app,
            host=host,
            port=port,
            threads=6,
            connection_limit=64,
            channel_timeout=20,
            max_request_body_size=POST_BYTES,
            max_request_header_size=12288,
            clear_untrusted_proxy_headers=True,
            expose_tracebacks=False,
            ident="Qunbit",
        )
        from backend.monitor import start_monitor
        from paper_trading.export_orders import TradeExporter
        authority = DASHBOARD.parent / "data" / "qunbit-v02"
        export_dir = DASHBOARD.parent if directory.resolve()==authority.resolve() else directory
        exporter = TradeExporter(engine,export_dir/"operaciones_qunbit.json")
        monitor=None
        observer=None
        continuous=None
        public_compute=None
        quant_research=None
        compute_lab=None
        confirm33=None
        issuer34=None
        swing35=None
        station_observer=None
        comparison_worker=None
        public_reader=None
        hybrid_research=None
        securities_research=None
        broker_sessions=None
        alpaca_research=None
        try:
            from backend.cross_assets import snapshot as cross_snapshot
            from paper_trading.universe_strategy import UniverseStrategy
            from paper_trading.diversified_forward import DiversifiedForward
            engine.diversified = DiversifiedForward(directory, roles.physical)
            engine.diversified.start()
            engine.universe_strategy=UniverseStrategy(engine)
            engine.universe.cross=cross_snapshot
            engine.universe.start()
            if autonomous_paper:
                from backend.market_comparisons import Worker as ComparisonWorker
                comparison_worker=ComparisonWorker(directory,engine.universe)
                comparison_worker.start()
            roles.enable_public_sources()
            if autonomous_paper and directory.resolve()==authority.resolve() and engine.native_runtime is not None:
                from learning.hybrid_tournament_v93 import Worker as HybridResearchWorker
                hybrid_research=HybridResearchWorker(directory,engine=engine)
                engine.hybrid_research=hybrid_research
                hybrid_research.start()
                from learning.securities_research98 import Worker as SecuritiesResearchWorker
                securities_research=SecuritiesResearchWorker(directory)
                securities_research.start()
                from backend.alpaca_paper99 import Worker as AlpacaResearchWorker
                alpaca_research=AlpacaResearchWorker(directory)
                alpaca_research.start()
                from backend.paper_brokers112 import Worker as BrokerSessions
                broker_sessions=BrokerSessions(directory)
                broker_sessions.start()
            engine.start()
            if engine.native_runtime is None:
                engine.market_orders.start()
                engine.universe_strategy.start()
            from paper_trading.weekly_forward import WeeklyForward
            engine.weekly_forward = WeeklyForward(directory)
            engine.weekly_forward.start()
            exporter.start()
            monitor=None
            observer=quantum_supervisor.start(directory)
            from learning.public_disclosures import DiscoveryWorker
            public_reader = DiscoveryWorker(directory / "public-learning.sqlite3")
            public_reader.start()
            if autonomous_paper and Path(directory).resolve()==(DASHBOARD.parent/"data/qunbit-v02").resolve():
                from learning.continuous import ContinuousLearning
                continuous=ContinuousLearning(directory)
                engine.continuous_learning=continuous
                continuous.start()
                from backend.cooperative_compute import Worker
                public_compute=Worker(directory)
                public_compute.start()
                from backend.quant_research import Worker as QuantResearchWorker
                quant_research=QuantResearchWorker(directory)
                quant_research.start()
                from backend.compute_lab import Worker as ComputeLab
                compute_lab=ComputeLab(directory)
                compute_lab.start()
                from backend.station import Worker as StationObserver
                station_observer=StationObserver(directory)
                station_observer.start()
                from learning.confirm33 import Worker as ConfirmationWorker
                confirm33=ConfirmationWorker(directory,engine.universe)
                confirm33.start()
                from learning.issuer_watch34 import Worker as IssuerObserver
                issuer34=IssuerObserver(directory,roles)
                issuer34.start()
                from learning.swing_watch35 import Worker as SwingObserver
                swing35=SwingObserver(directory,engine.universe)
                swing35.start()
            yield server, app
        finally:
            if comparison_worker is not None:comparison_worker.close()
            if swing35 is not None:swing35.close()
            if issuer34 is not None:issuer34.close()
            if confirm33 is not None:confirm33.close()
            if station_observer is not None:station_observer.close()
            if public_compute is not None:public_compute.close()
            if compute_lab is not None:compute_lab.close()
            if quant_research is not None:quant_research.close()
            if continuous is not None:continuous.close()
            if public_reader is not None:
                public_reader.close()
            quantum_supervisor.stop(observer)
            if hasattr(engine,"diversified"):engine.diversified.close()
            if hasattr(engine,"weekly_forward"):engine.weekly_forward.close()
            if monitor is not None:monitor.close()
            if hasattr(engine,"universe_strategy"):engine.universe_strategy.close()
            engine.market_orders.close()
            engine.universe.close()
            server.close()
            server.task_dispatcher.shutdown()
            engine.close()
            if hybrid_research is not None:hybrid_research.close()
            if securities_research is not None:securities_research.close()
            if broker_sessions is not None:broker_sessions.close()
            if alpaca_research is not None:alpaca_research.close()
            exporter.close()
            roles.close()


def serve(server):
    def stop(signum, frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, previous)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data/qunbit-v02"))
    parser.add_argument("--port", type=int, default=8765)
    profile = parser.add_mutually_exclusive_group()
    profile.add_argument("--legacy-paper", action="store_false", dest="autonomous_paper", help="Usar el perfil paper anterior.")
    profile.add_argument("--autonomous-paper", action="store_true", help="Asignar capital con el motor hÃ­brido en esta cartera paper.")
    parser.set_defaults(autonomous_paper=True)
    args = parser.parse_args()

    with runtime(args.data, args.port, autonomous_paper=args.autonomous_paper) as (server, app):
        print(f"Qunbit V1.1 beta | automÃ¡tico paper | {app.settings.origin}", flush=True)
        serve(server)


if __name__ == "__main__":
    main()

