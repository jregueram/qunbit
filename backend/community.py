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
MIN_MEMBER_CENTS = 100
MAX_MEMBER_CENTS = 100000000
FEE = D("0.001")
RULES = "Cada participante empieza con 100 CHF paper. El reto admite efectivo y un activo a la vez. Compra a la oferta, vende a la demanda y paga un 0,10 % por operación, redondeado al céntimo superior. El rendimiento desde el alta se valora al precio de venta del último libro público de Kraken."
SCHEMA = """
CREATE TABLE IF NOT EXISTS investors(id INTEGER PRIMARY KEY,email TEXT NOT NULL UNIQUE,
 nickname TEXT NOT NULL UNIQUE,salt BLOB NOT NULL,verifier BLOB NOT NULL,joined REAL NOT NULL,
 cash INTEGER NOT NULL DEFAULT 10000 CHECK(cash>=0),asset TEXT,units INTEGER NOT NULL DEFAULT 0 CHECK(units>=0));
CREATE TABLE IF NOT EXISTS member_spaces(investor INTEGER PRIMARY KEY REFERENCES investors(id),
 space TEXT NOT NULL UNIQUE DEFAULT(lower(hex(randomblob(16)))), private INTEGER NOT NULL CHECK(private IN (0,1)));
CREATE TABLE IF NOT EXISTS member_paper_capital(
 investor INTEGER PRIMARY KEY REFERENCES investors(id), cents INTEGER NOT NULL CHECK(cents BETWEEN 100 AND 100000000), chosen REAL NOT NULL);
CREATE TABLE IF NOT EXISTS member_equity_observations(
 investor INTEGER NOT NULL REFERENCES investors(id), at REAL NOT NULL,
 equity INTEGER NOT NULL CHECK(equity>=0),PRIMARY KEY(investor,at)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS member_paper_deferred(
 investor INTEGER PRIMARY KEY REFERENCES investors(id), deferred REAL NOT NULL);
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
            from backend.native_member_runtime import SCHEMA as NATIVE_SCHEMA
            db.executescript(NATIVE_SCHEMA)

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
                from backend import native_member_runtime as native
                if not private and native.native_default(self):
                    native.genesis_in_transaction(self,db,{"id":investor},10000,private_required=False)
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
            current=db.execute("SELECT salt,verifier FROM investors WHERE id=?",(owner["id"],)).fetchone()
            if current is None or current["salt"]!=owner["salt"] or current["verifier"]!=owner["verifier"]:
                raise Denied(401,"Credenciales incorrectas")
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

    @staticmethod
    def capital_state(db, investor):
        row=db.execute("""SELECT i.cash,i.asset,i.units,coalesce(m.private,0) AS private,
            c.cents AS initial_cents, EXISTS(SELECT 1 FROM allocations a WHERE a.investor=i.id) AS used
            FROM investors i LEFT JOIN member_spaces m ON m.investor=i.id
            LEFT JOIN member_paper_capital c ON c.investor=i.id WHERE i.id=?""",(investor,)).fetchone()
        if row is None:raise Denied(401,"Accede a tu cuenta.")
        pending=bool(row["private"] and row["initial_cents"] is None and not row["used"]
                     and row["cash"]==INITIAL_CENTS and row["asset"] is None and row["units"]==0)
        return row,pending

    def choose_capital(self,user,body):
        from backend import native_member_runtime as native
        if set(body)=={"capital_usd_cents"}:
            from paper_trading.native_currency import NativeInputError
            try:return native.choose_usd(self,user,body["capital_usd_cents"])
            except NativeInputError as exc:raise Denied(409,exc.reason) from exc
        if native.active(self,user):
            if body=={"defer":True}:return native.view(self,user)
            raise Denied(409,"El capital de la etapa USD ya esta sellado.")
        if body=={"defer":True} and body.get("defer") is True:
            with self.db(True) as db:
                row,pending=self.capital_state(db,user["id"])
                if not row["private"]:raise Denied(403,"La liga pública conserva el capital estándar.")
                if pending:
                    db.execute("INSERT OR IGNORE INTO member_paper_deferred VALUES(?,?)",(user["id"],self.clock()))
            return self.me(user)
        if native.native_default(self) and "capital_cents" in body:
            raise Denied(409,"Actualiza Qunbit para configurar el capital inicial en USD.")
        if set(body)!={"capital_cents"} or type(body.get("capital_cents")) is not int or not MIN_MEMBER_CENTS<=body["capital_cents"]<=MAX_MEMBER_CENTS:
            raise Denied(400,"Elige un capital simulado de 1 a 1.000.000 CHF.")
        cents=body["capital_cents"]
        with self.db(True) as db:
            row,pending=self.capital_state(db,user["id"])
            if not row["private"]:raise Denied(403,"La liga pública conserva el capital estándar.")
            if row["initial_cents"] is not None:
                if row["initial_cents"]!=cents:raise Denied(409,"El capital inicial ya está configurado.")
            elif not pending:
                raise Denied(409,"La cartera ya tiene actividad. Se conserva su capital y su historial.")
            else:
                db.execute("INSERT INTO member_paper_capital VALUES(?,?,?)",(user["id"],cents,self.clock()))
                db.execute("UPDATE investors SET cash=? WHERE id=?",(cents,user["id"]))
        return self.me(user)

    def me(self, user):
        from backend import native_member_runtime as native
        if native.active(self,user):return native.view(self,user)
        with self.db() as db:
            db.execute("BEGIN")
            row,pending=self.capital_state(db,user["id"])
            deferred=bool(db.execute("SELECT 1 FROM member_paper_deferred WHERE investor=?",(user["id"],)).fetchone())
            trades = db.execute(
                """SELECT t.asset,t.side,t.units,t.price,t.gross_cents,t.fee_cents,t.source,t.at,t.book
                FROM trades t JOIN allocations a ON a.id=t.allocation WHERE a.investor=? ORDER BY t.id DESC LIMIT 20""",
                (user["id"],),
            ).fetchall()
        result={
            "nickname": user["nickname"],
            "joined_at": stamp(user["joined"]),
            "capital_chf": (row["initial_cents"] if row["initial_cents"] is not None else INITIAL_CENTS)/100,
            "capital_setup_required": pending,
            "capital_prompt_pending": pending and not deferred,
            "asset": row["asset"],
            "units": str(D(row["units"]) / SCALE),
            "cash_chf": row["cash"] / 100,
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
        from backend.paper_display import member_projection
        result["display_portfolio"]=member_projection(self,result)
        return result

    def native_rehearsal_source(self,user):
        from backend.native_member_source import source
        return source(self,user)

    def native_rehearsal_state(self,user,authority,*,marks,usdt_usd=None):
        from paper_trading.native_epoch_authorization import NativeRehearsalAuthority
        from paper_trading.native_currency import NativeInputError
        if not isinstance(authority,NativeRehearsalAuthority):
            raise NativeInputError("native_authority_required")
        return authority.portfolio_view(account_scope="member:"+str(user["id"]),marks=marks,usdt_usd=usdt_usd)

    def paper_chart(self,user):
        from backend import native_member_runtime as native
        if native.active(self,user):return native.view(self,user,chart=True)
        """Actual account observations only; never use the owner's equity series."""
        with self.db(True) as db:
            row,pending=self.capital_state(db,user["id"])
            if pending:
                raise Denied(409,"Elige primero el capital inicial paper.")
            now=self.clock()
            capital=row["initial_cents"] if row["initial_cents"] is not None else INITIAL_CENTS
            cash=row["cash"]
            equity=cash if not row["units"] else None
            source="Saldo contable paper" if equity is not None else None
            quote_at=None
            if row["units"]:
                try:
                    market=self.market()
                    book=market[3].get(row["asset"]) if market else None
                    if market and book and 0<=now-market[1]<=60 and book.current(now):
                        equity=cash+cents(row["units"],book.bid)
                        source=market[2]
                        quote_at=stamp(min(book.bid_at,book.ask_at))
                except (sqlite3.Error,OSError,ValueError,TypeError,KeyError,ArithmeticError):
                    pass
            last=db.execute("SELECT at,equity FROM member_equity_observations WHERE investor=? ORDER BY at DESC LIMIT 1",(user["id"],)).fetchone()
            observed=equity is not None and (last is None or now>=last["at"])
            if observed and (last is None or now-last["at"]>=30 or last["equity"]!=equity):
                db.execute("""INSERT INTO member_equity_observations VALUES(?,?,?)
                    ON CONFLICT(investor,at) DO UPDATE SET equity=excluded.equity""",
                    (user["id"],now,equity))
                # Retain the first actual observation and the newest 10,000.
                db.execute("""DELETE FROM member_equity_observations
                    WHERE investor=? AND at < (
                        SELECT at FROM member_equity_observations WHERE investor=?
                        ORDER BY at DESC LIMIT 1 OFFSET 9999
                    ) AND at <> (SELECT min(at) FROM member_equity_observations WHERE investor=?)""",
                    (user["id"],user["id"],user["id"]))
            rows=db.execute("""WITH ranked AS (
                    SELECT at,equity,row_number() OVER(ORDER BY at) AS n,
                    count(*) OVER() AS total FROM member_equity_observations WHERE investor=?
                ) SELECT at,equity FROM ranked
                WHERE n=1 OR n=total OR (n-1)%max(1,(total+497)/498)=0 ORDER BY at""",
                (user["id"],)).fetchall()
        return {
            "state":{"capital_chf":capital/100,"cash_chf":cash/100,
                     "equity_chf":equity/100 if observed else None,
                     "pnl_chf":(equity-capital)/100 if observed else None,
                     "asof":stamp(now) if observed else None,
                     "valuation_fresh":observed,"source":source if observed else None,
                     "quote_at":quote_at if observed else None},
            "stats":{"equity":[{"at":stamp(r["at"]),"value_chf":r["equity"]/100} for r in rows]},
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
                """SELECT id,nickname,joined,cash,asset,units FROM investors i
                   WHERE NOT EXISTS (SELECT 1 FROM member_spaces m WHERE m.investor=i.id AND m.private=1)"""
            ).fetchall()
        items = []
        from backend import native_member_runtime as native
        for row in rows:
            if native.active(self,row):
                try:
                    current=native.view(self,row); p=current["native_portfolio"]
                    value=p["equity_usd"]
                    opening=D(p["opening_equity_usd"])
                    items.append(dict(nickname=row["nickname"],joined_at=stamp(row["joined"]),
                                      reference="USD",capital_usd=float(opening),
                                      equity_usd=float(value) if value is not None else None,
                                      pnl_usd=float(D(value)-opening) if value is not None else None,
                                      return_pct=float(100*(D(value)-opening)/opening) if value is not None and opening>0 else None,
                                      asof=stamp(now),history_separate=True))
                    continue
                except (ValueError,OSError,sqlite3.Error,KeyError):
                    items.append(dict(nickname=row["nickname"],joined_at=stamp(row["joined"]),
                                      reference="USD",equity_usd=None,return_pct=None,history_separate=True))
                    continue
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
                i.get("return_pct") is None,
                -(i.get("return_pct") or 0),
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
        from backend import native_member_runtime as native
        if native.active(self,user):
            from paper_trading.native_currency import NativeInputError
            try:return native.allocate(self,user,body)
            except NativeInputError as exc:raise Denied(409,exc.reason) from exc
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

    def display_me(self, user, result=None):
        result=self.me(user) if result is None else result
        if result.get("reference")=="USD":return result
        from backend.currency_reference import portfolio_reference,member_core,display_reference
        try:
            core=member_core(self.market())
        except (sqlite3.Error,OSError,ValueError,TypeError,KeyError,ArithmeticError):
            core={}
        result["display_reference"]=display_reference(portfolio_reference(result,
            getattr(self,"native_catalog",None),self.clock(),core=core))
        return result

    def dispatch(self, app, req, body):
        route = req.path.removeprefix("/api/community/")
        token = app.getcookie(req, "community")
        from backend import member_auth
        if route in member_auth.ROUTES:
            return member_auth.dispatch(app,req,body,route,token)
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
            response = app.json(self.display_me(self.user(issued)))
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
                return app.json(self.display_me(user))
            if route == "paper-chart":
                if req.args:raise Denied(400,"La cartera se identifica exclusivamente por sesión.")
                result=self.paper_chart(user)
                if "native_portfolio" in result["state"]:return app.json(result)
                from backend.currency_reference import portfolio_reference,member_core,display_reference
                try:
                    core=member_core(self.market())
                except (sqlite3.Error,OSError,ValueError,TypeError,KeyError,ArithmeticError):
                    core={}
                engine=getattr(app,"engine",None)
                result["state"]["currency_reference"]=portfolio_reference(
                    result["state"],getattr(engine,"universe",None),self.clock(),core=core)
                result["state"]["display_reference"]=display_reference(result["state"]["currency_reference"])
                from backend.paper_display import projection
                current=projection(result["state"],result["state"]["currency_reference"])
                result["state"]["display_portfolio"]=current
                # Only actual observations in the new display series, per member.
                with self.db(True) as db:
                    db.execute("CREATE TABLE IF NOT EXISTS member_usd_display(investor INTEGER NOT NULL,at REAL NOT NULL,equity REAL NOT NULL,PRIMARY KEY(investor,at))")
                    if current["valuation_fresh"] and current["asof"]:
                        from backend.currency_reference import epoch
                        t=epoch(current["asof"])
                        if t is not None:
                            db.execute("INSERT OR IGNORE INTO member_usd_display VALUES(?,?,?)",(user["id"],t,current["equity_usd"]))
                    result["stats"]["equity_usd"]=[{"at":stamp(t),"value_usd":v} for t,v in reversed(db.execute(
                        "SELECT at,equity FROM member_usd_display WHERE investor=? ORDER BY at DESC LIMIT 500",(user["id"],)).fetchall())]
                return app.json(result)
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
            if route == "capital":
                return app.json(self.display_me(user,self.choose_capital(user,body)))
            if route == "allocation":
                return app.json(self.allocate(user, body))
        raise Denied(404, "Recurso de comunidad desconocido")
