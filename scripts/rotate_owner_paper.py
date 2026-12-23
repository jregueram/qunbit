"""Explicit, offline owner-only paper rollover. A normal service start never calls this."""
import argparse
import json
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
import time
from uuid import UUID, uuid4

from backend.authority import exclusive
from paper_trading.native_cutover_preflight import fingerprint, read_snapshot
from paper_trading.native_epoch_authorization import NativeRehearsalAuthority
from paper_trading.native_epoch_execution import NativeEpochExecutor, replay_integrity
from paper_trading.native_epoch_rehearsal import _install_epoch
from paper_trading.native_owner_activation import admit
from scripts.native_owner_cutover import fresh_plan, require, save, sha
from scripts.specialized_maintenance import specialized_operation


def genesis(path, archive_dir, expected, request, *, capital="100.00"):
    require(admit(path), "owner_operational_paper_required")
    require(str(UUID(request)) == request and re.fullmatch(r"[a-f0-9]{64}", expected), "invalid_rollover_identity")
    archive_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        epoch, old = NativeEpochExecutor.epoch(db)
        if old.get("rollover_request") == request and old.get("previous_owner_epoch") == expected:
            return dict(status="already_committed", epoch=epoch, start=old["at"])
        require(epoch == expected, "owner_rollover_epoch_changed")
        previous = replay_integrity(db, epoch, old)
        require(not NativeEpochExecutor.control(db, epoch), "owner_stop_active")
        require(not previous["positions"] and not db.execute(
            "SELECT 1 FROM native_order_tickets WHERE used=0 LIMIT 1").fetchone(), "owner_rollover_not_flat")
        last = db.execute("SELECT COALESCE(MAX(id),0) FROM native_runtime_cycles").fetchone()[0]
        archive = archive_dir / (request + "-" + uuid4().hex + ".sqlite3")
        with closing(sqlite3.connect(archive)) as backup:
            db.backup(backup)
            require(backup.execute("PRAGMA quick_check").fetchall() == [("ok",)], "archive_integrity")
            require(replay_integrity(backup, epoch, old) == previous, "archive_reconciliation")
    digest = sha(archive)
    # Store only verified closed inventory. The active epoch is excluded by the reader.
    from paper_trading.market_feedback119 import closed
    memory=path.parent/"owner-closed119.json"
    previous_rows=json.loads(memory.read_bytes()) if memory.exists() else []
    history=[x for x in previous_rows if x["epoch"]!=epoch]
    with closing(sqlite3.connect(archive.resolve().as_uri()+"?mode=ro",uri=True)) as prior:
        history.extend(closed(json.loads(r[0]) for r in prior.execute("SELECT receipt FROM native_order_fills ORDER BY rowid")))
    save(memory,history)
    source = read_snapshot(path)
    plan = fresh_plan(source, path, time.time(), capital=capital)
    plan.pop("plan_sha256")
    # Reuse only reconciled lots. The editable archive is never a risk input.
    from paper_trading import usd139
    if usd139.enabled(old):
        plan["cash_mode"]=usd139.MODE
        inherited=old.get("recent_closed32",[])
        current=[x for x in history if x["epoch"]==epoch]
        plan["recent_closed32"]=[x for x in inherited+current
            if x["currency"]=="USD" and 0<=plan["at"]-x["at"]<=86400]
    approval=path.parents[2]/".tools"/"approved-android.json"
    if approval.is_file():
        import json as codec
        command=codec.loads(approval.read_bytes()).get("owner_rollover") or {}
        if command.get("request_id")==request and command.get("expected_epoch")==expected and command.get("usd_on_demand") is True:
            from paper_trading.usd139 import MODE
            plan["cash_mode"]=MODE
    high_water = max(last, old.get("previous_cycle_high_water", 0))
    registry = path.parent/"agents.sqlite3"
    if registry.exists():
        with closing(sqlite3.connect(registry.resolve().as_uri()+"?mode=ro", uri=True)) as agents:
            for table in ("cycles", "committee_reports"):
                mark = agents.execute("SELECT MAX(CAST(cycle AS INTEGER)) FROM " + table +
                                      " WHERE cycle<>'' AND cycle NOT GLOB '*[^0-9]*'").fetchone()[0]
                high_water = max(high_water, mark or 0)
    plan.update(previous_owner_epoch=epoch, previous_native_cycle=last, previous_cycle_high_water=high_water,
                rollover_request=request, previous_archive_sha256=digest)
    plan["plan_sha256"] = fingerprint(plan)
    activation = dict(kind="owner_operational_paper_v1", scope="owner", mode="paper", owner_reset=True,
                      source_sha256=source["source_sha256"], plan_sha256=plan["plan_sha256"],
                      backup_sha256=digest, at=plan["at"])
    _install_epoch(path, source, plan, activation=activation, clock=time.time)
    authority = NativeRehearsalAuthority(path, account_scope="owner", clock=time.time)
    proof = authority.executor.verify()
    with authority.executor.transaction(write=False) as db:
        balances = db.execute("SELECT venue,currency,amount FROM native_cash").fetchall()
        counts = {name: db.execute("SELECT COUNT(*) FROM " + name).fetchone()[0] for name in
                  ("native_order_fills","native_order_tickets","native_order_lifecycle","native_positions",
                   "native_manual_authorizations","native_depth_usage","native_order_terminal","native_runtime_cycles")}
    view = authority.portfolio_view(account_scope="owner", marks={}, usdt_usd=None)
    require(balances == [("kraken","USD",capital)] and not any(counts.values()), "genesis_inventory")
    require(view["equity_usd"] == capital and view["cash_usd_mark"] == capital, "genesis_cash")
    result = dict(status="committed",epoch=authority.epoch_sha,previous=previous,archive=str(archive),
                  archive_sha256=digest,start_utc=datetime.fromtimestamp(plan["at"],timezone.utc).isoformat(),
                  cash=balances,proof=proof,counts=counts,fees=view["fees_by_currency"],
                  pnl=view["pnl_since_cutover_usd"],open_pnl=view["open_liquidation_profit_usd"])
    save(archive_dir/(request+".json"), result)
    return result


def rotate(root, expected, request):
    data = root/"data/qunbit-v02"
    with specialized_operation(data/"maintenance-coordination","owner-paper-rollover",owner_manual=True) as gate:
        require(gate.acquired, gate.reason)
        with exclusive(data), exclusive(data/"automatic-authority"):
            return genesis(data/"paper_v2.sqlite3",root/"work-handoff/owner-campaign-archives",expected,request)


if __name__ == "__main__":
    import json
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-owner-epoch",required=True)
    parser.add_argument("--request-id",required=True)
    args = parser.parse_args()
    print(json.dumps(rotate(Path(__file__).resolve().parents[1],args.expected_owner_epoch,args.request_id)))
