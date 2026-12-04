"""Cuenta privada por instalación, alta por correo y acceso Google opcional."""

from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import base64
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import smtplib
import ssl
from email.message import EmailMessage
import time
from urllib.parse import urlsplit, urlencode
import requests
from google.oauth2.id_token import verify_oauth2_token
from google.auth.transport.requests import Request as GoogleTransport
from google.auth.exceptions import GoogleAuthError


class Denied(Exception):
    def __init__(self, status, reason):
        self.status = status
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class Settings:
    origin: str
    client_id: str = ""
    client_secret: str = field(default="", repr=False)
    owner_email: str = field(default="", repr=False)
    smtp_host: str = ""
    smtp_sender: str = ""
    smtp_user: str = field(default="", repr=False)
    smtp_password: str = field(default="", repr=False)
    smtp_port: int = 465

    def __post_init__(self):
        url = urlsplit(self.origin)
        if (
            not url.hostname
            or url.username
            or url.password
            or url.path
            or url.query
            or url.fragment
            or not self.origin.isascii()
        ):
            raise ValueError("Origen inválido. Use esquema y host, sin ruta.")
        if url.scheme != "https" and not (
            url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1")
        ):
            raise ValueError("El acceso remoto requiere HTTPS")
        _ = url.port

    @property
    def configured(self):
        return bool(self.client_id and self.client_secret)

    @property
    def local(self):
        return urlsplit(self.origin).hostname in ("localhost", "127.0.0.1")

    @property
    def email_signup(self):
        return self.local or bool(
            self.owner_email and self.smtp_host and self.smtp_sender
        )

    @property
    def callback(self):
        return self.origin + "/auth/google/callback"

    @classmethod
    def load(cls, port):
        return cls(
            os.getenv("QUNBIT_PUBLIC_ORIGIN", f"http://127.0.0.1:{port}").rstrip("/"),
            os.getenv("QUNBIT_GOOGLE_CLIENT_ID", "").strip(),
            os.getenv("QUNBIT_GOOGLE_CLIENT_SECRET", ""),
            os.getenv("QUNBIT_OWNER_EMAIL", "").strip().casefold(),
            os.getenv("QUNBIT_SMTP_HOST", ""),
            os.getenv("QUNBIT_SMTP_FROM", ""),
            os.getenv("QUNBIT_SMTP_USER", ""),
            os.getenv("QUNBIT_SMTP_PASSWORD", ""),
            int(os.getenv("QUNBIT_SMTP_PORT", "465")),
        )


SESSION_SECONDS = 12 * 60 * 60
REMEMBER_SECONDS = 30 * 24 * 60 * 60


def remember_choice(body):
    if "remember" not in body:
        return None   # Preserve the original 12-hour cookie for older clients.
    choice = body.pop("remember")
    if type(choice) is not bool:
        raise Denied(400, "La opción de recordar sesión debe ser verdadera o falsa")
    return choice


def session_ttl(remember):
    return REMEMBER_SECONDS if remember is True else SESSION_SECONDS


def cookie_age(remember):
    return None if remember is False else session_ttl(remember)


def google_choice(browser):
    # This prefix is part of the unguessable browser nonce hashed in the flow.
    return True if browser.startswith("r.") else False if browser.startswith("s.") else None


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def encode(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def username(value):
    if not isinstance(value, str):
        return ""
    name = value.removeprefix("@").lower()
    return name if re.fullmatch(r"[a-z0-9][a-z0-9_]{2,31}", name, re.ASCII) else ""


def password_hash(password, salt):
    return hashlib.scrypt(
        password.encode(), salt=salt, n=32768, r=8, p=3, maxmem=64 * 1024 * 1024
    )


def email_address(value):
    email = value.strip().casefold() if isinstance(value, str) else ""
    if len(email) > 254 or not re.fullmatch(
        r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+", email, re.ASCII
    ):
        raise Denied(400, "Introduce una dirección de correo válida")
    return email


def send_verification(settings, email, token):
    letter = EmailMessage()
    letter["From"] = settings.smtp_sender
    letter["To"] = email
    letter["Subject"] = "Verifica tu correo para crear tu cuenta Qunbit"
    letter.set_content(
        "Para crear tu cuenta, abre este enlace y elige una contraseña en los próximos 15 minutos.\n\n"
        + settings.origin
        + "/#verificar="
        + token
        + "\n\nSi no solicitaste el alta, puedes ignorar el mensaje."
    )
    with smtplib.SMTP_SSL(
        settings.smtp_host,
        settings.smtp_port,
        timeout=8,
        context=ssl.create_default_context(),
    ) as server:
        if settings.smtp_user:
            server.login(settings.smtp_user, settings.smtp_password)
        server.send_message(letter)


def exchange_google(settings, code, verifier):
    """Solo endpoints oficiales, sin redirects y sin registrar códigos o tokens."""
    try:
        with requests.Session() as session:
            response = session.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "code": code,
                    "code_verifier": verifier,
                    "client_id": settings.client_id,
                    "client_secret": settings.client_secret,
                    "redirect_uri": settings.callback,
                    "grant_type": "authorization_code",
                },
                timeout=(3, 8),
                allow_redirects=False,
            )
            response.raise_for_status()
            token = response.json()["id_token"]

            def fetch_certs(*args, **kwargs):
                kwargs["timeout"] = 8
                return GoogleTransport(session=session)(*args, **kwargs)

            return verify_oauth2_token(token, fetch_certs, audience=settings.client_id)
    except (
        requests.RequestException,
        GoogleAuthError,
        ValueError,
        TypeError,
        KeyError,
    ) as exc:
        raise Denied(
            403, "Google no ha verificado esta identidad. Inicia el alta otra vez."
        ) from exc


