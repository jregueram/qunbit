"""Measure the optional model overlay on post-decision books; never place orders."""
from contextlib import closing
from decimal import Decimal
import json
import sqlite3

from backend.identity import Denied
from backend.verdicts import readonly
from paper_trading.market_orders import check_market_lot
from paper_trading.qpu_forward import COOLDOWN, EXIT_GRACE, MAX_ATTEMPTS
from paper_trading.v2_sizing import amount, reserved_fee_cents

PROTOCOL = "specialist-postseal-book-v1"
ENTRY_WINDOW = 60
SCHEMA = """CREATE TABLE IF NOT EXISTS team_forward_books(
    signal TEXT PRIMARY KEY, market TEXT NOT NULL, sealed REAL NOT NULL, deadline REAL NOT NULL,
    ballot TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, last_try REAL NOT NULL DEFAULT 0,
    marked REAL, reason TEXT, book TEXT, capital INTEGER
) WITHOUT ROWID"""
INDEX = """CREATE INDEX IF NOT EXISTS team_forward_open ON team_forward_books(deadline,market)
           WHERE marked IS NULL"""


def install(db):
    from learning.team_candidate import register
    db.execute(SCHEMA)
    db.execute(INDEX)
    register(db)


def enroll(db, signal, market, sealed, due, ballot, candidate):
    # Also works when a pre-upgrade observer created the original database.
    from learning.team_candidate import save
    install(db)
    save(db, signal, sealed, candidate)
    # Store the whole issued receipt rather than infer model participation from a request.
    db.execute("""INSERT OR IGNORE INTO team_forward_books(signal,market,sealed,deadline,ballot)
                  VALUES(?,?,?,?,?)""", (signal, market, sealed, min(sealed + ENTRY_WINDOW, due),
                                         json.dumps(ballot, sort_keys=True)))


def claim(path, now):
    criteria = """marked IS NULL AND sealed<? AND deadline>=? AND attempts<? AND last_try<=?"""
    args = (now, now, MAX_ATTEMPTS, now - COOLDOWN)
    query = f"SELECT signal,market FROM team_forward_books WHERE {criteria} ORDER BY deadline,signal LIMIT 1"
    with closing(sqlite3.connect(path, timeout=0.25)) as db, db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='team_forward_books'").fetchone():
            return None
        if not db.execute(query, args).fetchone():
            return None
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(query, args).fetchone()
        if row and db.execute("""UPDATE forward_quote_budget SET last_try=? WHERE id=1 AND last_try<=?""",
                              (now, now-COOLDOWN)).rowcount:
            db.execute("UPDATE team_forward_books SET attempts=attempts+1,last_try=? WHERE signal=?",
                       (now, row[0]))
            return row[1]
    return None


def observe(db, wallet_path, key, meta, book, now):
    from paper_trading.entry_calibration import COST_EVIDENCE, clean_book, funds
    waiting = db.execute("""SELECT b.signal,b.sealed,p.units,p.facts FROM team_forward_books b
        JOIN entry_probes p USING(signal) WHERE b.marked IS NULL AND b.sealed<? AND b.deadline>=?
        AND b.market=? ORDER BY b.sealed,b.signal""", (now, now, key)).fetchall()
    if not waiting:
        return
    fresh = clean_book(key, meta, book, now)
    legs = 2 if fresh["fx_book"] else 1
    latest = max(x["received_at"] for x in (fresh["native_book"],fresh["fx_book"]) if x)
    with closing(readonly(wallet_path)) as wallet:
        for signal, sealed, units, raw in waiting:
            if not sealed < fresh["first_received"] <= latest <= now:
                continue
            facts = json.loads(raw)
            reason, capital = None, None
            item = dict(fresh)
            if facts.get("cost_evidence") != COST_EVIDENCE or facts["legs"] != legs:
                reason = "cost_basis_unverified"
            else:
                try:
                    fx = check_market_lot(meta, "buy", units)
                    if not funds(wallet, meta, book, "buy", units, fx):
                        reason = "insufficient_entry_depth"
                    else:
                        settled = Decimal(fx["settlement_chf"]) if fx else None
                        _, gross, _ = amount(book,"buy",units,legs=legs,settled_chf=settled)
                        fee = reserved_fee_cents(gross, facts["cost_schedule"]["per_side_bps"])
                        capital = gross + fee
                        item.update(gross_cents=gross, reserved_entry_fee_cents=fee, fx_order=fx)
                except Denied:
                    reason = "entry_lot_rejected"
            db.execute("""UPDATE team_forward_books SET marked=?,reason=?,book=?,capital=?
                          WHERE signal=? AND marked IS NULL""",
                       (now,reason,json.dumps(item,sort_keys=True),capital,signal))


