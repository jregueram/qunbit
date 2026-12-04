"""Reconcile the decision side for every receipt in the frozen 18:22 paper snapshot."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from decimal import Decimal as D, InvalidOperation
import hashlib
import json
from pathlib import Path

from market_replay.episode_markouts import SNAPSHOT_SHA
from market_replay.holding_episodes import seconds
from paper_trading.v2_market import SCALE
from scripts.morning_paper import provenance, ro

EPSILON_S = .000001  # receipt.at is ISO-8601 rounded to microseconds
ROOT = Path(__file__).resolve().parents[1]
CORE = """SELECT f.*,c.id cid,c.at cycle_at,s.at scan_at,
                 json_extract(c.decisions,'$.'||f.asset) outcome,
                 json_extract(c.books,'$.'||f.asset) book,
                 json_extract(s.report,'$.'||f.asset||'.selected') chosen
          FROM fills f LEFT JOIN cycles c ON c.id=f.cycle LEFT JOIN scans s ON s.cycle=f.cycle
          WHERE f.id=? AND f.at<=?"""


def vote_status(vote, market, side, at):
    if not vote or any(vote.get(k) is None for k in ("asset", "side", "decision_at", "expires_at")):
        return "missing"
    if (vote["asset"], vote["side"]) != (market, side):
        return "identity_conflict"
    start, end = seconds(vote["decision_at"]), seconds(vote["expires_at"])
    if not start <= at < end:
        return "outside_valid_time"
    return "prior" if start < at else "same_instant"


def attempt_status(row, key, market, side, at):
    if row is None:
        return "missing"
    if (row["id"], row["market"], row["side"], row["status"]) != (key, market, side, "executed"):
        return "identity_or_status_conflict"
    delta = seconds(row["at"]) - at
    if abs(delta) <= EPSILON_S:
        return "within_one_microsecond"
    return "earlier" if delta < 0 else "later"


def core_selection(chosen, row, balance, side, at):
    if not chosen or row["cid"] is None or row["scan_at"] is None:
        return "missing"
    if (chosen.get("asset"),chosen.get("side"),row["outcome"]) != (balance,side,"filled"):
        return "conflict"
    if not row["cycle_at"] == row["scan_at"] <= at:
        return "clock_conflict"
    return "same_instant" if row["scan_at"] == at else "earlier"


def frozen_values_match(fill, row, balance, book):
    expected = (balance,row["side"],row["at"],row["units"],row["gross"],row["fee"],book)
    return expected == tuple(fill[key] for key in ("saldo","lado","hora","unidades_minimas","bruto_centimos",
                                                   "comision_centimos","libro_chf"))


def quote_side(book, side, price, at):
    if side not in ("buy", "sell"):
        return "invalid"
    if not book or any(book.get(k) is None for k in ("bid", "ask")):
        return "missing"
    try:
        bid, ask = (D(str(book[k])) for k in ("bid", "ask"))
    except InvalidOperation:
        return "invalid"
    if not (bid.is_finite() and ask.is_finite() and price.is_finite() and 0 < bid <= ask and price > 0):
        return "invalid"
    if (side == "buy" and price < ask) or (side == "sell" and price > bid):
        return "price_on_wrong_side"
    return "compatible_fresh" if provenance(book, at) is not None else "compatible_time_unverified"


def capture(snapshot_path, wallet, journal):
    contents = snapshot_path.read_bytes()
    if hashlib.sha256(contents).hexdigest() != SNAPSHOT_SHA:
        raise ValueError("Instantánea distinta del corte fijado")
    snapshot = json.loads(contents)
    fills = snapshot["recibos_normalizados"]
    keys = {(f["origen"], f["secuencia"]) for f in fills}
    cutoff = seconds(snapshot["corte_utc"])
    if len(keys) != 218 or len(keys) != len(fills):
        raise ValueError("No concilian las 218 secuencias")
    counts = defaultdict(Counter)
    lags = defaultdict(list)
    with closing(ro(wallet)) as db, closing(ro(journal)) as attempts:
        db.execute("BEGIN")
        attempts.execute("BEGIN")
        for f in fills:
            src, seq, side, at = (f[k] for k in ("origen","secuencia","lado","hora"))
            if src not in ("núcleo", "ampliados") or side not in ("buy", "sell") or not at <= cutoff:
                raise ValueError("Recibo ajeno al corte")
            group = counts[f"{src}/{side}"]
            group["receipts"] += 1
            is_core = src == "núcleo"
            row = (db.execute(CORE, (seq, cutoff)) if is_core else db.execute(
                "SELECT * FROM market_fills WHERE rowid=? AND at<=?", (seq, cutoff))).fetchone()
            if row is None:
                raise ValueError("Falta en el diario un recibo de la foto")
            raw = {} if is_core else json.loads(row["receipt"])
            book = json.loads(row["book"] or "null") if is_core else raw.get("book")
            balance = row["asset" if is_core else "wallet_asset"]
            if not frozen_values_match(f,row,balance,book):
                raise ValueError("El recibo y la instantánea difieren")
            group["matched_snapshot"] += 1
            if is_core:
                price = D(row["price"])
                chosen = json.loads(row["chosen"] or "null")
                check = core_selection(chosen,row,balance,side,at)
                group["scan_" + check] += 1
                chosen = chosen or {}
                for key, multiplier, database_key in (("quantity", SCALE, "units"), ("gross_chf",100,"gross"),
                                                       ("fee_chf",100,"fee")):
                    status = "missing" if key not in chosen else (
                        "match" if D(str(chosen[key]))*multiplier == row[database_key] else "different")
                    group[f"scan_{key}_{status}"] += 1
            else:
                market, request = row["market_key"], row["request_id"]
                if (raw.get("id") != "M-"+request or raw.get("order_id") != "M-"+request
                    or (raw.get("market_key"),raw.get("side"),raw.get("origin")) != (market,side,row["origin"])
                    or abs(seconds(raw["at"])-at) > EPSILON_S
                    or D(raw["quantity"])*SCALE != row["units"]
                    or D(str(raw["gross_chf"]))*100 != row["gross"] or D(str(raw["fee_chf"]))*100 != row["fee"]):
                    raise ValueError("El justificante de ejecución no coincide con el diario")
                price = D(str(raw["price_chf"]))
                group["receipt_values_match"] += 1
                group["origin_" + row["origin"]] += 1
                vote = raw.get("committee")
                verdict = vote_status(vote,market,side,at)
                group["vote_"+verdict] += 1
                if verdict in ("prior","same_instant"):
                    lags["vote_age_s"].append(at-vote["decision_at"])
                    lags["validity_left_s"].append(vote["expires_at"]-at)
                attempt = attempts.execute(
                    "SELECT id,market,side,status,at FROM attempts WHERE id=? AND at<=?", (request,cutoff)).fetchone()
                state = attempt_status(attempt,request,market,side,at)
                group["attempt_"+state] += 1
                if state in ("earlier","later","within_one_microsecond"):
                    lags["attempt_minus_fill_s"].append(attempt["at"]-at)
                    if verdict in ("prior","same_instant"):
                        offset = attempt["at"]-vote["decision_at"]
                        relation = ("same" if abs(offset)<=EPSILON_S else "before" if offset<0 else "after")
                        group["attempt_"+relation+"_vote_time"] += 1
            if not book or book.get("received_at") is None:
                group["book_without_receive_time"] += 1
            group["book_"+quote_side(book,side,price,at)] += 1
            # The extended receipt serializes the unit price as a float. Compare within
            # one cent against its gross, which was rounded to integer cents by the ledger.
            raw_cents = D(row["units"])*price*100/SCALE
            group["gross_within_cent" if abs(raw_cents-row["gross"]) <= D("1.00000001")
                  else "gross_price_conflict"] += 1
    return {"snapshot_sha256": SNAPSHOT_SHA, "cutoff_utc": snapshot["corte_utc"], "groups": dict(counts),
            "timing_ranges_seconds": {k: {"min":min(v),"max":max(v)} for k,v in lags.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, default=ROOT/"data/atribucion-cartera-rank-20261203-1822.json")
    parser.add_argument("--wallet", type=Path, default=ROOT/"data/qunbit-v02/paper_v2.sqlite3")
    parser.add_argument("--journal", type=Path, default=ROOT/"data/qunbit-v02/universe-strategy.sqlite3")
    args = parser.parse_args()
    print(json.dumps(capture(args.snapshot,args.wallet,args.journal),indent=2,sort_keys=True,ensure_ascii=False))


if __name__ == "__main__":
    main()
