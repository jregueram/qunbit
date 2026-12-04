"""First paired sizing per central hardware decision; observes the existing feed only."""

import json
import sqlite3
from contextlib import closing
from decimal import Decimal

from paper_trading.qpu_forward import ForwardStudy
from paper_trading.v2_market import BAR_SECONDS, PAIRS, SCALE, stamp
from paper_trading.v2_stream import PUBLIC_SOURCES


class CoreStudy:
    def __init__(self, path, clock):
        self.forward = ForwardStudy(path, clock, quote=None)
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS core_qpu_decisions(
                    job TEXT NOT NULL, asset TEXT NOT NULL, side TEXT NOT NULL, horizon INTEGER NOT NULL,
                    cycle INTEGER NOT NULL, facts TEXT NOT NULL,
                    PRIMARY KEY(job,asset,side), UNIQUE(asset,side,horizon)
                ) WITHOUT ROWID;
            """)

    def due(self, db, job, asset, side, now):
        horizon = int(now // BAR_SECONDS + 1) * BAR_SECONDS
        return not db.execute("""SELECT 1 FROM core_qpu_decisions
                                 WHERE asset=? AND side=? AND (job=? OR horizon=?)""",
                              (asset,side,job,horizon)).fetchone()

    @staticmethod
    def market(asset, book, source, universe, now):
        key = "kraken:" + PAIRS[asset]
        row = universe.lookup(key, now) if universe else None
        rules = {}
        if row and row.get("market_key") == key and row.get("base") == asset and row.get("quote") == "CHF":
            rules = {k:row.get(k) for k in ("quantity_step","min_quantity","min_quote","catalog_observed_at",
                                            "catalog_fee_bps")}
        market_source = "kraken · " + PAIRS[asset] if source in PUBLIC_SOURCES else source
        return dict(**rules,market_key=key,venue="kraken",base=asset,quote="CHF",source=market_source,
                    native_depth=book.record())

    def observe(self, db, books, source, universe, now):
        if source not in PUBLIC_SOURCES:
            return
        pending = db.execute("""SELECT DISTINCT market FROM physical_forward WHERE close_at BETWEEN ? AND ?
                                AND (entry_at IS NULL OR exit_at IS NULL)""",(now-60,now+BAR_SECONDS))
        assets = {"kraken:" + pair:asset for asset,pair in PAIRS.items()}
        for key, in pending.fetchall():
            asset = assets.get(key)
            if asset is None:
                continue
            book = books[asset]
            if book.received_at is not None and book.current(now):
                try:
                    prior = db.total_changes
                    self.forward.observe(db,key,self.market(asset,book,source,universe,now),book,now)
                    if db.total_changes > prior:
                        for sample in ("entry","exit"):
                            db.execute(f"""UPDATE physical_forward SET {sample}_book=json_set({sample}_book,'$.feed_source',?)
                                   WHERE market=? AND {sample}_at=? AND json_extract({sample}_book,'$.feed_source') IS NULL""",
                                       (source,key,now))
                except (KeyError,ValueError,TypeError,ArithmeticError) as err:
                    self.forward.failed(err,now)

    def record(self, db, cycle, asset, side, row, fp, now, book, source, universe, pair, decision):
        actual = "0"
        if decision == "filled":
            fill = db.execute("SELECT units FROM fills WHERE cycle=? AND asset=? AND side=?",(cycle,asset,side)).fetchone()
            actual = str(Decimal(fill[0])/SCALE)
        baseline = pair["quantity_without_qpu"]
        key = "kraken:" + PAIRS[asset]
        facts = dict(**pair,market_key=key,side=side,job_id=row["physical_job_id"],backend=row["physical_backend"],
                     input_hash=fp,known_at=stamp(row["physical_known_at"]),expires_at=stamp(row["physical_expires_at"]),
                     target_pct=row["physical_target_pct"],baseline_sizing_version=2,accepted=True,same_input=True,
                     decision_feed_source=source,
                     engine_reason=decision,quantity_after_qpu=actual,study_scope="core_intraday_conditional",
                     factual_fill_cycle=cycle if decision=="filled" else None)
        if actual == "0" and baseline in (None,"0"):
            facts["pair_status"] = "sin_cantidad_economica" if baseline == "0" else "sin_control_verificable"
        elif source not in PUBLIC_SOURCES:
            facts["pair_status"] = "fuente_de_mercado_no_publica"
        elif book.received_at is None or not book.current(now):
            facts["pair_status"] = "libro_sin_recepcion_vigente"
        else:
            facts["pair_status"] = "control_congelado" if baseline is not None else "sin_control_verificable"
        horizon = int(now // BAR_SECONDS + 1) * BAR_SECONDS
        if facts["pair_status"] == "control_congelado":
            # The physical journal's outcome names identify the filled / constrained arm.
            # engine_reason above preserves the actual disposition, including a committee veto.
            if decision == "filled":
                outcome = "ejecutada"
            elif side == "buy" and row["physical_target_pct"] == 0:
                outcome = "qpu_objetivo_cero"
            else:
                outcome = "objetivo_fisico_alcanzado"
            try:
                meta = self.market(asset,book,source,universe,now)
                self.forward.record(db,{**facts,"outcome":outcome},{"audit_depth":meta,"book":book},now)
            except (KeyError,ValueError,TypeError,ArithmeticError) as err:
                self.forward.failed(err,now)
                facts["pair_status"] = "libro_no_verificable"
        db.execute("INSERT OR IGNORE INTO core_qpu_decisions VALUES(?,?,?,?,?,?)",
                   (row["physical_job_id"],asset,side,horizon,cycle,json.dumps(facts)))
