"""Comunidad privada por sesión y liga paper con cuentas independientes del propietario."""

import base64
import binascii
import hashlib
import hmac
import io
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from decimal import ROUND_CEILING
from decimal import Decimal as D
from uuid import UUID

from PIL import Image, ImageOps, UnidentifiedImageError
from werkzeug.wrappers import Response

from backend.identity import Denied, cookie_age, digest, email_address, password_hash, remember_choice, session_ttl, username
from paper_trading.v2_market import PAIRS, SCALE, Book, stamp
from paper_trading.v2_stream import PUBLIC_SOURCES

POST_BYTES = 360 * 1024
IMAGE_BYTES = 256 * 1024
GALLERY_BYTES = 512 * 1024 * 1024
INITIAL_CENTS = 10000
FEE = D("0.001")
RULES = "Cada participante empieza con 100 CHF paper. El reto admite efectivo y un activo a la vez. Compra a la oferta, vende a la demanda y paga un 0,10 % por operación, redondeado al céntimo superior. El rendimiento desde el alta se valora al precio de venta del último libro público de Kraken."
SCHEMA = """
CREATE TABLE IF NOT EXISTS investors(id INTEGER PRIMARY KEY,email TEXT NOT NULL UNIQUE,
 nickname TEXT NOT NULL UNIQUE,salt BLOB NOT NULL,verifier BLOB NOT NULL,joined REAL NOT NULL,
 cash INTEGER NOT NULL DEFAULT 10000 CHECK(cash>=0),asset TEXT,units INTEGER NOT NULL DEFAULT 0 CHECK(units>=0));
CREATE TABLE IF NOT EXISTS member_spaces(investor INTEGER PRIMARY KEY REFERENCES investors(id),
 space TEXT NOT NULL UNIQUE DEFAULT(lower(hex(randomblob(16)))), private INTEGER NOT NULL CHECK(private IN (0,1)));
CREATE TABLE IF NOT EXISTS sessions(handle TEXT PRIMARY KEY,investor INTEGER NOT NULL REFERENCES investors(id),expires REAL NOT NULL);
CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires);
CREATE TABLE IF NOT EXISTS images(hash TEXT PRIMARY KEY,body BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS posts(id INTEGER PRIMARY KEY,investor INTEGER NOT NULL REFERENCES investors(id),
 text TEXT NOT NULL,image TEXT NOT NULL REFERENCES images(hash),at REAL NOT NULL,request TEXT,UNIQUE(investor,request));
CREATE INDEX IF NOT EXISTS post_rate ON posts(investor,at);
CREATE TABLE IF NOT EXISTS likes(post INTEGER NOT NULL REFERENCES posts(id),investor INTEGER NOT NULL REFERENCES investors(id),
 PRIMARY KEY(post,investor)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS allocations(id INTEGER PRIMARY KEY,investor INTEGER NOT NULL REFERENCES investors(id),request TEXT,
 market_cycle INTEGER NOT NULL,asset TEXT NOT NULL,percent INTEGER NOT NULL,at REAL NOT NULL,UNIQUE(investor,request));
CREATE INDEX IF NOT EXISTS allocation_rate ON allocations(investor,at);
CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY,allocation INTEGER NOT NULL REFERENCES allocations(id),
 asset TEXT NOT NULL,side TEXT NOT NULL,units INTEGER NOT NULL,price TEXT NOT NULL,gross_cents INTEGER NOT NULL,
 fee_cents INTEGER NOT NULL,book TEXT NOT NULL,source TEXT NOT NULL,at REAL NOT NULL);
"""


