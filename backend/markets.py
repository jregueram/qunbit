"""Screen independent venue snapshots. Shortlists are research input, not orders."""

from concurrent.futures import ThreadPoolExecutor, wait
import gzip
import hashlib
import json
from pathlib import Path
import threading
import time
import unicodedata

from backend.batch_market_model import observe as screen_batch, research_priority
from backend.market_sources import QUOTES, URLS, catalogue, fetch, quotes
from paper_trading.v2_sizing import FEE, SLIPPAGE
from paper_trading.entry_fees import entry_reserve

INTERVAL = 30
PUBLISH_BUDGET = 5.0
FRESH = 90
PAGE = 35
COST_SELL = (1 - float(SLIPPAGE)) * (1 - float(FEE))
COST_BUY = (1 + float(SLIPPAGE)) * (1 + float(FEE))


def fold(value):
    return "".join(
        c
        for c in unicodedata.normalize("NFKD", value.casefold())
        if not unicodedata.combining(c)
    )


def market_status(row, now):
    if row.get("status") in ("reference", "closed", "clock_skew"):
        return row["status"]
    received, expires = row.get("received_at"), row.get("expires_at")
    if (
        not isinstance(received, (int, float))
        or not isinstance(expires, (int, float))
        or not received <= now < expires
    ):
        return "stale"
    return row.get("status", "observed")


def classify(row, previous, source_at, received, *, reserve_entry_fees=False, native_settlement=False):
    bid, ask = row["bid"], row["ask"]
    spread = (
        10000 * (ask - bid) / ((bid + ask) / 2) if bid and ask and ask >= bid else None
    )
    score = down = None
    elapsed = None
    if (
        previous
        and previous.get("ask")
        and previous.get("bid")
        and previous["bid"] <= previous["ask"]
        and bid
    ):
        elapsed = received - previous["received_at"]
        if (
            5 <= elapsed <= FRESH
            and 0 < source_at - previous["source_at"] <= FRESH
            and previous["received_at"] <= received
        ):
            # The first pass has no FX depth yet. Include the modelled charges
            # of the conversion; its observed spread is checked in the second pass.
            native=native_settlement and row.get("quote") in ("USD","USDT","EUR")
            settlement=row["quote"] if native else "CHF"
            legs = 1 if native or row.get("quote") == "CHF" else 2
            friction = (COST_SELL / COST_BUY) ** legs
            buy_friction = friction
            if reserve_entry_fees:
                # The same two quoted touches; change only the hurdle for opening risk.
                buy_friction = 1.0
                slip = float(SLIPPAGE)
                for bps, _ in entry_reserve(row,settlement=settlement):
                    fee = max(float(FEE),bps / 10000)
                    buy_friction *= (1-slip)*(1-fee)/((1+slip)*(1+fee))
            if native:
                # The funded venue holds its native quote currency; neither
                # opening nor closing this spot position requires an FX leg.
                friction=buy_friction
            score = 10000 * (bid / previous["ask"] * buy_friction - 1)
            if ask:
                down = 10000 * (previous["bid"] / ask * friction - 1)
    if spread is None:
        status, veto = "invalid_book", "Falta una horquilla válida"
    elif (
        row["venue"] == "alpaca_iex"
        and min(bid * (row.get("bid_size") or 0), ask * (row.get("ask_size") or 0))
        < 1000
    ):
        status, veto = (
            "low_depth",
            "Menos de 1.000 USD de nocional comprobado en alguna punta IEX",
        )
    elif row["venue"] != "alpaca_iex" and (
        row["quote_volume_24h"] is None or row["quote_volume_24h"] < 50000
    ):
        status, veto = (
            "low_volume",
            "Volumen inferior a 50.000 unidades cotizadas en 24 h",
        )
    elif spread > 75:
        status, veto = "wide_spread", "Diferencial superior a 75 puntos básicos"
    elif score is None:
        status, veto = "warmup", "Esperando otra observación del mismo instrumento"
    elif max(score, down if down is not None else score) <= 0:
        status, veto = (
            "below_cost",
            "El movimiento observado no cubrió los costes de ida y vuelta",
        )
    else:
        status, veto = "candidate", None
    key = row["market_key"]
    digest = hashlib.sha256(
        json.dumps(
            [
                key,
                source_at,
                received,
                bid,
                ask,
                previous.get("source_at") if previous else None,
                previous.get("ask") if previous else None,
                previous.get("bid") if previous else None,
                score,
                down,
                "native" if native_settlement else "legacy",
            ],
            allow_nan=False,
        ).encode()
    ).hexdigest()
    model = None
    if score is not None and down is not None and spread is not None:
        buy_cost = 10000 * (1 - bid / ask * buy_friction)
        sell_cost = 10000 * (1 - bid / ask * friction)
        model = screen_batch(previous, bid, ask, elapsed, buy_cost, sell_cost)
    return {
        **row,
        "batch_model": model,
        "screen_settlement":row["quote"] if native_settlement and row.get("quote") in ("USD","USDT","EUR") else "CHF",
        "source_at": source_at,
        "received_at": received,
        "expires_at": min(
            min(source_at, received) + FRESH, row.get("expires_at", float("inf"))
        ),
        "spread_bps": spread,
        "score_bps": score,
        "sell_score_bps": down,
        "rank_bps": max(score, down)
        if score is not None and down is not None
        else score,
        "research_signal": ("buy" if score > 0 and (down is None or score>=down) else "sell")
        if status == "candidate"
        else "watch",
        "comparison_s": elapsed,
        "status": status,
        "veto": veto,
        "manual_available": spread is not None,
        "manual_reason": None if spread is not None else veto,
        "input_hash": digest,
    }