class Accounts:
    def __init__(
        self, path, settings, exchange=exchange_google, mailer=send_verification
    ):
        self.path = path
        self.settings = settings
        self.exchange = exchange
        self.mailer = mailer
        with self.db() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS owner(singleton INTEGER PRIMARY KEY CHECK(singleton=1),subject TEXT UNIQUE NOT NULL,email TEXT UNIQUE NOT NULL,username TEXT UNIQUE NOT NULL,salt BLOB NOT NULL,verifier BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS flow(state TEXT PRIMARY KEY,browser TEXT NOT NULL,nonce TEXT NOT NULL,pkce TEXT NOT NULL,expires INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS grants(handle TEXT PRIMARY KEY,subject TEXT NOT NULL,email TEXT NOT NULL,expires INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS sessions(handle TEXT PRIMARY KEY,username TEXT NOT NULL,expires INTEGER NOT NULL);
            """)

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def begin(self, remember=None):
        cfg = self.settings
        if not cfg.configured:
            raise Denied(
                503, "El propietario debe configurar Google OAuth para este servidor."
            )
        state, browser, nonce, pkce = (secrets.token_urlsafe(32) for _ in range(4))
        if remember is not None:
            browser = ("r." if remember else "s.") + browser
        with self.db() as db:
            for table in ("flow", "grants", "sessions"):
                db.execute(f"DELETE FROM {table} WHERE expires<=?", (time.time(),))
            db.execute(
                "INSERT INTO flow VALUES(?,?,?,?,?)",
                (digest(state), digest(browser), nonce, pkce, time.time() + 300),
            )
        args = {
            "response_type": "code",
            "client_id": cfg.client_id,
            "redirect_uri": cfg.callback,
            "scope": "openid email",
            "state": state,
            "nonce": nonce,
            "code_challenge": encode(hashlib.sha256(pkce.encode()).digest()),
            "code_challenge_method": "S256",
            "prompt": "select_account",
        }
        return browser, "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(
            args
        )

    def has_owner(self):
        with self.db() as db:
            return bool(db.execute("SELECT 1 FROM owner LIMIT 1").fetchone())

    def finish(self, browser, state, code):
        if not all(
            isinstance(s, str) and 0 < len(s) <= 4096 for s in (browser, state, code)
        ):
            raise Denied(403, "Alta caducada o incompleta")
        with self.db() as db:
            row = db.execute(
                "DELETE FROM flow WHERE state=? AND browser=? AND expires>? RETURNING nonce,pkce",
                (digest(state), digest(browser), time.time()),
            ).fetchone()
        if row is None:
            raise Denied(403, "Alta caducada o incompleta")
        cfg = self.settings
        claims = self.exchange(cfg, code, row["pkce"])
        if (
            claims.get("iss")
            not in ("accounts.google.com", "https://accounts.google.com")
            or claims.get("aud") != cfg.client_id
            or claims.get("azp", cfg.client_id) != cfg.client_id
            or not isinstance(claims.get("sub"), str)
            or not (1 <= len(claims["sub"]) <= 255)
            or claims.get("email_verified") is not True
            or not isinstance(claims.get("email"), str)
            or claims.get("nonce") != row["nonce"]
        ):
            raise Denied(
                403, "Esta cuenta de Google no corresponde al propietario configurado"
            )
        # Para direcciones externas, Google puede no ser autoridad actual de ese buzón.
        if not (claims["email"].lower().endswith("@gmail.com") or claims.get("hd")):
            raise Denied(
                403, "Usa Gmail o una cuenta de Google Workspace con dominio verificado"
            )
        email = email_address(claims["email"])
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            owner = db.execute("SELECT * FROM owner").fetchone()
            if owner:
                if owner["email"] != email or (
                    not owner["subject"].startswith("email:")
                    and owner["subject"] != claims["sub"]
                ):
                    raise Denied(
                        403, "Esta cuenta de Google no corresponde al propietario"
                    )
                db.execute(
                    "UPDATE owner SET subject=? WHERE singleton=1", (claims["sub"],)
                )
                return "session", self._issue(db, owner["username"], google_choice(browser))
            self._allowed_email(email)
            grant = secrets.token_urlsafe(32)
            db.execute(
                "INSERT INTO grants VALUES(?,?,?,?)",
                (digest(grant), claims["sub"], email, time.time() + 300),
            )
            return "signup", grant

    def _allowed_email(self, email):
        allowed = self.settings.owner_email.casefold()
        if (allowed and email != allowed) or (not self.settings.local and not allowed):
            raise Denied(403, "Esta dirección no está habilitada para el alta")

    def email_register(self, email, password, *, administrative=False, remember=None):
        email = email_address(email)
        self._allowed_email(email)
        if not isinstance(password, str) or not 12 <= len(password) <= 128:
            raise Denied(400, "Usa una contraseña de 12 a 128 caracteres")
        if not administrative and not self.settings.email_signup:
            raise Denied(
                503,
                "El alta por correo requiere configurar la entrega de mensajes o crear el propietario en el servidor",
            )
        local = administrative or self.settings.local
        grant = secrets.token_urlsafe(32)
        with self.db() as db:
            if db.execute("SELECT 1 FROM owner").fetchone():
                raise Denied(409, "La cuenta ya existe. Inicia sesión.")
            db.execute("DELETE FROM grants WHERE expires<=?", (time.time(),))
            db.execute(
                "INSERT INTO grants VALUES(?,?,?,?)",
                (
                    digest(grant),
                    "email:" + secrets.token_urlsafe(24),
                    email,
                    time.time() + 900,
                ),
            )
        if local:
            return self.register(grant, None, password, remember=remember)
        try:
            self.mailer(self.settings, email, grant)
        except (OSError, smtplib.SMTPException) as exc:
            with self.db() as db:
                db.execute("DELETE FROM grants WHERE handle=?", (digest(grant),))
            raise Denied(503, "No se pudo entregar el correo de verificación") from exc
        return None

    def register(self, grant, name, password, *, remember=None):
        name = username(name) if name is not None else "propietario"
        if not grant or not isinstance(grant, str) or len(grant) > 128:
            raise Denied(403, "Verificación de identidad pendiente")
        if not name or not isinstance(password, str) or not 12 <= len(password) <= 128:
            raise Denied(
                400, "Usuario de 3 a 32 caracteres y contraseña de 12 a 128 caracteres"
            )
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "DELETE FROM grants WHERE handle=? AND expires>? RETURNING subject,email",
                (digest(grant), time.time()),
            ).fetchone()
            if not row:
                raise Denied(
                    403, "El enlace de verificación ha caducado o ya se ha utilizado"
                )
            if db.execute("SELECT 1 FROM owner").fetchone():
                raise Denied(409, "Ya hay una cuenta en este servidor")
            salt = os.urandom(16)
            db.execute(
                "INSERT INTO owner VALUES(1,?,?,?,?,?)",
                (
                    row["subject"],
                    row["email"],
                    name,
                    salt,
                    password_hash(password, salt),
                ),
            )
            db.execute("DELETE FROM grants")
            return name, self._issue(db, name, remember)

    def _issue(self, db, name, remember=None):
        token = secrets.token_urlsafe(32)
        db.execute("DELETE FROM sessions WHERE expires<=?", (time.time(),))
        db.execute(
            "INSERT INTO sessions VALUES(?,?,?)",
            (digest(token), name, time.time() + session_ttl(remember)),
        )
        return token

    def login(self, name, password, *, remember=None):
        ident = (
            name.strip().casefold()
            if isinstance(name, str) and len(name) <= 254
            else ""
        )
        if not isinstance(password, str) or len(password) > 128:
            raise Denied(401, "Credenciales incorrectas")
        with self.db() as db:
            row = db.execute(
                "SELECT * FROM owner WHERE username=? OR email=?",
                (username(ident), ident),
            ).fetchone()
            computed = password_hash(password, row["salt"] if row else bytes(16))
            if not row or not hmac.compare_digest(computed, row["verifier"]):
                raise Denied(401, "Credenciales incorrectas")
            return row["username"], self._issue(db, row["username"], remember)

    def who(self, token):
        with self.db() as db:
            row = db.execute(
                "SELECT o.username,o.email FROM sessions s JOIN owner o ON o.username=s.username WHERE s.handle=? AND s.expires>?",
                (digest(token or ""), time.time()),
            ).fetchone()
            if not row:
                raise Denied(401, "Inicia sesión con tu usuario y contraseña")
            return dict(row)

    def logout(self, token):
        with self.db() as db:
            db.execute("DELETE FROM sessions WHERE handle=?", (digest(token or ""),))


if __name__ == "__main__":
    import argparse
    from getpass import getpass
    from pathlib import Path

    parser = argparse.ArgumentParser(
        description="Crear el propietario de una instalación privada Qunbit"
    )
    parser.add_argument("--data", type=Path, required=True)
    args = parser.parse_args()
    args.data.mkdir(parents=True, exist_ok=True)
    accounts = Accounts(args.data / "identity.sqlite3", Settings.load(8765))
    if accounts.has_owner():
        raise SystemExit("Ya existe un propietario")
    email = input("Correo del propietario: ").strip()
    password = getpass("Contraseña (12 a 128 caracteres): ")
    if password != getpass("Repite la contraseña: "):
        raise SystemExit("Las contraseñas no coinciden")
    try:
        _, token = accounts.email_register(email, password, administrative=True)
        accounts.logout(token)
    except Denied as exc:
        raise SystemExit(exc.reason)
    print("Cuenta creada. Ya puedes entrar desde ambos dispositivos.")
