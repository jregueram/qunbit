"""Read-only preflight for an explicitly denominated native-currency cutover.

This is not a cutover authorization, a trading path, or a wallet writer.
Preserve the original funding, fills, positions and risk anchors in an auditable
source receipt; reject a ledger that cannot be replayed exactly.
"""
from collections import defaultdict
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

class CutoverError(ValueError):
    pass

def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)

def fingerprint(data):
    return sha256(canonical(data).encode("ascii")).hexdigest()

def _rows(db, sql):
    return [dict(row) for row in db.execute(sql)]

def _integer(value, field, positive=False):
    if type(value) is not int or value < 0 or (positive and value == 0):
        raise CutoverError("invalid_"+field)
    return value

def reconcile(snapshot):
    expected=defaultdict(int)
    # Zero-initialized assets may legitimately be present in the wallet.
    wallet={}
    for row in snapshot["wallet"]:
        key=row["asset"]
        if key in wallet:raise CutoverError("duplicate_wallet_asset")
        wallet[key]=_integer(row["units"],"wallet")
        expected[key]=0
    if "CHF" not in wallet:raise CutoverError("legacy_cash_missing")
    seen=set()
    for row in snapshot["funding"]:
        ident=row["id"]
        if ident in seen:raise CutoverError("duplicate_funding")
        seen.add(ident)
        if row["asset"] not in wallet:raise CutoverError("unknown_funding_asset")
        expected[row["asset"]]+=_integer(row["units"],"funding_units",True)
        _integer(row["value_cents"],"funding_value",True)
    for table,asset_field,id_field in (("fills","asset","id"),("market_fills","wallet_asset","request_id")):
        seen=set()
        for row in snapshot[table]:
            ident=row[id_field]
            if ident in seen:raise CutoverError("duplicate_"+table)
            seen.add(ident)
            key=row[asset_field]
            if key=="CHF" or key not in wallet:raise CutoverError("invalid_fill_asset")
            if row["side"] not in ("buy","sell"):raise CutoverError("invalid_fill_side")
            sign=1 if row["side"]=="buy" else -1
            q=_integer(row["units"],"fill_units",True)
            gross=_integer(row["gross"],"fill_gross",True)
            fee=_integer(row["fee"],"fill_fee")
            expected[key]+=sign*q
            expected["CHF"]-=sign*gross+fee
    if dict(expected)!=wallet:raise CutoverError("legacy_wallet_mismatch")
    # Keep market identities independent of ticker suffix heuristics.
    instruments={row["wallet_asset"]:row for row in snapshot["instruments"]}
    positions=[]
    for asset,units in sorted(wallet.items()):
        if not units or asset=="CHF":continue
        row=instruments.get(asset)
        if asset.startswith("@"):
            if not row or row["market_key"]!=asset[1:] or not row["label"]:
                raise CutoverError("missing_market_identity")
            positions.append({"legacy_asset":asset,"market_key":row["market_key"],"base":row["label"],"units":units,"scale":100000000})
        else:
            positions.append({"legacy_asset":asset,"market_key":None,"base":asset,"units":units,"scale":100000000})
    return {"legacy_cash_minor":wallet["CHF"],"positions":positions,
            "funding_count":len(snapshot["funding"]),"fill_count":len(snapshot["fills"])+len(snapshot["market_fills"])}

def snapshot_in_transaction(db):
    """Read the exact financial source on the caller's existing transaction.

    A cutover must compare the source and freeze its writers under the same
    BEGIN IMMEDIATE; a prior read-only receipt alone is not a write permit.
    """
    if not db.in_transaction:raise CutoverError("source_transaction_required")
    previous=db.row_factory
    db.row_factory=sqlite3.Row
    try:
        if db.execute("PRAGMA quick_check").fetchone()[0]!="ok":raise CutoverError("sqlite_integrity")
        data={
            "schema":1,"legacy_reference":"CHF",
            "wallet":_rows(db,"SELECT asset,units FROM wallet ORDER BY asset"),
            "funding":_rows(db,"SELECT * FROM funding ORDER BY id"),
            "fills":_rows(db,"SELECT * FROM fills ORDER BY id"),
            "market_fills":_rows(db,"SELECT * FROM market_fills ORDER BY request_id"),
            "instruments":_rows(db,"SELECT * FROM market_instruments ORDER BY wallet_asset"),
            "portfolio":_rows(db,"SELECT * FROM portfolio ORDER BY id"),
            "cycle":_rows(db,"SELECT id,at,source,books,equity FROM cycles ORDER BY id DESC LIMIT 1"),
        }
        if len(data["portfolio"])!=1 or len(data["cycle"])!=1:raise CutoverError("missing_risk_anchor")
        summary=reconcile(data)
        return {"kind":"source_reconciled_not_cutover_approval","source_sha256":fingerprint(data),
                "source":data,"reconciliation":summary,
                "remaining_gates":["fresh_executable_cash_conversion","native_market_identity_and_marks",
                    "explicit_venue_funding","risk_continuity","atomic_cutover_and_restart",
                    "owner_and_member_ledger_integration","full_regression_and_release"]}
    finally:
        db.row_factory=previous

def read_snapshot(path):
    path=Path(path).resolve(strict=True)
    if path.name!="paper_v2.sqlite3":raise CutoverError("unexpected_source")
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=3)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        return snapshot_in_transaction(db)