class MarketUniverse:
    def __init__(self, directory, *, transport=fetch, clock=time.time, cross=None, reserve_entry_fees=False, native_settlement=False):
        self.path = Path(directory) / "market-universe.json.gz"
        self.stat_path = self.path.with_name("market-universe-counters.json")
        self.transport, self.clock, self.cross = transport, clock, cross
        self.reserve_entry_fees = reserve_entry_fees
        self.native_settlement = bool(native_settlement)
        self.catalogs = {}
        self.venues = {}
        self.meta = {}
        self.rows = []
        self.by_key = {}
        self.total_evaluations = self.batches = 0
        self.saved_at = 0
        self.rate = {}
        self.lock = threading.Lock()
        self.refresh_lock = threading.Lock()
        self._workers = None
        self._inflight = {}
        self.stop = threading.Event()
        self.thread = None
        self._restore()
        try:
            stats = json.loads(self.stat_path.read_text(encoding="utf-8"))
            if (
                stats["total"] >= self.total_evaluations
                and stats["batches"] >= self.batches
            ):
                self.total_evaluations, self.batches = stats["total"], stats["batches"]
                self.rate = stats["rate"]
                # After a crash the big cache may predate this count. Never count
                # the same server reply twice regardless of its arrival time.
                for venue, stamp in stats.get("watermarks", {}).items():
                    if venue in URLS:
                        self.meta.setdefault(venue, {})["source_at"] = stamp
        except OSError, ValueError, TypeError, KeyError:
            pass

    def _restore(self):
        if not self.path.is_file():
            return
        try:
            with gzip.open(self.path, "rb") as f:
                raw = f.read(32_000_001)
            if len(raw) > 32_000_000:
                return
            data = json.loads(raw)
            if data.get("schema") != 1:
                return
            self.venues = data["venues"]
            if bool(data.get("reserve_entry_fees")) != self.reserve_entry_fees:
                # Retain historical touches/counters. Reprice the next comparison
                # under the new rule before presenting a cached buy candidate.
                for rows in self.venues.values():
                    for row in rows.values():
                        if row.get("status") == "candidate" and row.get("research_signal") == "buy":
                            row.update(status="warmup",research_signal="watch",rank_bps=None,score_bps=None)
            if bool(data.get("native_settlement"))!=self.native_settlement:
                for rows in self.venues.values():
                    for row in rows.values():
                        # Preserve the last actual quote and its timestamps.
                        # Discard only model/ranking derived under a different currency.
                        if row.get("status") in ("candidate","below_cost"):
                            row.update(status="warmup",research_signal="watch",rank_bps=None,score_bps=None,
                                sell_score_bps=None,batch_model=None)
            self.meta = data["sources"]
            self.total_evaluations = data["total"]
            self.batches = data["batches"]
            self.rate = data.get("rate", {})
            self._index()
        except OSError, ValueError, TypeError, KeyError, EOFError:
            self.venues = {}
            self.meta = {}
            self.rows = []
            self.by_key = {}

    def _venue(self, venue, now):
        metadata = self.catalogs.get(venue)
        bytes_read = 0
        if not metadata or not 0 <= now - metadata[0] < 21600:
            raw, _, at, n = self.transport(URLS[venue][0])
            metadata = (at, catalogue(venue, raw))
            for item in metadata[1].values():
                item["catalog_observed_at"] = at
            self.catalogs[venue] = metadata
            bytes_read += n
        raw, source, received, n = self.transport(URLS[venue][1])
        if not received - FRESH <= source <= received + 2:
            raise ValueError("Fecha de respuesta fuera de vigencia")
        if source <= self.meta.get(venue, {}).get("source_at", 0):
            raise ValueError("Respuesta repetida")
        previous = self.venues.get(venue, {})
        processing = time.perf_counter()
        observed = quotes(venue, raw, metadata[1])
        rows = {
            r["market_key"]: classify(
                r, previous.get(r["market_key"]), source, received, reserve_entry_fees=self.reserve_entry_fees,
                native_settlement=self.native_settlement
            )
            for r in observed.values()
        }
        return rows, {
            "source_at": source,
            "received_at": received,
            "expires_at": min(source, received) + FRESH,
            "wire_bytes": bytes_read + n,
            "catalogue_count": len(metadata[1]),
            "observations": len(rows),
            "parse_and_classify_s": round(time.perf_counter() - processing, 6),
            "source_url": URLS[venue][1],
            "error": None,
        }

    def _cross(self, now):
        rows = {}
        for r in self.cross(now):
            previous = self.venues.get("cross", {}).get(r["market_key"])
            if (
                r["venue"] == "alpaca_iex"
                and r.get("manual_available")
                and r.get("source_at")
                and r["source_at"] <= r["received_at"] < r["expires_at"]
            ):
                if previous and r["source_at"] < previous["source_at"]:
                    r = {
                        **r,
                        "status": "stale",
                        "manual_available": False,
                        "manual_reason": "Fecha de plaza anterior a la última lectura",
                    }
                elif (
                    previous
                    and previous.get("input_hash")
                    and r["source_at"] == previous["source_at"]
                ):
                    r = {
                        **previous,
                        "expires_at": min(previous["expires_at"], r["expires_at"]),
                    }
                else:
                    prior = (
                        previous if previous and previous.get("input_hash") else None
                    )
                    r = classify(r, prior, r["source_at"], r["received_at"], reserve_entry_fees=self.reserve_entry_fees,
                                 native_settlement=self.native_settlement)
            rows[r["market_key"]] = {
                **r,
                "status": r.get("status") or ("veto" if r.get("veto") else "observed"),
            }
        return rows, {
            "received_at": now,
            "source_at": max(
                (r.get("source_at") or 0 for r in rows.values()), default=0
            ),
            "observations": len(rows),
            "error": None,
        }

    def _index(self):
        now = self.clock()
        by_key = {}
        grouped = {}
        for venue in (*URLS, "cross"):
            candidates = list(self.venues.get(venue, {}).values())
            if venue in QUOTES:
                candidates.sort(key=lambda r: QUOTES[venue].index(r["quote"]))
            for r in candidates:
                by_key[r["market_key"]] = r
                # Never pool prices or balances across venues. A colliding ticker is
                # suppressed in the headline count, even if it denotes a different token.
                base = (
                    ("spot", r["base"].upper())
                    if venue in QUOTES
                    else ("external", r.get("instrument_id") or r["market_key"])
                )
                grouped.setdefault(base, []).append(r)

        def rank(r):
            status = market_status(r, now)
            grade = {
                "candidate": 0,
                "below_cost": 1,
                "warmup": 2,
                "observed": 2,
                "low_volume": 3,
                "wide_spread": 4,
                "reference": 5,
                "closed": 6,
                "clock_skew": 7,
                "invalid_book": 8,
                "stale": 9,
            }.get(status, 8)
            # Retain catalogue priority on equal data. Scores always compare the
            # product to its own previous ask; they never combine two venues.
            score = -(r.get("rank_bps") or 0) if grade <= 1 else 0
            return grade, score

        self.rows = sorted(
            (min(options, key=rank) for options in grouped.values()),
            key=lambda r: (
                r.get("score_bps") is None,
                -(r.get("rank_bps") or 0),
                r["base"],
            ),
        )
        self.by_key = by_key

    def refresh(self):
        with self.refresh_lock:
            now = self.clock()
            started = time.monotonic()
            updates = {}
            errors = {}
            # A slow reference feed must not age out every spot book. Keep
            # at most one request per source, even across multiple timeouts.
            # A per-tick pool context would join its stragglers on __exit__.
            if self._workers is None:
                self._workers = ThreadPoolExecutor(max_workers=len(URLS)+1, thread_name_prefix="mercados")
            started_now = []
            for venue in list(URLS) + (["cross"] if self.cross else []):
                if venue not in self._inflight:
                    args = (self._cross, now) if venue == "cross" else (self._venue, venue, now)
                    future = self._workers.submit(*args)
                    self._inflight[venue] = future
                    started_now.append(future)
            if started_now:
                wait(started_now, timeout=PUBLISH_BUDGET)
            for venue, future in list(self._inflight.items()):
                if not future.done():
                    errors[venue] = "publication_timeout"
                    continue
                del self._inflight[venue]
                try:
                    rows, meta = future.result()
                    # Do not reset exchange timestamps or count expired late
                    # responses as fresh samples. Cross rows expire individually.
                    if venue != "cross" and self.clock() >= meta["expires_at"]:
                        errors[venue] = "expired_response"
                        continue
                    updates[venue] = rows, meta
                except (OSError, ValueError, KeyError, IndexError, TypeError, OverflowError,
                        ArithmeticError, RuntimeError, AttributeError) as exc:
                    errors[venue] = type(exc).__name__
            with self.lock:
                old_cross = self.venues.get("cross", {})
                for venue, (rows, meta) in updates.items():
                    self.venues[venue] = rows
                    self.meta[venue] = meta
                for venue, error in errors.items():
                    self.meta[venue] = {
                        **self.meta.get(venue, {}),
                        "error": error,
                        "failed_at": self.clock(),
                    }
                self._index()
                fresh_keys = {
                    r["market_key"]
                    for venue, (rows, _) in updates.items()
                    for r in rows.values()
                    if venue != "cross"
                    or (
                        r.get("input_hash")
                        and r.get("source_at")
                        and r["source_at"]
                        != old_cross.get(r["market_key"], {}).get("source_at")
                    )
                }
                evaluated = sum(r["market_key"] in fresh_keys for r in self.rows)
                self.total_evaluations += evaluated
                self.batches += bool(evaluated)
                at = self.clock()
                gap = at - self.rate.get("ended_at", at)
                self.rate = {
                    "ended_at": at,
                    "deferred_sources": sorted(k for k,reason in errors.items() if reason=="publication_timeout"),
                    "evaluated": evaluated,
                    "observed_products": len(fresh_keys),
                    "batch_model_observed": sum(bool(self.by_key[k].get("batch_model")) for k in fresh_keys),
                    "batch_model_scored": sum("net_bps" in (self.by_key[k].get("batch_model") or {}) for k in fresh_keys),
                    "compared_products": sum(
                        self.by_key[k].get("score_bps") is not None for k in fresh_keys
                    ),
                    "noncomparable_products": sum(
                        self.by_key[k].get("score_bps") is None for k in fresh_keys
                    ),
                    "download_and_screen_s": round(time.monotonic() - started, 4),
                    "cadence_s": round(gap, 3) if gap > 0 else None,
                    "per_elapsed_s": round(evaluated / gap, 2) if gap > 0 else None,
                }
                # Sum elapsed processing time across workers to keep this throughput
                # conservative and separate from the cadence of new observations.
                crypto = [meta for v, (_, meta) in updates.items() if v in URLS]
                duration = sum(m.get("parse_and_classify_s", 0) for m in crypto)
                self.rate["products_per_processing_s"] = (
                    round(sum(m["observations"] for m in crypto) / duration, 1)
                    if duration
                    else None
                )
            if evaluated:
                counters = dict(
                    total=self.total_evaluations,
                    batches=self.batches,
                    rate=self.rate,
                    watermarks={
                        v: self.meta[v]["source_at"]
                        for v in URLS
                        if self.meta.get(v, {}).get("source_at")
                    },
                )
                tmp = self.stat_path.with_suffix(".tmp")
                try:
                    tmp.write_text(
                        json.dumps(counters, allow_nan=False), encoding="utf-8"
                    )
                    tmp.replace(self.stat_path)
                except OSError:
                    pass
            if updates and (not self.saved_at or self.clock() - self.saved_at >= 300):
                snap = dict(
                    schema=1,
                    reserve_entry_fees=self.reserve_entry_fees,
                    native_settlement=self.native_settlement,
                    venues=self.venues,
                    sources=self.meta,
                    total=self.total_evaluations,
                    batches=self.batches,
                    rate=self.rate,
                )
                tmp = self.path.with_suffix(".tmp")
                try:
                    tmp.write_bytes(
                        gzip.compress(
                            json.dumps(
                                snap, allow_nan=False, separators=(",", ":")
                            ).encode(),
                            compresslevel=2,
                            mtime=0,
                        )
                    )
                    tmp.replace(self.path)
                    self.saved_at = self.clock()
                except OSError:
                    pass  # An unwritable research cache cannot interrupt the portfolio.

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop.clear()

        def loop():
            while not self.stop.is_set():
                self.refresh()
                self.stop.wait(INTERVAL)

        self.thread = threading.Thread(target=loop, daemon=True, name="qunbit-universo")
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join()
        with self.refresh_lock:
            if self._workers is not None:
                self._workers.shutdown(wait=False, cancel_futures=True)
                self._workers = None
                self._inflight = {k:v for k,v in self._inflight.items() if not v.cancelled()}

    def lookup(self, market_key, now=None):
        with self.lock:
            row = self.by_key.get(market_key)
        if not row:
            return None
        return self._view(row, self.clock() if now is None else now)

    def alternate_native_routes(self,base,venue,now):
        # Discovery only. A matching ticker still needs its own native forecast,
        # committee, book and venue-specific trading rules.
        with self.lock:
            rows=[r for r in self.by_key.values() if r.get("base")==base and r.get("venue")!=venue
                  and r.get("venue") in ("kraken","gate","mexc") and r.get("quote") in ("USD","USDT","EUR")]
        return [r for r in (self._view(item,now) for item in rows) if r.get("manual_available")]

    def native_reference(self,key,now):
        """Use verified identity/rules for held inventory or the valuation cross.
        A stale bulk ticker does not prove a fresh order book. The caller must
        obtain and validate a separate public L2 snapshot before any use.
        """
        with self.lock:
            row=self.by_key.get(key)
            row=dict(row) if row else None
            if key=="kraken:USDTZUSD" and (row is None or row.get("status")=="invalid_book"):
                # Only the online AssetPairs record can supply an identity here.
                # The bulk ticker is neither a settlement price nor a source of lots.
                return self._settlement_reference25(row,now)
        if not row or row.get("venue") not in ("kraken","gate","mexc"):return None
        if row.get("status") in ("closed","reference","clock_skew") or not row.get("manual_available"):return None
        seen=row.get("catalog_observed_at")
        if type(seen) not in (int,float) or not 0<=now-seen<21600:return None
        if row.get("market_key")!=key or row.get("quote") not in ("USD","USDT","EUR"):return None
        return row

    def _settlement_reference25(self, ticker, now):
        from paper_trading.native_currency import decimal
        meta=self.catalogs.get("kraken")
        if not meta:return None
        seen,items=meta
        if type(seen) not in (float,int) or not 0<=now-seen<21600:return None
        ref=items.get("USDTZUSD")
        identity=dict(market_key="kraken:USDTZUSD",venue="kraken",market_id="USDTZUSD",
                      base="USDT",quote="USD",asset_class="stablecoin",wsname="USDT/USD",
                      altname="USDTUSD",catalog_observed_at=seen)
        if not isinstance(ref,dict) or any(ref.get(k)!=v for k,v in identity.items()):return None
        if ticker is not None and any(ticker.get(k)!=v for k,v in identity.items()):return None
        try:
            for k in ("quantity_step","min_quantity","min_quote"):
                val=decimal(ref[k],positive=True)
                if ticker is not None and val!=decimal(ticker[k],positive=True):return None
                identity[k]=ref[k]
        except (KeyError,ValueError,ArithmeticError,TypeError):
            return None
        # An isolated copy. This never makes the missing ticker selectable,
        # and independently validated depth remains mandatory at settlement.
        return dict(identity,manual_available=True,status="settlement_metadata_only")

    def _view(self, row, now):
        status = market_status(row, now)
        if status == "stale":
            return {
                **row,
                "status": status,
                "manual_available": False,
                "manual_reason": "Cotización caducada. "
                + (row.get("manual_reason") or ""),
                "veto": "Cotización caducada",
            }
        return dict(row)

    def shortlist(self, now, limit=8, *, funded=None):
        with self.lock:
            products, batch = self.by_key, self.batches
        limit = max(0, min(50, limit))
        ordered = sorted(
            (r for r in products.values() if market_status(r, now) == "candidate"
               and (funded is None or (r.get("venue"),r.get("quote")) in funded)),
            key=lambda r: (-research_priority(r), -(r.get("rank_bps") or 0), r["market_key"]),
        )
        if len(ordered) <= limit:
            return [dict(r) for r in ordered]
        top = (limit + 1) // 2
        result = ordered[:top]
        groups = {}
        for r in ordered[top:]:
            groups.setdefault((r["venue"], r["asset_class"]), []).append(r)
        pools = [
            rows[batch % len(rows) :] + rows[: batch % len(rows)]
            for rows in groups.values()
        ]
        for offset in range(max(map(len, pools), default=0)):
            for pool in pools:
                if offset < len(pool) and len(result) < limit:
                    result.append(pool[offset])
            if len(result) == limit:
                break
        return [dict(r) for r in result]

    def research_rotation(self, now, limit=2, *, funded=None):
        """Reserve a turn for liquid pairs even when the last snapshot missed its cost hurdle."""
        with self.lock:
            products = self.by_key
        pool = sorted((r for r in products.values()
                       if market_status(r, now) == "below_cost" and r.get("manual_available")
                       and r.get("comparison_s") is not None
                         and (funded is None or (r.get("venue"),r.get("quote")) in funded)),
                      key=lambda r:r["market_key"])
        count = min(max(0,limit),len(pool))
        if not count:
            return []
        start = (int(now//60)*count) % len(pool)
        return [dict(pool[(start+i)%len(pool)], research_only_screen=True) for i in range(count)]

    def summary(self):
        now = self.clock()
        with self.lock:
            venues = {}
            for name in URLS:
                data = self.meta.get(name, {})
                current = (data.get("expires_at") or 0) > now and (
                    data.get("received_at") or 0
                ) <= now
                venues[name] = dict(
                    observations=data.get("observations", 0),
                    source_at=data.get("source_at"),
                    received_at=data.get("received_at"),
                    fresh=bool(current and data.get("observations")),
                    failed=bool(data.get("error")),
                )
            rows, products, rate, total = (
                self.rows,
                len(self.by_key),
                self.rate,
                self.total_evaluations,
            )
        fresh = [
            r
            for r in rows
            if market_status(r, now)
            not in ("stale", "closed", "clock_skew", "reference")
        ]
        return dict(
            distinct=len(rows),
            products=products,
            venues=venues,
            fresh=len(fresh),
            compared=sum(r.get("score_bps") is not None for r in fresh),
            references=sum(
                market_status(r, now) in ("reference", "clock_skew", "closed")
                for r in rows
            ),
            daily_compared=sum(
                r.get("comparison_horizon") == "daily_close"
                and r.get("session_change_pct") is not None
                for r in rows
            ),
            eligible=sum(
                r.get("status") in ("candidate", "below_cost", "warmup") for r in fresh
            ),
            candidates=sum(r.get("status") == "candidate" for r in fresh),
            rate=rate,
            total_evaluations=total,
        )

    def query(self, *, page=1, text="", category="all", status="all", view="assets"):
        now = self.clock()
        with self.lock:
            rows, sources = self.rows, self.meta.copy()
            batches, total = self.batches, self.total_evaluations
            all_products = self.by_key
            rate = self.rate
        needle = fold(text.strip())
        searched_venue = needle.partition(":")[0] if ":" in needle else None
        counts = {}
        kinds = set()
        found = []
        for r in rows:
            tag = market_status(r, now)
            counts[tag] = counts.get(tag, 0) + 1
            kinds.add(r["asset_class"])
        selection = (
            all_products.values()
            if view == "products"
            or searched_venue
            and any(v["venue"].lower() == searched_venue for v in all_products.values())
            else rows
        )
        for r in selection:
            tag = market_status(r, now)
            if category != "all" and r["asset_class"] != category:
                continue
            if status != "all" and tag != status:
                continue
            if needle and not any(
                needle in fold(str(r.get(k) or ""))
                for k in ("base", "market_key", "name", "venue", "quote")
            ):
                continue
            found.append(r)
        if view == "products":
            found.sort(
                key=lambda r: (
                    market_status(r, now) != "candidate",
                    r.get("rank_bps") is None,
                    -(r.get("rank_bps") or 0),
                    r["market_key"],
                )
            )
        pages = max(1, (len(found) + PAGE - 1) // PAGE)
        page = min(max(1, page), pages)
        return dict(
            distinct=len(rows),
            view=view,
            coverage=self.summary(),
            total_evaluations=total,
            batches=batches,
            rate=rate,
            by_status=counts,
            classes=sorted(kinds),
            observed_at=now,
            sources=sources,
            matches=len(found),
            page=page,
            pages=pages,
            rows=[self._view(r, now) for r in found[(page - 1) * PAGE : page * PAGE]],
        )