def empty():
    from learning.team_candidate import empty as empty_candidate
    return dict(challenger=empty_candidate(),protocol=PROTOCOL, scope="paired_optional_model_overlay_representative_buys",
                status="awaiting_postseal_outcomes", opportunities=0,specialist=0,entry_books=0,
                priced=0,changed_decisions=0,changed_priced=0,missing_entry=0,missing_exit=0,
                pending=0,invalid_receipt=0,invalid_price=0,baseline_chf=None,committee_chf=None,
                incremental_chf=None,inference_cost_chf=None,after_compute_incremental_chf=None,
                compute_break_even_chf=None,positive_compute_cost_can_leave_gain=None,
                by_utc_day={}, models_seen={})


def result(db, now, since, *, on_pair=None):
    from agents.opportunity_routing import POLICY, hash_value
    from paper_trading.entry_calibration import COST_EVIDENCE
    data = empty()
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='team_forward_books'").fetchone():
        return data
    from learning import team_candidate
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='team_forward_registrations'").fetchone():
        activation=db.execute("SELECT activated FROM team_forward_registrations WHERE policy=? AND activated<=?",
                              (team_candidate.POLICY,now)).fetchone()
        data["challenger"]["activated_at"]=activation[0] if activation else None
    plans = team_candidate.load(db,since,now)
    rows = db.execute("""SELECT a.signal,a.proposed,a.sealed,a.opinion,a.committee_hash,p.due,p.exit_at,
            p.exit,p.reason,p.facts,b.sealed,b.deadline,b.ballot,b.marked,b.reason,b.book,b.capital
            FROM team_forward_books b JOIN team_forward_entries a USING(signal) JOIN entry_probes p USING(signal)
            WHERE a.policy=? AND p.representative=1 AND a.proposed=p.proposed AND a.sealed<=?
            AND a.proposed>=? ORDER BY a.sealed,a.signal""", (POLICY,now,since))
    baseline, committee = 0, 0
    from datetime import datetime, timezone
    for signal, proposed, sealed, vote, digest, due, exit_at, exit_raw, exit_reason, facts_raw, book_seal, deadline, ballot_raw, marked, entry_reason, entry_raw, capital in rows:
        data["opportunities"] += 1
        ballot = json.loads(ballot_raw)
        if (proposed > sealed or sealed >= due or book_seal != sealed or vote not in ("PASS","WAIT")
                or ballot.get("request_id") != signal or ballot.get("policy") != POLICY or ballot.get("opinion") != vote
                or ballot.get("digest") != digest or digest != hash_value({k:v for k,v in ballot.items() if k!="digest"})):
            data["invalid_receipt"] += 1
            continue
        plan = plans.get(signal)
        if plan:
            team_candidate.count(data["challenger"],plan)
        models = {part["model"] for part in ballot.get("participants",[]) if part.get("model")}
        data["specialist"] += bool(models)
        for name in models:
            data["models_seen"][name] = data["models_seen"].get(name,0) + 1
        data["changed_decisions"] += vote == "WAIT"
        if marked is None or marked > now:
            data["missing_entry" if now > deadline else "pending"] += 1
            continue
        if entry_reason or not capital:
            data["invalid_price"] += 1
            continue
        entry = json.loads(entry_raw)
        if not sealed < entry["first_received"] <= marked <= deadline:
            data["invalid_price"] += 1
            continue
        data["entry_books"] += 1
        if exit_at is None or exit_at > now:
            data["missing_exit" if now > due+EXIT_GRACE else "pending"] += 1
            continue
        outcome = json.loads(exit_raw or "{}")
        if (exit_reason or not marked < due <= outcome.get("first_received",0) <= exit_at <= due+EXIT_GRACE
                or json.loads(facts_raw).get("cost_evidence") != COST_EVIDENCE
                or not all(type(outcome.get(k)) is int for k in ("gross_cents","reserved_exit_fee_cents"))):
            data["invalid_price"] += 1
            continue
        net = outcome["gross_cents"] - outcome["reserved_exit_fee_cents"] - capital
        if plan:
            team_candidate.price(data["challenger"],plan,net)
        if on_pair is not None:
            on_pair(signal,net,capital,outcome["gross_cents"],sealed)
        kept = net if vote == "PASS" else 0
        data["priced"] += 1
        data["changed_priced"] += vote == "WAIT"
        baseline += net
        committee += kept
        date = datetime.fromtimestamp(proposed,timezone.utc).date().isoformat()
        bucket = data["by_utc_day"].setdefault(date,dict(priced=0,baseline_cents=0,committee_cents=0))
        bucket["priced"] += 1
        bucket["baseline_cents"] += net
        bucket["committee_cents"] += kept
    if data["priced"]:
        data.update(status="paired_probe_outcomes",baseline_chf=baseline/100,committee_chf=committee/100,
                    incremental_chf=(committee-baseline)/100,compute_break_even_chf=(committee-baseline)/100,
                    positive_compute_cost_can_leave_gain=committee>baseline)
    return data
