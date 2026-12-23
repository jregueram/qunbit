"""Member-only email confirmation and password recovery; never opens an owner session."""
from email.message import EmailMessage
import hashlib
import logging
from pathlib import Path
import re
import secrets
import smtplib
import ssl
from urllib.parse import urlsplit

from backend.identity import Denied, email_address, password_hash

ROUTES=frozenset(("email/status","email/request","email/verify","password/request","password/reset"))
PUBLIC=frozenset(("email/verify","password/request","password/reset"))
LOG=logging.getLogger(__name__)
TOKEN=re.compile(r"[A-Za-z0-9_-]{43}",re.ASCII)
TTL=900


def digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def available(settings):
    return bool(settings.smtp_host and settings.smtp_sender)


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS member_email_status(
        investor INTEGER PRIMARY KEY REFERENCES investors(id),verified REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS member_email_tokens(
        handle TEXT PRIMARY KEY,investor INTEGER NOT NULL REFERENCES investors(id),
        purpose TEXT NOT NULL CHECK(purpose IN ('verify','reset')),expires REAL NOT NULL,
        UNIQUE(investor,purpose))""")


def send_link(settings,email,purpose,token):
    origin=(Path(__file__).resolve().parents[1]/"config/public-origin.txt").read_text("ascii").strip()
    url=urlsplit(origin)
    if url.scheme!="https" or not url.hostname or url.username or url.password or url.path or url.query or url.fragment:
        raise ValueError("Invalid public account origin")
    letter=EmailMessage()
    letter["From"]=settings.smtp_sender
    letter["To"]=email
    letter["Subject"]="Qunbit: "+("verifica tu correo" if purpose=="verify" else "recupera tu contraseña")
    action="verificar" if purpose=="verify" else "recuperar"
    letter.set_content("Abre el enlace de Qunbit en los próximos 15 minutos. Si no lo solicitaste, ignora el mensaje.\n\n"
        +origin+"/mi-cuenta.html#"+action+"="+token)
    with smtplib.SMTP_SSL(settings.smtp_host,settings.smtp_port,timeout=4,context=ssl.create_default_context()) as server:
        if settings.smtp_user:server.login(settings.smtp_user,settings.smtp_password)
        server.send_message(letter)


def issue(community,settings,investor,email,purpose):
    now=community.clock();token=secrets.token_urlsafe(32);handle=digest(token)
    with community.db(True) as db:
        schema(db)
        db.execute("DELETE FROM member_email_tokens WHERE expires<=?",(now,))
        # Do not let retries replace a still-valid link and create an email flood.
        prior=db.execute("SELECT expires FROM member_email_tokens WHERE investor=? AND purpose=?",
            (investor,purpose)).fetchone()
        if prior and prior[0]>now:return
        db.execute("INSERT INTO member_email_tokens VALUES(?,?,?,?)",(handle,investor,purpose,now+TTL))
    try:
        send_link(settings,email,purpose,token)
    except (OSError,smtplib.SMTPException,ValueError) as exc:
        with community.db(True) as db:
            db.execute("DELETE FROM member_email_tokens WHERE handle=?",(handle,))
        LOG.warning("Member email delivery failed (%s)",type(exc).__name__)
        raise Denied(503,"El correo no se pudo enviar. Reintenta más tarde.") from exc


def consume(community,body,purpose):
    expected={"token"} if purpose=="verify" else {"token","password"}
    if set(body)!=expected or not isinstance(body.get("token"),str) or not TOKEN.fullmatch(body["token"]):
        raise Denied(400,"Enlace o campos no válidos.")
    if purpose=="reset":
        password=body["password"]
        if not isinstance(password,str) or not 12<=len(password)<=128:
            raise Denied(400,"Usa una contraseña de 12 a 128 caracteres.")
        salt=secrets.token_bytes(16);verifier=password_hash(password,salt)
    now=community.clock()
    with community.db(True) as db:
        schema(db)
        row=db.execute("""DELETE FROM member_email_tokens WHERE handle=? AND purpose=? AND expires>?
            RETURNING investor""",(digest(body["token"]),purpose,now)).fetchone()
        if row is None:raise Denied(403,"El enlace no es válido, ya se usó o ha caducado.")
        investor=row[0]
        db.execute("INSERT OR REPLACE INTO member_email_status VALUES(?,?)",(investor,now))
        if purpose=="reset":
            db.execute("UPDATE investors SET salt=?,verifier=? WHERE id=?",(salt,verifier,investor))
            db.execute("DELETE FROM sessions WHERE investor=?",(investor,))
            db.execute("DELETE FROM member_email_tokens WHERE investor=?",(investor,))
    return {"verified":True} if purpose=="verify" else {"reset":True}


def dispatch(app,req,body,route,token):
    community=app.community
    if route=="email/status" and req.method=="GET":
        user=community.user(token)
        with community.db(True) as db:
            schema(db)
            verified=bool(db.execute("SELECT 1 FROM member_email_status WHERE investor=?",(user["id"],)).fetchone())
        return app.json(dict(role="member",verified=verified,email_delivery_available=available(app.settings)))
    if req.method!="POST":raise Denied(404,"Recurso de cuenta desconocido.")
    app.budget.take("member-auth/"+route,30)
    if route in ("email/verify","password/reset"):
        return app.json(consume(community,body,"verify" if route=="email/verify" else "reset"))
    if route=="email/request":
        user=community.user(token)
        if body:raise Denied(400,"Campos de cuenta no válidos.")
        if not available(app.settings):raise Denied(503,"El envío de correo todavía no está configurado.")
        app.budget.take("member-verify/"+str(user["id"]),2)
        with community.db() as db:
            email=db.execute("SELECT email FROM investors WHERE id=?",(user["id"],)).fetchone()[0]
        issue(community,app.settings,user["id"],email,"verify")
        return app.json({"requested":True})
    if route=="password/request":
        if set(body)!={"email"}:raise Denied(400,"Introduce tu correo.")
        email=email_address(body["email"])
        if not available(app.settings):raise Denied(503,"La recuperación por correo todavía no está configurada.")
        app.budget.take("member-reset/"+digest(email),2)
        with community.db() as db:
            row=db.execute("SELECT id FROM investors WHERE email=?",(email,)).fetchone()
        if row:
            try:issue(community,app.settings,row[0],email,"reset")
            except Denied:pass
        # Identical response for existing and unknown addresses, including mail failures.
        return app.json({"requested":True,"message":"Si la cuenta existe y el correo está disponible, recibirás un enlace."})
    raise Denied(404,"Recurso de cuenta desconocido.")
