"""Órdenes paper elegidas en el buscador y ejecuciones del universo con evidencia física."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from backend.identity import Denied
from engines.quantum import paper_limits
from paper_trading.entry_fees import describe, entry_reserve
from paper_trading.v2_market import Book, FixedEndpoint, PAIRS, SCALE, stamp
from paper_trading import campaign_limits
from paper_trading import v2_liquidity, portfolio_risk, weekly_budget
from paper_trading import valuation_marks
from paper_trading.valuation_kraken import KrakenSnapshots
from paper_trading.v2_risk import veto
from paper_trading.v2_sizing import SLIPPAGE, amount, value

SCHEMA = """
CREATE TABLE IF NOT EXISTS market_instruments(
 wallet_asset TEXT PRIMARY KEY, market_key TEXT NOT NULL, label TEXT NOT NULL, kind TEXT NOT NULL,
 price TEXT NOT NULL, marked_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS market_mark_history(
 wallet_asset TEXT NOT NULL, first_cycle INTEGER NOT NULL, recorded_at REAL NOT NULL,
 price TEXT NOT NULL, source TEXT NOT NULL, native_book TEXT NOT NULL, fx_book TEXT,
 PRIMARY KEY(wallet_asset,first_cycle)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS market_mark_history_time ON market_mark_history(recorded_at);
CREATE TABLE IF NOT EXISTS market_quotes(
 id TEXT PRIMARY KEY, market_key TEXT NOT NULL, side TEXT NOT NULL, units INTEGER NOT NULL,
 price TEXT NOT NULL, expires REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS market_quotes_expires ON market_quotes(expires);
CREATE TABLE IF NOT EXISTS market_fills(
 request_id TEXT PRIMARY KEY,quote_id TEXT UNIQUE NOT NULL, market_key TEXT NOT NULL,
 wallet_asset TEXT NOT NULL, side TEXT NOT NULL, units INTEGER NOT NULL, gross INTEGER NOT NULL,
 fee INTEGER NOT NULL, at REAL NOT NULL, origin TEXT NOT NULL, receipt TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS market_fills_at ON market_fills(at);
CREATE TABLE IF NOT EXISTS market_used_levels(
 market_key TEXT NOT NULL,side TEXT NOT NULL,level TEXT NOT NULL,spent TEXT NOT NULL,
 observed REAL NOT NULL,withdrawn REAL,PRIMARY KEY(market_key,side,level));
""" + valuation_marks.SCHEMA
FX = {
    "USD": "USDCHF",
    "EUR": "EURCHF",
    "USDT": "USDTCHF",
    "USDC": "USDCCHF",
    "GBP": "GBPCHF",
}
CORE_MARKETS = {"kraken:" + pair: asset for asset, pair in PAIRS.items()}
IDENTIFIER = re.compile(r"[\w.:/-]{1,120}")


def request_json(url, params):
    req = Request(
        url + "?" + urlencode(params),
        headers={
            "Accept": "application/json",
            "User-Agent": "Qunbit/1.0 paper terminal",
        },
    )
    with build_opener(FixedEndpoint()).open(req, timeout=4) as res:
        raw = res.read(750001)
    if len(raw) > 750000:
        raise ValueError("Libro demasiado grande")
    return json.loads(raw)


def market_book(venue, symbol):
    if not IDENTIFIER.fullmatch(symbol):
        raise ValueError("Identificador de plaza no válido")
    if venue == "kraken":
        data = request_json(
            "https://api.kraken.com/0/public/Depth", {"pair": symbol, "count": 1}
        )
        if data.get("error") or len(data.get("result", {})) != 1:
            raise ValueError("Par no disponible en Kraken")
        row = next(iter(data["result"].values()))
        b, a = row["bids"][0], row["asks"][0]
        bid_at, ask_at = float(b[2]), float(a[2])
    elif venue == "gate":
        row = request_json(
            "https://api.gateio.ws/api/v4/spot/order_book",
            {"currency_pair": symbol, "limit": 1},
        )
        b, a = row["bids"][0], row["asks"][0]
        bid_at = ask_at = float(row["update"]) / 1000
    elif venue == "mexc":
        row = request_json(
            "https://api.mexc.com/api/v3/depth", {"symbol": symbol, "limit": 5}
        )
        b, a = row["bids"][0], row["asks"][0]
        bid_at = ask_at = float(row["timestamp"]) / 1000
    else:
        raise ValueError("Plaza sin libro de ejecución")
    return Book(
        D(str(b[0])),
        D(str(a[0])),
        D(str(b[1])),
        D(str(a[1])),
        bid_at,
        ask_at,
        time.time(),
    )


def converted(native, fx):
    if fx is None:
        return native
    return Book(
        native.bid * fx.bid,
        native.ask * fx.ask,
        min(native.bid_size, fx.bid_size / (native.bid * (1 - SLIPPAGE))),
        min(native.ask_size, fx.ask_size / (native.ask * (1 + SLIPPAGE))),
        min(native.bid_at, fx.bid_at),
        min(native.ask_at, fx.ask_at),
        max(native.received_at, fx.received_at),
    )


def inventory_key(row):
    base = row["base"]
    return (
        base if row["venue"] == "kraken" and base in PAIRS else "@" + row["market_key"]
    )


def mark_wallet(db, marks):
    marks.update(
        {
            key: D(price)
            for key, price in db.execute(
                "SELECT wallet_asset,price FROM market_instruments"
            )
            if key.startswith("@")
        }
    )


def record_mark(db, row, book, now):
    """Preserve the CHF valuation in force for the next cycle, in commit order."""
    asset = inventory_key(row)
    received = book.received_at if book.received_at is not None else now
    latest = db.execute(
        "SELECT marked_at FROM market_instruments WHERE wallet_asset=?", (asset,)
    ).fetchone()
    if latest and received < latest[0]:
        return
    if asset.startswith("@") and db.execute("SELECT 1 FROM market_valuation_receipts WHERE wallet_asset=? AND recorded_at>? LIMIT 1",(asset,received)).fetchone():
        return
    price = str(book.mid)
    db.execute(
        """INSERT INTO market_instruments VALUES(?,?,?,?,?,?)
           ON CONFLICT(wallet_asset) DO UPDATE SET market_key=excluded.market_key,
           price=excluded.price,marked_at=excluded.marked_at""",
        (asset, row["market_key"], row["base"], row.get("asset_class", "crypto"), price, received),
    )
    if not asset.startswith("@"):
        return  # The cycle itself records the core wallet's CHF books.
    previous = db.execute(
        "SELECT price FROM market_mark_history WHERE wallet_asset=? ORDER BY first_cycle DESC LIMIT 1",
        (asset,),
    ).fetchone()
    if previous and D(previous[0]) == book.mid:
        return
    first_cycle = db.execute("SELECT coalesce(max(id),0)+1 FROM cycles").fetchone()[0]
    fx = row.get("fx_depth")
    db.execute(
        """INSERT OR REPLACE INTO market_mark_history VALUES(?,?,?,?,?,?,?)""",
        (asset, first_cycle, now, price, row["source"],
         json.dumps(row["native_depth"], separators=(",", ":")),
         json.dumps(fx, separators=(",", ":")) if fx else None),
    )


def executions_by_market(db):
    result = []
    for asset, buys, sells in db.execute(
        "SELECT asset,SUM(side='buy'),SUM(side='sell') FROM fills GROUP BY asset"
    ):
        result.append(
            dict(
                asset=asset,
                market_key="kraken:" + PAIRS[asset],
                origin="automatic",
                buys=buys,
                sells=sells,
            )
        )
    for key, label, origin, buys, sells in db.execute(
        """SELECT f.market_key,i.label,f.origin,SUM(side='buy'),SUM(side='sell') FROM market_fills f
           JOIN market_instruments i ON i.wallet_asset=f.wallet_asset GROUP BY f.market_key,i.label,f.origin"""
    ):
        result.append(
            dict(asset=label, market_key=key, origin=origin, buys=buys, sells=sells)
        )
    return result


def fx_order_terms(row, side, units):
    """Whole venue lots of quote currency converted to/from CHF on the second book."""
    fx = row.get("fx_depth")
    if not fx:
        return None
    rules = row.get("fx_rules")
    if not rules or any(not rules.get(k) for k in ("quantity_step","min_quantity","min_quote")):
        raise Denied(409, "Faltan los mínimos oficiales de la conversión a CHF")
    step, minimum, min_quote = (D(str(rules[k])) for k in ("quantity_step","min_quantity","min_quote"))
    if not all(v.is_finite() and v>0 for v in (step,minimum,min_quote)):
        raise Denied(409, "Reglas no válidas para la conversión a CHF")
    buy = side == "buy"
    touch = "ask" if buy else "bid"
    slip = 1+SLIPPAGE if buy else 1-SLIPPAGE
    raw = D(units)/SCALE * D(row["native_depth"][touch]) * slip
    quantity = (raw/step).to_integral_value(rounding=ROUND_CEILING if buy else ROUND_FLOOR)*step
    reference = D(fx[touch])
    if quantity < minimum or quantity*reference < min_quote:
        raise Denied(409, "El importe de la conversión a CHF queda por debajo del mínimo oficial")
    return dict(market_key="kraken:"+FX[row["quote"]],side=side,quantity=str(quantity),
                unrounded_quantity=str(raw),rounding_cost_currency=str(abs(quantity-raw)),
                fx_touch=str(reference),settlement_chf=str(quantity*reference*slip),rules=rules)


def depth_legs(row, side, units, fx_order=None):
    native = row["native_depth"]
    yield row["market_key"], native, D(units) / SCALE
    if row.get("fx_depth"):
        yield (
            "kraken:" + FX[row["quote"]],
            row["fx_depth"],
            D((fx_order or fx_order_terms(row,side,units))["quantity"]),
        )


def remaining_levels(db, row, side, units, *, persist_observations=True, fx_order=None):
    touch = "ask" if side == "buy" else "bid"
    updates = []
    for key, book, qty in depth_legs(row, side, units, fx_order):
        price = D(book[touch])
        observed = book[touch + "_at"]
        if key in CORE_MARKETS and not v2_liquidity.touch_available(db, CORE_MARKETS[key], side, price, observed):
            raise Denied(409, "El motor ya utilizó este nivel de liquidez")
        level = format(price.normalize(), "f")
        for prev in db.execute(
            "SELECT * FROM market_used_levels WHERE market_key=? AND side=?",
            (key, side),
        ):
            withdrawn = prev["withdrawn"]
            if (observed < prev["observed"]
                    or (withdrawn is not None and
                        (observed < withdrawn or (observed == withdrawn and level == prev["level"])))):
                raise Denied(409, "Se recibió un libro anterior al utilizado")
            past = D(prev["level"])
            cleared = price > past if side == "buy" else price < past
            if persist_observations and cleared and observed > prev["observed"] and prev["withdrawn"] is None:
                db.execute(
                    "UPDATE market_used_levels SET withdrawn=? WHERE market_key=? AND side=? AND level=?",
                    (observed, key, side, prev["level"]),
                )
        prev = db.execute(
            "SELECT spent,withdrawn FROM market_used_levels WHERE market_key=? AND side=? AND level=?",
            (key, side, level),
        ).fetchone()
        spent = (
            D(prev["spent"])
            if prev and (prev["withdrawn"] is None or observed <= prev["withdrawn"])
            else D(0)
        )
        if qty + spent > D(book[touch + "_size"]):
            raise Denied(409, "La cantidad supera la liquidez disponible a ese precio")
        updates.append((key, side, level, str(spent + qty), observed))
    return updates


def check_exit_capacity(db, row, units_after_buy):
    """Verify a full same-route exit against the available bid without reserving it."""
    try:
        conversion = check_market_lot(row, "sell", units_after_buy)
        remaining_levels(db, row, "sell", units_after_buy, persist_observations=False, fx_order=conversion)
    except Denied as exc:
        raise Denied(409, "La punta compradora disponible no permite cerrar la posición resultante. " + exc.reason) from exc


def check_market_lot(row, side, units):
    share_units = {"stock", "equity", "etf", "bond_etf", "metal_etf", "commodity_etf"}
    step = D(str(row.get("quantity_step") or ("1" if row.get("asset_class") in share_units else "0.00000001")))
    quantity = D(units) / SCALE
    if step <= 0 or quantity % step:
        raise Denied(409, "La cantidad no respeta el lote de este instrumento")
    native_touch = D(row["native_depth"]["ask" if side == "buy" else "bid"])
    if quantity < D(str(row.get("min_quantity") or 0)) or quantity * native_touch < D(str(row.get("min_quote") or 0)):
        raise Denied(409, "La cantidad es inferior al mínimo publicado por la plaza")
    return fx_order_terms(row,side,units)


class ObservedSessionLoss(Denied):
    def __init__(self, session):
        super().__init__(409, "Las compras están suspendidas por pérdidas de la sesión UTC")
        self.session = session


class QuoteChanged(Denied):
    """A fresh market sample can reconsider this paper order until its original deadline."""


class MarketOrders:
    @contextmanager
    def _order_transaction(self):
        refusal = None
        with self.engine._conn(True) as db:
            db.execute("SAVEPOINT before_order")
            try:
                yield db
            except ObservedSessionLoss as exc:
                # Save only the observed breach if the transfer was rejected.
                db.execute("ROLLBACK TO before_order")
                exc.session.save(db)
                refusal = exc
            db.execute("RELEASE before_order")
        if refusal:
            raise refusal

    def __init__(self, engine):
        self.engine = engine
        self.stop_event = threading.Event()
        self.thread = None
        self.valuation_snapshots = KrakenSnapshots()
        self.next_valuation_snapshot = 0

    def _row(self, key):
        if not isinstance(key, str) or not IDENTIFIER.fullmatch(key):
            raise Denied(400, "Mercado no válido")
        catalog = getattr(self.engine, "universe", None)
        row = catalog.lookup(key, self.engine.clock()) if catalog else None
        if not row:
            raise Denied(404, "Este mercado no está disponible en el catálogo")
        if not row.get("manual_available"):
            raise Denied(
                409, row.get("manual_reason") or "Sin libro vigente para operar"
            )
        return row

    def quote_book(self, market_key):
        row = self._row(market_key)
        ccy = row["quote"]
        if ccy != "CHF" and ccy not in FX:
            raise Denied(409, "Sin un cruce verificable contra CHF")
        try:

            def native_book():
                if row["venue"] in ("gate", "mexc", "kraken"):
                    return market_book(row["venue"], row["market_id"])
                from backend.cross_assets import depth

                data = depth(row)
                return Book(
                    *[D(str(data[k])) for k in ("bid", "ask", "bid_size", "ask_size")],
                    *[float(data[k]) for k in ("bid_at", "ask_at", "received_at")],
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                base = pool.submit(native_book)
                cross = (
                    pool.submit(market_book, "kraken", FX[ccy])
                    if ccy != "CHF"
                    else None
                )
                native = base.result()
                fx = cross.result() if cross else None
            now = self.engine.clock()
            books = (native,) if fx is None else (native, fx)
            latest_touch = max(max(book.bid_at, book.ask_at) for book in books)
            delay = latest_touch - now
            # Some venues stamp the touch fractionally ahead of the HP. Wait only
            # if every leg could still pass the original freshness check then.
            if 0 < delay <= 1.0 and all(book.current(latest_touch) for book in books):
                self.stop_event.wait(delay)
                now = self.engine.clock()
            if not all(book.current(now) for book in books):
                raise valuation_marks.StaleValuationInput(row, native, fx, now=now)
            # Missing market metadata affects execution, never the observed valuation.
            fx_rules = None
            if fx:
                cross_row = self.engine.universe.lookup("kraken:"+FX[ccy], now)
                if cross_row and cross_row.get("base")==ccy and cross_row.get("quote")=="CHF":
                    seen = cross_row.get("catalog_observed_at")
                    if isinstance(seen,(int,float)) and 0 <= now-seen < 21600:
                        fx_rules = {k:cross_row.get(k) for k in ("quantity_step","min_quantity","min_quote","catalog_observed_at")}
                        fx_rules["source"] = "https://api.kraken.com/0/public/AssetPairs?pair="+FX[ccy]
            return {
                **row,
                "source": row["venue"]
                + " · "
                + row["market_id"]
                + (" × Kraken " + FX[ccy] if fx else ""),
                "native_depth": native.record(),
                "fx_depth": fx.record() if fx else None,
                "fx_rules": fx_rules,
            }, converted(native, fx)
        except (
            ValueError,
            TypeError,
            KeyError,
            OSError,
            IndexError,
            ArithmeticError,
        ) as err:
            raise Denied(
                503,
                "La plaza no ha entregado un libro fechado con profundidad utilizable.",
            ) from err

    def held_keys(self):
        with self.engine._conn() as db:
            return tuple(
                r[0]
                for r in db.execute(
                    "SELECT market_key FROM market_instruments JOIN wallet ON asset=wallet_asset WHERE units>0"
                )
            )

    def position_units(self, market_key):
        with self.engine._conn() as db:
            saved = db.execute(
                "SELECT units FROM wallet JOIN market_instruments ON asset=wallet_asset WHERE market_key=?",
                (market_key,),
            ).fetchone()
            if saved is not None:
                return D(saved[0]) / SCALE
            row = self._row(market_key)
            v = db.execute(
                "SELECT units FROM wallet WHERE asset=?", (inventory_key(row),)
            ).fetchone()
            return D(v[0] if v else 0) / SCALE

    def _digest_inputs(self, side, quantity):
        if (
            side not in ("buy", "sell")
            or not isinstance(quantity, str)
            or not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,8})?", quantity)
        ):
            raise Denied(
                400,
                "Elige compra o venta e introduce una cantidad positiva de hasta ocho decimales.",
            )
        units = int(D(quantity) * SCALE)
        if units <= 0:
            raise Denied(400, "La cantidad debe ser positiva")
        return units

    def study_buy(self, db, row, book, units, now):
        """Check non-weekly terms for a hypothetical buy, with no executable preview."""
        if not db.execute("PRAGMA query_only").fetchone()[0]:
            raise ValueError("El contraste requiere una cartera de solo lectura")
        self._terms(db, row, book, "buy", units, now, persist_observations=False)

    def _terms(self, db, row, book, side, units, now, *, automatic=False, persist_observations=True, committee=None):
        from paper_trading.order_contract import paper_route,commit_error
        if not paper_route(row.get("venue")):
            raise Denied(409,"Ruta paper no compatible")
        if commit_error(book,now):
            raise Denied(409, "La cotización ha caducado")
        autonomous = automatic and getattr(self.engine, "autonomous_paper", False)
        conversion = check_market_lot(row,side,units)
        positions = dict(db.execute("SELECT asset,units FROM wallet"))
        asset = inventory_key(row)
        held = positions.get(asset, 0)
        price, gross, fee = amount(book, side, units, legs=2 if conversion else 1,
                                   settled_chf=D(conversion["settlement_chf"]) if conversion else None)
        if gross <= fee or gross <= 0:
            raise Denied(409, "Importe insuficiente después de costes")
        updates = remaining_levels(db, row, side, units, persist_observations=persist_observations,fx_order=conversion)
        core_depth = (
            row["venue"] == "kraken" and row["base"] in PAIRS and row["quote"] == "CHF"
        )
        if side == "buy" and (automatic or not persist_observations) and getattr(self.engine, "cost_guard", False):
            check_exit_capacity(db, row, held + units)
        # La cartera y el freno global se comprueban bajo la misma transacción que el gasto.
        account = db.execute("SELECT * FROM portfolio WHERE id=1").fetchone()
        cycle = db.execute(
            "SELECT books FROM cycles ORDER BY id DESC LIMIT 1"
        ).fetchone()
        marks = (
            {
                k: (D(b["ask"]) + D(b["bid"])) / 2
                for k, b in json.loads(cycle["books"]).items()
            }
            if cycle
            else {}
        )
        mark_wallet(db, marks)
        marks[asset] = book.mid
        if any(a != "CHF" and n and a not in marks for a, n in positions.items()):
            raise Denied(409, "Falta una valoración para revisar el riesgo de cartera")
        eq = positions["CHF"] + sum(
            value(n, marks[a]) for a, n in positions.items() if a != "CHF" and n
        )
        sign = 1 if side == "buy" else -1
        future = eq + sign * (value(units, book.mid) - gross) - fee
        limits=None
        if side=="buy":
            limits=campaign_limits.allowance(campaign_limits.snapshot(db,positions,marks,eq),row["base"],row["venue"],gross+fee)
            if limits and gross+fee>limits["permitted_cents"]:
                raise Denied(409,"La compra con comisiones supera el saldo o los límites de la campaña por activo y plataforma.")
        prior_session = portfolio_risk.current(db, now, eq, account)
        session = prior_session.observe(eq, now)
        if not autonomous and side == "buy" and session.stopped_at is not None and prior_session.stopped_at is None:
            raise ObservedSessionLoss(session)
        if persist_observations:
            session.save(db)
        after_cash = positions["CHF"] - sign * gross - fee
        # Separate venue custody, common concentration limit for a base symbol.
        registry = {
            r["wallet_asset"]: r["label"]
            for r in db.execute("SELECT wallet_asset,label FROM market_instruments")
        }
        same_base = [
            (n, marks[k])
            for k, n in positions.items()
            if k != asset and k != "CHF" and n and registry.get(k, k) == row["base"]
        ]
        related = sum(value(n, mark) for n, mark in same_base)
        # Compare the pilot ceiling before rounding each custodian's position to CHF cents.
        aggregate_cents = (sum(D(n) * mark for n, mark in same_base) +
                           D(held + sign * units) * book.mid) * 100 / SCALE
        reason = veto(
            book=book,
            now=now,
            side=side,
            quantity=units,
            held=held,
            gross=gross,
            fee=fee,
            cash=positions["CHF"],
            equity=eq,
            projected=future,
            peak=account["peak"],
            day_open=account["day_open"],
            exposure=related + value(held + sign * units, book.mid),
            halted=bool(account["halted"]),
            autonomous=autonomous,
            policy=__import__("paper_trading.v2_risk",fromlist=["recovery_policy"]).recovery_policy(self.engine.directory) if autonomous else None,
        )
        reason = reason or session.gate(side, future, after_cash, autonomous=autonomous)
        study = getattr(self.engine, "diversified", None)
        regime = None
        if automatic and not autonomous and side == "buy" and study:
            regime = weekly_budget.effective(db, study, row["base"], row.get("asset_class"), now,
                                             committee, row["market_key"], market=row, book=book)
            cap = regime.get("cap_pct")
            if not regime["allow"] or (cap is not None and aggregate_cents * 100 > D(future) * D(str(cap))):
                reason = reason or "weekly_regime_protection"
            crypto_cap = regime.get("crypto_cap_pct")
            if crypto_cap is not None:
                after = dict(positions)
                after[asset] = held + units
                basket = portfolio_risk.directional_crypto(db, after, marks, candidate=asset)
                if 100 * basket > D(future) * D(str(crypto_cap)):
                    reason = reason or "weekly_crypto_budget"
        if reason:
            raise Denied(
                409,
                {
                    "insufficient_cash": "Efectivo insuficiente",
                    "short_disabled": "La cuenta no tiene suficientes unidades",
                    "emergency_stop": "Las órdenes están pausadas",
                    "order_size_limit": "Supera el límite por orden",
                    "asset_limit": "Supera la exposición permitida",
                    "wide_spread": "Diferencial demasiado amplio",
                    "below_lot": "Importe inferior al mínimo",
                    "session_loss_stop": "Las compras están suspendidas por pérdidas de la sesión UTC",
                    "session_loss_projected": "La compra rebasaría el presupuesto de pérdida de la sesión UTC",
                    "portfolio_exposure_limit": "La compra superaría el 40 % de exposición total fuera de CHF",
                    "weekly_regime_protection": "La asignación semanal en CHF limita las nuevas compras de este activo",
                    "weekly_crypto_budget": "La cesta de criptomonedas alcanza su presupuesto semanal conjunto",
                }.get(reason, "El control de riesgo ha vetado la orden: " + reason),
            )
        return (
            price,
            gross,
            fee,
            asset,
            updates,
            core_depth,
            future,
            value(held + sign * units, book.mid),
            session,
            regime,
            aggregate_cents,
            limits,
            conversion,
        )

    def preview(self, market_key, side, quantity, *, automatic=False):
        if getattr(self.engine,"native_runtime",None) is not None:
            if automatic:raise Denied(409,"Native automatic route requires the native committee")
            return self.engine.native_runtime.manual_preview(market_key,side,quantity)
        units = self._digest_inputs(side, quantity)
        row, book = self.quote_book(market_key)
        now = self.engine.clock()
        with self._order_transaction() as db:
            price, gross, fee, *_, limits, conversion = self._terms(db, row, book, side, units, now, automatic=automatic)
            qid = secrets.token_hex(24)
            expiry = min(now + 25, book.ask_at + 60, book.bid_at + 60)
            db.execute("DELETE FROM market_quotes WHERE expires<?", (now - 60,))
            db.execute(
                "INSERT INTO market_quotes(id,market_key,side,units,price,expires) VALUES(?,?,?,?,?,?)",
                (qid, market_key, side, units, str(price), expiry),
            )
        return dict(
            market_key=market_key,
            side=side,
            quantity=str(D(units) / SCALE),
            price_chf=float(price),
            gross_chf=gross / 100,
            fee_chf=fee / 100,
            **({"campaign_limits":limits} if limits else {}),
            net_chf=(gross + (fee if side == "buy" else -fee)) / 100,
            quote_id=qid,
            expires_at=stamp(expiry),
            source=row["source"],
            fx_order=conversion,
        )

    def execute(
        self,
        market_key,
        side,
        quantity,
        request_id,
        quote_id,
        *,
        quantum_receipt=None,
        committee_receipt=None,
    ):
        if getattr(self.engine,"native_runtime",None) is not None:
            if quantum_receipt is not None or committee_receipt is not None:
                raise Denied(409,"Native automatic route requires the native committee")
            return self.engine.native_runtime.manual_execute(market_key,side,quantity,request_id,quote_id)
        units = self._digest_inputs(side, quantity)
        if (
            not isinstance(request_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", request_id)
            or not isinstance(quote_id, str)
            or not re.fullmatch("[a-f0-9]{48}", quote_id)
        ):
            raise Denied(400, "Identificador de orden o cotización inválido")

        def replay(db):
            old = db.execute(
                "SELECT * FROM market_fills WHERE request_id=?", (request_id,)
            ).fetchone()
            if not old:
                return None
            if (old["quote_id"], old["market_key"], old["side"], old["units"]) != (
                quote_id,
                market_key,
                side,
                units,
            ):
                raise Denied(409, "Identificador ya utilizado para otra orden")
            return json.loads(old["receipt"])

        with self.engine._conn() as db:
            old = replay(db)
            if old:
                return old
        row, book = self.quote_book(market_key)
        with self._order_transaction() as db:
            old = replay(db)
            if old:
                return old
            now = self.engine.clock()
            ticket = db.execute(
                "SELECT * FROM market_quotes WHERE id=?", (quote_id,)
            ).fetchone()
            if (
                not ticket
                or ticket["used"]
                or now >= ticket["expires"]
                or (ticket["market_key"], ticket["side"], ticket["units"])
                != (market_key, side, units)
            ):
                raise QuoteChanged(
                    409, "Esta propuesta ya no está disponible. Actualiza el precio."
                )
            budget_vote = committee_receipt if committee_receipt is not None else (quantum_receipt or {}).get("committee")
            price, gross, fee, asset, updates, core_depth, equity, exposure, risk_session, weekly, aggregate, limits, conversion = (
                self._terms(db, row, book, side, units, now, automatic=committee_receipt is not None or quantum_receipt is not None,
                            committee=budget_vote)
            )
            if (side == "buy" and price > D(ticket["price"])) or (
                side == "sell" and price < D(ticket["price"])
            ):
                raise QuoteChanged(409, "El precio ha empeorado. Solicita otra propuesta.")
            committee = committee_receipt
            if committee is None and isinstance(quantum_receipt, dict):
                committee = quantum_receipt.get("committee")
            if committee_receipt is not None:
                try:
                    valid = (
                        committee["asset"] == market_key
                        and committee["side"] == side
                        and committee["veto"] is False
                        and 0 < committee["factor"] <= 1
                        and committee["decision_at"] <= now < committee["expires_at"]
                        and committee.get("signal_cycle")
                        and committee.get("applied", 0) > 0
                    )
                    if quantum_receipt is None:
                        valid = (
                            valid
                            and committee.get("profile") == "committee_async_qpu"
                            and self.engine.registry.quantum_profile
                            == "committee_async_qpu"
                        )
                    valid = valid and committee.get("quantum_status") == (
                        "dictamen_fisico"
                        if quantum_receipt is not None
                        else "sin_dictamen_qpu"
                    )
                except KeyError, AttributeError, TypeError, ValueError:
                    valid = False
                if not valid:
                    raise Denied(
                        409,
                        "La orden carece de un dictamen de comité vigente para este instrumento",
                    )
            if committee_receipt is not None:
                current_result = getattr(
                    getattr(self.engine.registry, "physical", None),
                    "accepted_job",
                    None,
                )
                if current_result is not None:
                    job_id = current_result(
                        market_key, committee.get("input_hash"), now
                    )
                    if job_id and job_id != (quantum_receipt or {}).get("job_id"):
                        raise Denied(
                            409,
                            "IBM acaba de emitir un dictamen aplicable. La estrategia recalculará la cantidad.",
                        )
            if quantum_receipt is not None:
                try:
                    valid = (
                        quantum_receipt["physical"] is True
                        and quantum_receipt["asset"] == market_key
                        and quantum_receipt["job_id"]
                        and quantum_receipt["input_hash"]
                        and quantum_receipt["decision_at"]
                        <= now
                        < quantum_receipt["expires_at"]
                        and committee["veto"] is False
                        and 0 < committee["factor"] <= 1
                    )
                    target = D(str(quantum_receipt["target_pct"]))
                    # Cents are discrete. Allow one cent of valuation rounding only.
                    bound = D(equity) * target / 100
                    inside = (
                        exposure <= bound + 1
                        if side == "buy"
                        else exposure >= bound - 1
                    )
                    valid = valid and 0 <= target <= 100 and inside
                except KeyError, TypeError, ArithmeticError, ValueError:
                    valid = False
                if not valid:
                    raise Denied(
                        409,
                        "La orden carece de respaldo físico vigente para esa exposición",
                    )
            if side == "buy" and isinstance(committee,dict) and not getattr(self.engine, "autonomous_paper", False):
                proposed_weekly = committee.get("weekly_policy")
                if proposed_weekly is not None and proposed_weekly != weekly:
                    denial = Denied if weekly and not weekly["allow"] else weekly_budget.PolicyChanged
                    raise denial(409, "Cambió la política semanal desde la preselección. Se reevaluará la compra.")
                if weekly is not None:
                    at_commit = self.engine.clock()
                    active_weekly = weekly_budget.effective(db, self.engine.diversified, row["base"], row.get("asset_class"),
                                                           at_commit, committee, market_key, market=row, book=book)
                    if active_weekly and not active_weekly["allow"]:
                        raise Denied(409, "Cambió la política semanal durante la ejecución. Se reevaluará la compra.")
                    if active_weekly != weekly:
                        raise weekly_budget.PolicyChanged(409, "Cambió la política semanal durante la ejecución. Se reevaluará la compra.")
                    committee = {**committee, "weekly_policy": weekly}
                    if quantum_receipt is not None:
                        quantum_receipt = {**quantum_receipt, "committee": committee}
                from paper_trading.entry_calibration import admission_state
                calibration=getattr(self.engine,"entry_calibration",None)
                try:
                    authority=calibration.published(self.engine.clock()) if calibration else admission_state({})
                except sqlite3.Error as exc:
                    raise Denied(409,"No se pudo verificar el límite de calibración de esta compra") from exc
                pilot=authority["max_asset_pct"]
                if not authority["buys_allowed"]:
                    raise Denied(409,"Las compras automáticas están en protección por la calibración")
                if weekly and weekly.get("budget_mode") == "validated":
                    pilot = None
                if pilot is not None and 100*aggregate>D(equity)*D(str(pilot)):
                    raise Denied(409,"La posición agregada del activo superaría el límite piloto de calibración")
                sizing={**committee.get("calibration_sizing",{}),"mode":authority["status"],
                        "commit_max_asset_pct":pilot,"commit_exposure_chf":float(aggregate/100),
                        "commit_projected_equity_chf":equity/100,"commit_block":authority.get("block")}
                committee={**committee,"calibration_sizing":sizing}
                if quantum_receipt is not None:
                    quantum_receipt={**quantum_receipt,"committee":committee}
            readings = committee.get("provider_measurements",[]) if isinstance(committee,dict) else []
            photonic = committee.get("belenos") if isinstance(committee,dict) else None
            status_at = self.engine.clock()
            if committee is not None and paper_limits.strict(self.engine):
                ibm_ok = bool(quantum_receipt and quantum_receipt.get("physical")
                              and quantum_receipt.get("job_id") == self.engine.registry.physical.accepted_job(
                                  market_key,committee.get("input_hash"),status_at))
                if paper_limits.quorum(readings,ibm_ok)["missing"]:
                    raise Denied(409,"Faltan dictámenes físicos obligatorios para esta orden automática.")
            for reading in readings:
                bound = D(equity) * D(str(reading["target_pct"])) / 100
                if (reading["instrument"] != market_key or reading["side"] != side
                    or not reading["received"] <= status_at < reading["expires"]
                    or (side == "buy" and exposure > bound + 1)
                    or (side == "sell" and exposure < bound - 1)):
                    raise Denied(409,"La orden supera el objetivo de la QPU o el dictamen ha caducado.")
            if committee is not None and getattr(self.engine,"autonomous_paper",False):
                from backend.qwen_peer import pretrade_enabled
                from paper_trading.qwen_execution import grant_coverage, journal_matches
                if pretrade_enabled(self.engine.directory):
                    grant = committee.get("qwen_final") or {}
                    try:
                        verified = journal_matches(self.engine.directory, request_id, grant, report_read_errors=True)
                    except (sqlite3.Error, OSError) as exc:
                        raise Denied(503, "El HP no pudo leer el diario de autorizaciones al comprobar la orden.") from exc
                    if not verified:
                        raise Denied(409, "El diario no acredita esta autorización como la vigente para la orden.")
                    commit_at = self.engine.clock()
                    if not book.current(commit_at):
                        raise QuoteChanged(409, "Venció la vigencia del libro de precios antes de registrar la operación.")
                    if commit_at >= ticket["expires"]:
                        raise QuoteChanged(409, "Venció la cotización de esta orden antes de registrarla.")
                    state, reason = grant_coverage(grant, market_key, side, str(D(units)/SCALE), gross, fee, commit_at)
                    if state in ("quote_changed", "expired"):
                        raise QuoteChanged(409, reason)
                    if state != "valid":
                        raise Denied(409, reason)
                    now = self.engine.clock()
                    if not book.current(now) or now >= min(ticket["expires"], grant["pretrade_consensus"]["expires"]):
                        raise QuoteChanged(409, "La cotización o la autorización vencieron durante la comprobación final.")
            # Manual and autonomous paths must both revalidate at the actual
            # accounting boundary, including the last authorizations observed.
            from paper_trading.order_contract import commit_error
            commit_at=self.engine.clock()
            proof=((committee or {}).get("qwen_final") or {}).get("pretrade_consensus") or {}
            signal_end=(committee or {}).get("expires_at")
            deadlines=[r.get("expires") for r in readings]
            if quantum_receipt is not None:deadlines.append(quantum_receipt.get("expires_at"))
            if signal_end is not None:deadlines.append(signal_end)
            deadlines=[x for x in deadlines if x is not None]
            if commit_error(book,commit_at,quote_expires=ticket["expires"],
                    signal_expires=min(deadlines) if deadlines else None,
                    grant_issued=proof.get("finished"),grant_expires=proof.get("expires")):
                raise QuoteChanged(409,"La cotización o la autorización ha caducado antes de registrar la orden.")
            now=commit_at
            sign = 1 if side == "buy" else -1
            risk_session.observe(equity, now).save(db)
            db.execute(
                "UPDATE wallet SET units=units-? WHERE asset='CHF'",
                (sign * gross + fee,),
            )
            db.execute("INSERT OR IGNORE INTO wallet VALUES(?,0)", (asset,))
            db.execute(
                "UPDATE wallet SET units=units+? WHERE asset=?", (sign * units, asset)
            )
            record_mark(db, row, book, now)
            db.executemany(
                "INSERT OR REPLACE INTO market_used_levels VALUES(?,?,?,?,?,NULL)",
                updates,
            )
            db.execute("DELETE FROM market_used_levels WHERE withdrawn<?", (now - 60,))
            if core_depth:
                v2_liquidity.spend(
                    db, asset, side, book.ask if side == "buy" else book.bid, now
                )
            origin = "automatic" if committee is not None else "manual"
            held_after = db.execute("SELECT units FROM wallet WHERE asset=?", (asset,)).fetchone()[0]
            weekly_budget.record_fill(db, asset=asset, route=market_key if origin=="automatic" else None,
                                      side=side, prior_units=held_after-sign*units, units=units,
                                      gross=gross, fee=fee, now=now, market=row)
            if limits and committee is not None:
                committee=dict(committee,campaign_limits=limits)
            receipt = dict(
                id="M-" + request_id,
                order_id="M-" + request_id,
                market_key=market_key,
                asset=row["base"],
                **({"campaign_limits":limits} if limits else {}),
                quote_currency=row.get("quote"),
                **({"cost_schedule":describe(entry_reserve(row))} if all(row.get(k) for k in ("venue","base","quote")) else {}),
                side=side,
                quantity=str(D(units) / SCALE),
                price_chf=float(price),
                gross_chf=gross / 100,
                fee_chf=fee / 100,
                execution_legs=2 if row.get("fx_depth") else 1,
                net_chf=(gross + (fee if side == "buy" else -fee)) / 100,
                quote_id=quote_id,
                expires_at=stamp(ticket["expires"]),
                at=stamp(now),
                received_at=stamp(book.received_at),
                bid=float(book.bid),
                ask=float(book.ask),
                bid_at=stamp(book.bid_at),
                ask_at=stamp(book.ask_at),
                source=row["source"],
                execution="paper",
                origin=origin,
                status="filled",
                cycle=None,
                quantum=quantum_receipt,
                committee=committee,
                **({"belenos":photonic} if photonic else {}),
                **({"provider_measurements":readings} if readings else {}),
                quantum_status=(
                    "dictamen_fisico" if quantum_receipt or readings else "sin_dictamen_qpu"
                )
                if origin == "automatic"
                else None,
                spread_chf=float(D(units) / SCALE * (book.ask - book.bid) / 2),
                slippage_chf=float(
                    D(units)
                    / SCALE
                    * abs(price - (book.ask if side == "buy" else book.bid))
                ),
                book=book.record(),
                native_book=row["native_depth"],
                fx_book=row.get("fx_depth"),
                fx_order=conversion,
            )
            db.execute(
                "INSERT INTO market_fills VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    request_id,
                    quote_id,
                    market_key,
                    asset,
                    side,
                    units,
                    gross,
                    fee,
                    now,
                    origin,
                    json.dumps(receipt, allow_nan=False),
                ),
            )
            db.execute("UPDATE market_quotes SET used=1 WHERE id=?", (quote_id,))
            for reading in readings:
                paper_limits.record(db,reading,status_at,receipt["quantity"],receipt["order_id"])
            return receipt

    def refresh_marks(self):
        pending={}
        for key in self.held_keys():
            if self.stop_event.is_set():
                break
            try:
                row, book = self.quote_book(key)
                with self.engine._conn(True) as db:
                    now = self.engine.clock()
                    held = db.execute(
                        """SELECT 1 FROM market_instruments JOIN wallet ON asset=wallet_asset
                           WHERE market_key=? AND units>0""", (key,)
                    ).fetchone()
                    if held and book.current(now):
                        record_mark(db, row, book, now)
                        valuation_marks.current_rest(db,row,book,now)
            except valuation_marks.StaleValuationInput as err:
                pending[key]=err
            except Denied, OSError, ValueError:
                continue
        now=self.engine.clock()
        if pending and not self.stop_event.is_set() and now>=self.next_valuation_snapshot:
            self.next_valuation_snapshot=now+30
            marks=valuation_marks.recover(pending,self.valuation_snapshots,self.engine.clock)
            if marks and not self.stop_event.is_set():
                with self.engine._conn(True) as db:
                    for mark in marks:
                        valuation_marks.record(db,mark,self.engine.clock())

    def start(self):
        if self.thread and self.thread.is_alive():
            return

        def loop():
            while not self.stop_event.wait(15):
                self.refresh_marks()

        self.thread = threading.Thread(
            target=loop, name="qunbit-market-valuation", daemon=True
        )
        self.thread.start()

    def close(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=5)
