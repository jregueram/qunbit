"""Read-only imagin account information for explicitly linked personal accounts."""
import base64
import hashlib
import json
import os
import re
import secrets
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

from backend.personal_finance import FinanceError, money, seal, unseal


def config_path():
    return Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share") / "Qunbit" / "enablebanking-ais.dpapi"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class EnableBanking:
    def __init__(self):
        if not config_path().is_file():
            raise FinanceError("Falta registrar la aplicación personal de Enable Banking en el HP.")
        config = unseal(config_path().read_bytes())
        if config.get("restricted_free_confirmed") is not True:
            raise FinanceError("Confirma el acceso gratuito restringido a cuentas propias en el HP.")
        self.app_id = config["app_id"]
        self.redirect = config["redirect_uri"]
        self.private_key = config["private_key"]

    def call(self, method, path, body=None):
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
        def encoded(data):
            return base64.urlsafe_b64encode(data).rstrip(b"=")
        def segment(data):
            return encoded(json.dumps(data,separators=(",",":")).encode())
        now = int(time.time())
        payload = segment(dict(typ="JWT",alg="RS256",kid=self.app_id))+b"."+segment(dict(
            iss="enablebanking.com",aud="api.enablebanking.com",iat=now,exp=now+120))
        key = serialization.load_pem_private_key(self.private_key.encode(), password=None)
        token = (payload+b"."+encoded(key.sign(payload,padding.PKCS1v15(),hashes.SHA256()))).decode()
        req = Request("https://api.enablebanking.com"+path,method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization":"Bearer "+token,"Content-Type":"application/json","Accept":"application/json"})
        try:
            with build_opener(NoRedirect()).open(req, timeout=5) as response:
                raw=response.read(512001)
                if len(raw)>512000:
                    raise FinanceError("El proveedor devolvió más datos de los previstos.")
                return json.loads(raw) if raw else {}
        except HTTPError as exc:
            if method == "DELETE" and exc.code in (404,410): return {}
            raise FinanceError(f"Enable Banking respondió con el estado {exc.code}.") from None
        except (URLError,TimeoutError,ValueError):
            raise FinanceError("No se pudo consultar Enable Banking. Inténtalo más tarde.") from None


def store(db):
    db.execute("""CREATE TABLE IF NOT EXISTS ais_private(
        owner TEXT, kind TEXT, payload BLOB NOT NULL, PRIMARY KEY(owner,kind))""")
    db.execute("""CREATE TABLE IF NOT EXISTS ais_balances(
        owner TEXT, account TEXT, day TEXT, payload BLOB NOT NULL, PRIMARY KEY(owner,account,day))""")


def private(db, owner, kind):
    row=db.execute("SELECT payload FROM ais_private WHERE owner=? AND kind=?",(owner,kind)).fetchone()
    return unseal(row[0]) if row else None


def put(db,owner,kind,value):
    db.execute("INSERT OR REPLACE INTO ais_private VALUES(?,?,?)",(owner,kind,seal(value)))


def bank_data(book,name,cutoff):
    owner=book.owner(name)
    with closing(book.db()) as db,db:
        store(db)
        session=private(db,owner,"session")
        rows=db.execute("""SELECT x.payload FROM ais_balances x JOIN
            (SELECT account,max(day) day FROM ais_balances WHERE owner=? AND day<=? GROUP BY account) latest
            USING(account,day) WHERE x.owner=? ORDER BY x.account""",(owner,cutoff,owner))
        accounts=[unseal(r[0]) for r in rows]
    return dict(configured=config_path().is_file(),linked=bool(session),
        valid_until=session["valid_until"] if session else None, accounts=accounts)


def bank_action(book,name,body,client=None):
    client=client or EnableBanking()
    owner=book.owner(name)
    action=body["action"]
    with closing(book.db()) as db,db:
        store(db)
        if action=="bank_start":
            if private(db,owner,"session"):
                raise FinanceError("Desvincula el consentimiento anterior antes de volver a autorizar.")
            app=client.call("GET","/application")
            if not (app.get("active") and app.get("environment")=="PRODUCTION" and
                    app.get("services")==["AIS"] and client.redirect in app.get("redirect_urls",[])):
                raise FinanceError("Falta activar en producción una aplicación exclusiva de consulta con el retorno registrado.")
            directory=client.call("GET","/aspsps?country=ES&service=AIS&psu_type=personal")
            bank=next((x for x in directory.get("aspsps",[]) if x.get("country")=="ES"
                and x.get("name","").casefold()=="imagin" and "personal" in x.get("psu_types",[])),None)
            if not bank: raise FinanceError("imagin no está disponible en el directorio actual para esta aplicación.")
            state=secrets.token_urlsafe(32)
            until=datetime.now(timezone.utc)+timedelta(seconds=min(int(bank["maximum_consent_validity"]),90*86400))
            result=client.call("POST","/auth",dict(access=dict(balances=True,transactions=False,
                transactions_extended_history=False, valid_until=until.isoformat()),
                aspsp=dict(name=bank["name"],country="ES"),state=state,psu_type="personal",redirect_url=client.redirect))
            url=result.get("url","")
            u=urlsplit(url)
            if u.scheme!="https" or u.netloc!="auth.enablebanking.com" or not u.path.startswith("/ais/"):
                raise FinanceError("El proveedor devolvió un enlace de autorización inesperado.")
            put(db,owner,"pending",dict(digest=hashlib.sha256(state.encode()).hexdigest(),expires=time.time()+900))
            return dict(url=url)
        if action=="bank_finish":
            state=body.get("state","");code=body.get("code","")
            if not isinstance(state,str) or not re.fullmatch(r"[a-zA-Z0-9_-]{43}",state) or not isinstance(code,str) or not 1<=len(code)<=1000:
                raise FinanceError("Retorno bancario no válido.")
            db.execute("BEGIN IMMEDIATE")
            pending=private(db,owner,"pending")
            if not pending or pending["expires"] < time.time() or not secrets.compare_digest(pending["digest"],hashlib.sha256(state.encode()).hexdigest()):
                raise FinanceError("El enlace ha caducado o pertenece a otra autorización.")
            put(db,owner,"finishing",pending)
            db.execute("DELETE FROM ais_private WHERE owner=? AND kind='pending'",(owner,))
            db.commit()
            result=client.call("POST","/sessions",dict(code=code))
            if result.get("aspsp",{}).get("country")!="ES" or result.get("aspsp",{}).get("name","").casefold()!="imagin" or result.get("psu_type")!="personal":
                raise FinanceError("El consentimiento recibido no corresponde a una cuenta personal de imagin.")
            access=result.get("access",{})
            if access.get("balances") is not True or access.get("transactions") or access.get("transactions_extended_history"):
                client.call("DELETE","/sessions/"+str(UUID(result["session_id"])))
                raise FinanceError("El banco devolvió permisos diferentes de la consulta de saldos.")
            accounts=[]
            for a in result.get("accounts",[]):
                identity=a.get("identification_hash")
                if not identity: raise FinanceError("El proveedor no entregó la referencia estable de la cuenta.")
                accounts.append(dict(uid=str(UUID(a["uid"])),key=hashlib.sha256(identity.encode()).hexdigest()))
            db.execute("BEGIN IMMEDIATE")
            if private(db,owner,"finishing") != pending or private(db,owner,"pending"):
                client.call("DELETE","/sessions/"+str(UUID(result["session_id"])))
                raise FinanceError("La autorización ha cambiado. Vuelve a enlazar la cuenta.")
            db.execute("DELETE FROM ais_private WHERE owner=? AND kind='finishing'",(owner,))
            put(db,owner,"session",dict(uid=str(UUID(result["session_id"])),accounts=accounts,valid_until=result["access"]["valid_until"]))
            return dict(ok=True)
        session=private(db,owner,"session")
        if not session: raise FinanceError("Autoriza primero la consulta de saldos en imagin.")
        if action=="bank_disconnect":
            client.call("DELETE","/sessions/"+session["uid"])
            db.execute("DELETE FROM ais_private WHERE owner=?",(owner,))
            return dict(ok=True)
        if action!="bank_sync":raise FinanceError("Acción bancaria desconocida.")
        if datetime.fromisoformat(session["valid_until"]) <= datetime.now(timezone.utc):
            raise FinanceError("Ha caducado el consentimiento. Desvincula la sesión y vuelve a autorizar.")
        stamp=datetime.now(timezone.utc)
        synced=[]
        for a in session["accounts"]:
            reply=client.call("GET","/accounts/"+a["uid"]+"/balances")
            booked=sorted((b for b in reply.get("balances",[]) if b.get("balance_type") in {"CLBD","ITBD"}),key=lambda b:(b.get("reference_date") or "",b["balance_type"]=="ITBD"),reverse=True)
            if not booked:raise FinanceError("imagin no devolvió un saldo contable fechado para la cuenta.")
            b=booked[0]; currency=b["balance_amount"]["currency"]
            balance=money(b["balance_amount"]["amount"],currency)
            valued=b.get("reference_date") or stamp.date().isoformat()
            if date.fromisoformat(valued)>stamp.date():raise FinanceError("El banco devolvió una fecha de valoración futura.")
            record=dict(id="ais-"+a["key"],kind="bank",currency=currency,name="imagin · "+a["key"][:6],
                balance=str(balance),date=valued,bank_reference_date=b.get("reference_date"),observed=stamp.isoformat(),balance_type=b["balance_type"],source="imagin_ais",read_only=True)
            synced.append(record)
        if not synced:raise FinanceError("No hay cuentas autorizadas para consultar.")
        db.execute("BEGIN IMMEDIATE")
        current=private(db,owner,"session")
        if not current or current["uid"]!=session["uid"]:raise FinanceError("El consentimiento ha cambiado. Repite la consulta.")
        for r in synced:
            db.execute("INSERT OR REPLACE INTO ais_balances VALUES(?,?,?,?)",(owner,r["id"],stamp.date().isoformat(),seal(r)))
        return dict(ok=True,count=len(synced))