def jpeg_image(encoded):
    if not isinstance(encoded, str) or len(encoded) > ((IMAGE_BYTES + 2) // 3) * 4:
        raise Denied(400, "Elige una imagen de hasta 256 KiB")
    try:
        data = base64.b64decode(encoded, validate=True)
        if not 0 < len(data) <= IMAGE_BYTES:
            raise ValueError
        with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as img:
            if (
                img.width * img.height > 8_000_000
                or max(img.size) > 4096
                or getattr(img, "is_animated", False)
            ):
                raise ValueError
            clean = ImageOps.exif_transpose(img).convert("RGB")
            clean.info.clear()
            clean.thumbnail((1080, 1080))
            out = io.BytesIO()
            clean.save(
                out, "JPEG", quality=78, optimize=True, exif=b"", icc_profile=None
            )
            if out.tell() > IMAGE_BYTES:
                clean.thumbnail((768, 768))
                out = io.BytesIO()
                clean.save(
                    out, "JPEG", quality=70, optimize=True, exif=b"", icc_profile=None
                )
            if out.tell() > IMAGE_BYTES:
                raise ValueError
            return out.getvalue()
    except (
        ValueError,
        OSError,
        OverflowError,
        Image.DecompressionBombError,
        UnidentifiedImageError,
        binascii.Error,
    ) as exc:
        raise Denied(
            400, "La foto debe ser JPEG, PNG o WebP estática de hasta 8 megapíxeles"
        ) from exc


def request_id(body):
    if "request_id" not in body:
        return None
    try:
        return str(UUID(body["request_id"]))
    except (ValueError, TypeError, AttributeError) as exc:
        raise Denied(400, "Identificador de solicitud inválido") from exc


def cents(units, price, *, up=False):
    raw = D(units) * price * 100 / SCALE
    return int(raw.to_integral_value(rounding=ROUND_CEILING)) if up else int(raw)


def commission(gross):
    return int((D(gross) * FEE).to_integral_value(rounding=ROUND_CEILING))


class Community:
    def __init__(self, path, market_db, clock=time.time):
        self.path = path
        self.market_db = market_db
        self.clock = clock
        with self.db() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def db(self, write=False):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def issue(self, db, investor, remember=None):
        raw = secrets.token_urlsafe(32)
        now = self.clock()
        db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
        db.execute(
            "INSERT INTO sessions VALUES (?,?,?)", (digest(raw), investor, now + session_ttl(remember))
        )
        return raw

    def register(self, email, nickname, password, *, remember=None, private=False):
        email = email_address(email)
        nick = "privado_" + secrets.token_hex(10) if private else username(nickname)
        if not nick or not isinstance(password, str) or not 12 <= len(password) <= 128:
            raise Denied(
                400,
                "El alias debe tener de 3 a 32 caracteres y la contraseña de 12 a 128",
            )
        salt = secrets.token_bytes(16)
        verifier = password_hash(password, salt)
        with self.db(True) as db:
            try:
                investor = db.execute(
                    "INSERT INTO investors(email,nickname,salt,verifier,joined) VALUES(?,?,?,?,?)",
                    (email, nick, salt, verifier, self.clock()),
                ).lastrowid
                db.execute("INSERT INTO member_spaces(investor,private) VALUES(?,?)", (investor, int(private)))
            except sqlite3.IntegrityError as exc:
                raise Denied(409, "Ese correo o alias ya está registrado") from exc
            return self.issue(db, investor, remember)

    def login(self, email, password, *, remember=None):
        email = email_address(email)
        if not isinstance(password, str) or len(password) > 128:
            raise Denied(401, "Credenciales incorrectas")
        with self.db() as db:
            owner = db.execute(
                "SELECT id,salt,verifier FROM investors WHERE email=?", (email,)
            ).fetchone()
        verifier = password_hash(password, owner["salt"] if owner else bytes(16))
        if not owner or not hmac.compare_digest(verifier, owner["verifier"]):
            raise Denied(401, "Credenciales incorrectas")
        with self.db(True) as db:
            return self.issue(db, owner["id"], remember)

    def user(self, session):
        if not session:
            raise Denied(401, "Accede a tu perfil de inversor")
        with self.db() as db:
            user = db.execute(
                """SELECT i.id,i.nickname,i.joined,i.cash,i.asset,i.units,ms.space,
                COALESCE(ms.private,0) AS private FROM sessions s
                JOIN investors i ON i.id=s.investor LEFT JOIN member_spaces ms ON ms.investor=i.id WHERE s.handle=? AND s.expires>?""",
                (digest(session), self.clock()),
            ).fetchone()
        if user is None:
            raise Denied(401, "Accede a tu perfil de inversor")
        return user

    def workspace(self, user):
        if user["space"]:
            return user["space"]
        # Existing community profiles acquire a stable private workspace on first use.
        with self.db(True) as db:
            db.execute("INSERT INTO member_spaces(investor,private) VALUES(?,0) ON CONFLICT(investor) DO NOTHING",
                       (user["id"],))
            return db.execute("SELECT space FROM member_spaces WHERE investor=?", (user["id"],)).fetchone()[0]

    def me(self, user):
        with self.db() as db:
            trades = db.execute(
                """SELECT t.asset,t.side,t.units,t.price,t.gross_cents,t.fee_cents,t.source,t.at,t.book
                FROM trades t JOIN allocations a ON a.id=t.allocation WHERE a.investor=? ORDER BY t.id DESC LIMIT 20""",
                (user["id"],),
            ).fetchall()
        return {
            "nickname": user["nickname"],
            "joined_at": stamp(user["joined"]),
            "capital_chf": 100,
            "asset": user["asset"],
            "units": str(D(user["units"]) / SCALE),
            "cash_chf": user["cash"] / 100,
            "trades": [
                {
                    "asset": t["asset"],
                    "side": t["side"],
                    "quantity": str(D(t["units"]) / SCALE),
                    "price_chf": t["price"],
                    "gross_chf": t["gross_cents"] / 100,
                    "fee_chf": t["fee_cents"] / 100,
                    "source": t["source"],
                    "at": stamp(t["at"]),
                    "book": json.loads(t["book"]),
                }
                for t in trades
            ],
        }

    def post(self, user, body):
        if set(body) - {"request_id"} != {"text", "image_base64"}:
            raise Denied(400, "Incluye texto y una foto")
        text = body["text"]
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 2000:
            raise Denied(400, "Escribe de 1 a 2000 caracteres")
        key = request_id(body)
        photo = jpeg_image(body["image_base64"])
        identifier = hashlib.sha256(photo).hexdigest()
        now = self.clock()
        with self.db(True) as db:
            exists = db.execute(
                "SELECT id,text,image FROM posts WHERE investor=? AND request=?",
                (user["id"], key),
            ).fetchone()
            if exists:
                if exists["text"] != text.strip() or exists["image"] != identifier:
                    raise Denied(409, "Esa solicitud ya contiene otro post")
                return {"id": exists["id"]}
            if (
                db.execute(
                    "SELECT count(*) FROM posts WHERE investor=? AND at>?",
                    (user["id"], now - 86400),
                ).fetchone()[0]
                >= 30
            ):
                raise Denied(429, "Límite diario de 30 publicaciones")
            if not db.execute(
                "SELECT 1 FROM images WHERE hash=?", (identifier,)
            ).fetchone():
                used = db.execute(
                    "SELECT coalesce(sum(length(body)),0) FROM images"
                ).fetchone()[0]
                if used + len(photo) > GALLERY_BYTES:
                    raise Denied(507, "Se ha alcanzado la capacidad de la galería")
                db.execute("INSERT INTO images VALUES(?,?)", (identifier, photo))
            post = db.execute(
                "INSERT INTO posts(investor,text,image,at,request) VALUES(?,?,?,?,?)",
                (user["id"], text.strip(), identifier, now, key),
            ).lastrowid
        return {"id": post}

    def feed(self, user, nickname=None):
        with self.db() as db:
            rows = db.execute(
                """SELECT p.id,p.text,p.at,p.image,i.nickname,
                (SELECT count(*) FROM likes l WHERE l.post=p.id) AS likes,
                EXISTS(SELECT 1 FROM likes l WHERE l.post=p.id AND l.investor=?) AS liked
                FROM posts p JOIN investors i ON i.id=p.investor
                WHERE NOT EXISTS (SELECT 1 FROM member_spaces m WHERE m.investor=i.id AND m.private=1)
                AND (? IS NULL OR i.nickname=?) ORDER BY p.id DESC LIMIT 50""",
                (user["id"], nickname, nickname),
            ).fetchall()
        return {
            "items": [
                {
                    "id": r["id"],
                    "nickname": r["nickname"],
                    "text": r["text"],
                    "at": stamp(r["at"]),
                    "image_url": "/api/community/photo/" + r["image"],
                    "likes": r["likes"],
                    "liked": bool(r["liked"]),
                }
                for r in rows
            ]
        }

    def like(self, user, post_id, liked):
        if (
            type(post_id) is not int
            or not 0 < post_id < 2**63
            or type(liked) is not bool
        ):
            raise Denied(400, "Me gusta inválido")
        with self.db(True) as db:
            if (
                db.execute("SELECT 1 FROM posts WHERE id=?", (post_id,)).fetchone()
                is None
            ):
                raise Denied(404, "Publicación desconocida")
            if liked:
                db.execute(
                    "INSERT OR IGNORE INTO likes VALUES(?,?)", (post_id, user["id"])
                )
            else:
                db.execute(
                    "DELETE FROM likes WHERE post=? AND investor=?",
                    (post_id, user["id"]),
                )
            count = db.execute(
                "SELECT count(*) FROM likes WHERE post=?", (post_id,)
            ).fetchone()[0]
        return {"id": post_id, "liked": liked, "likes": count}

    def photo(self, identifier):
        if re.fullmatch(r"[a-f0-9]{64}", identifier):
            with self.db() as db:
                row = db.execute(
                    "SELECT body FROM images WHERE hash=?", (identifier,)
                ).fetchone()
            if row:
                return Response(
                    row[0],
                    content_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=900", "Vary": "Cookie"},
                )
        raise Denied(404, "Foto desconocida")

    def market(self):
        # Únicamente libro y referencia de mercado. Read-only incluso ante un fallo.
        with closing(
            sqlite3.connect(self.market_db.resolve().as_uri() + "?mode=ro", uri=True)
        ) as db:
            latest = db.execute(
                "SELECT id,at,source,books FROM cycles ORDER BY id DESC LIMIT 1"
            ).fetchone()
        if not latest or latest[2] not in PUBLIC_SOURCES:
            return None
        books = {}
        for asset, raw in json.loads(latest[3]).items():
            if asset in PAIRS:
                books[asset] = Book(
                    *(
                        D(str(raw[col]))
                        for col in ("bid", "ask", "bid_size", "ask_size")
                    ),
                    raw["bid_at"],
                    raw["ask_at"],
                    raw.get("received_at", latest[1]),
                )
        return latest[0], latest[1], latest[2], books

    def ranking(self):
        market = self.market()
        now = self.clock()
        cycle_at = market[1] if market else None
        books = market[3] if market else {}
        fresh = (
            bool(books)
            and 0 <= now - cycle_at <= 60
            and all(b.current(now) for b in books.values())
        )
        with self.db() as db:
            rows = db.execute(
                """SELECT nickname,joined,cash,asset,units FROM investors i
                   WHERE NOT EXISTS (SELECT 1 FROM member_spaces m WHERE m.investor=i.id AND m.private=1)"""
            ).fetchall()
        items = []
        for row in rows:
            book = books.get(row["asset"])
            equity = (
                None
                if row["units"] and not book
                else row["cash"] + (cents(row["units"], book.bid) if book else 0)
            )
            profit = (equity - INITIAL_CENTS) / 100 if equity is not None else None
            items.append(
                {
                    "nickname": row["nickname"],
                    "joined_at": stamp(row["joined"]),
                    "capital_chf": 100,
                    "equity_chf": equity / 100 if equity is not None else None,
                    "pnl_chf": profit,
                    "return_pct": profit,
                    "asof": stamp(cycle_at) if cycle_at is not None else None,
                }
            )
        items.sort(
            key=lambda i: (
                i["equity_chf"] is None,
                -(i["equity_chf"] or 0),
                i["nickname"],
            )
        )
        return {
            "items": items[:100],
            "participants": len(items),
            "rules": RULES,
            "source": market[2] if market else None,
            "asof": stamp(cycle_at) if cycle_at is not None else None,
            "status": "fresh" if fresh else "stale" if market else "unavailable",
        }

    def allocate(self, user, body):
        if set(body) - {"request_id"} != {"asset", "percent"}:
            raise Denied(400, "Indica activo y porcentaje")
        asset, percent = body["asset"], body["percent"]
        if (
            not isinstance(asset, str)
            or asset not in PAIRS
            or type(percent) is not int
            or not 0 <= percent <= 100
        ):
            raise Denied(400, "Elige BTC, ETH, USD o EUR y un porcentaje de 0 a 100")
        key = request_id(body)
        with self.db(True) as db:
            previous = db.execute(
                "SELECT id,asset,percent FROM allocations WHERE investor=? AND request=?",
                (user["id"], key),
            ).fetchone()
            if previous:
                if previous["asset"] != asset or previous["percent"] != percent:
                    raise Denied(409, "Esa solicitud ya contiene otra asignación")
                return {
                    "allocation_id": previous["id"],
                    "asset": asset,
                    "percent": percent,
                }
            now = self.clock()
            if (
                db.execute(
                    "SELECT count(*) FROM allocations WHERE investor=? AND at>?",
                    (user["id"], now - 60),
                ).fetchone()[0]
                >= 12
            ):
                raise Denied(429, "Máximo de 12 asignaciones por minuto")
            market = self.market()
            row = db.execute(
                "SELECT cash,asset,units FROM investors WHERE id=?", (user["id"],)
            ).fetchone()
            required = {asset} | ({row["asset"]} if row["units"] else set())
            if (
                not market
                or not 0 <= now - market[1] <= 60
                or any(
                    a not in market[3] or not market[3][a].current(now)
                    for a in required
                )
            ):
                raise Denied(503, "Esperando cotizaciones públicas vigentes")
            cycle, _, source, books = market
            allocation = db.execute(
                "INSERT INTO allocations(investor,request,market_cycle,asset,percent,at) VALUES (?,?,?,?,?,?)",
                (user["id"], key, cycle, asset, percent, now),
            ).lastrowid
            cash, units = row["cash"], row["units"]

            def execute(symbol, side, quantity):
                book = books[symbol]
                price, depth = (
                    (book.ask, book.ask_size)
                    if side == "buy"
                    else (book.bid, book.bid_size)
                )
                if quantity > D(depth) * SCALE:
                    raise Denied(409, "Profundidad insuficiente para esa asignación")
                gross = cents(quantity, price, up=side == "buy")
                if not gross:
                    raise Denied(409, "El importe es inferior a un céntimo")
                fee = commission(gross)
                db.execute(
                    """INSERT INTO trades(allocation,asset,side,units,price,gross_cents,fee_cents,book,source,at)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        allocation,
                        symbol,
                        side,
                        quantity,
                        str(price),
                        gross,
                        fee,
                        json.dumps(book.record()),
                        source,
                        now,
                    ),
                )
                return -(gross + fee) if side == "buy" else gross - fee

            if units and row["asset"] != asset:
                cash += execute(row["asset"], "sell", units)
                units = 0
            book = books[asset]
            held = cents(units, book.bid)
            target = (cash + held) * percent // 100
            if target > held:
                budget = min(cash, target - held)
                max_gross = int(D(budget) / (1 + FEE))
                buy = int(D(max_gross) * SCALE / (book.ask * 100))
                if buy:
                    cash += execute(asset, "buy", buy)
                    units += buy
            elif target < held or (units and not percent):
                sell = (
                    units
                    if target == 0
                    else int(D(held - target) * SCALE / (book.bid * 100))
                )
                if sell:
                    cash += execute(asset, "sell", sell)
                    units -= sell
            if any(not books[a].current(self.clock()) for a in required):
                raise Denied(503, "La cotización ha caducado")
            db.execute(
                "UPDATE investors SET cash=?,asset=?,units=? WHERE id=?",
                (cash, asset if units else None, units, user["id"]),
            )
        return {"allocation_id": allocation, "asset": asset, "percent": percent}

    def dispatch(self, app, req, body):
        route = req.path.removeprefix("/api/community/")
        token = app.getcookie(req, "community")
        if req.method == "POST" and route in ("register", "login"):
            remember = remember_choice(body)
            app.budget.take(
                "community-registration" if route == "register" else "community-login",
                12 if route == "register" else 30,
            )
            if route == "register" and set(body) == {"nickname", "password", "email"}:
                issued = self.register(**body, remember=remember)
            elif route == "register" and set(body) == {"email", "password"}:
                issued = self.register(body["email"], None, body["password"], remember=remember, private=True)
            elif route == "login" and set(body) == {"password", "email"}:
                issued = self.login(**body, remember=remember)
            else:
                raise Denied(400, "Comprueba los campos de acceso")
            response = app.json(self.me(self.user(issued)))
            app.cookie(response, "community", issued, cookie_age(remember))
            return response
        user = self.user(token)
        app.budget.take("community/" + str(user["id"]), 180)
        if route == "finance":
            from backend.member_finance import handle
            return handle(app, user, req, body)
        if user["private"] and req.method == "POST" and route in {"post", "like"}:
            raise Denied(403, "La publicación social requiere un perfil de comunidad.")
        if req.method == "GET":
            if route == "me":
                return app.json(self.me(user))
            if route == "feed":
                nick = None
                if req.args:
                    nick = username(req.args.get("nickname"))
                    if (
                        set(req.args) != {"nickname"}
                        or len(req.args.getlist("nickname")) != 1
                        or not nick
                    ):
                        raise Denied(400, "Alias de inversor inválido")
                return app.json(self.feed(user, nick))
            if route == "ranking":
                return app.json(self.ranking())
            if route.startswith("photo/"):
                return self.photo(route[6:])
        if req.method == "POST":
            if route == "logout" and not body:
                with self.db(True) as db:
                    db.execute("DELETE FROM sessions WHERE handle=?", (digest(token),))
                response = app.json({"logged_out": True})
                app.cookie(response, "community", "", 0)
                return response
            if route == "post":
                return app.json(self.post(user, body))
            if route == "like" and set(body) == {"post_id", "liked"}:
                return app.json(self.like(user, **body))
            if route == "allocation":
                return app.json(self.allocate(user, body))
        raise Denied(404, "Recurso de comunidad desconocido")
