"""Read-only, account-local migration input from the actual community ledger."""
from collections import defaultdict
from paper_trading.native_cutover_preflight import CutoverError,fingerprint

def require(ok,reason):
    if not ok:raise CutoverError(reason)

def source(community,user):
    with community.db() as db:
        db.execute("BEGIN")
        return source_in_transaction(community,db,user)

def source_in_transaction(community,db,user):
    investor=user["id"]
    require(type(investor) is int and investor>0 and db.in_transaction,"invalid_member_scope")
    row,pending=community.capital_state(db,investor)
    require(not pending,"member_capital_not_chosen")
    from backend.community import INITIAL_CENTS
    capital=row["initial_cents"] if row["initial_cents"] is not None else INITIAL_CENTS
    allocations=[dict(r) for r in db.execute(
        "SELECT id,request,market_cycle,asset,percent,at FROM allocations WHERE investor=? ORDER BY id",(investor,))]
    trades=[dict(r) for r in db.execute(
        "SELECT t.id,t.allocation,t.asset,t.side,t.units,t.price,t.gross_cents,t.fee_cents,t.book,t.source,t.at "
        "FROM trades t JOIN allocations a ON a.id=t.allocation WHERE a.investor=? ORDER BY t.id",(investor,))]
    observations=[dict(r) for r in db.execute(
        "SELECT at,equity FROM member_equity_observations WHERE investor=? ORDER BY at",(investor,))]
    cash=capital;held=defaultdict(int)
    for t in trades:
        require(t["side"] in ("buy","sell") and type(t["units"]) is int and t["units"]>0
                and type(t["gross_cents"]) is int and t["gross_cents"]>0
                and type(t["fee_cents"]) is int and t["fee_cents"]>=0,"invalid_member_trade")
        sign=1 if t["side"]=="buy" else -1
        cash-=sign*t["gross_cents"]+t["fee_cents"]
        held[t["asset"]]+=sign*t["units"]
        require(cash>=0 and held[t["asset"]]>=0,"member_negative_history")
    positions={a:q for a,q in held.items() if q}
    actual={row["asset"]:row["units"]} if row["units"] else {}
    require(cash==row["cash"] and positions==actual,"member_ledger_mismatch")
    data=dict(schema=1,account_scope="member:"+str(investor),legacy_reference="CHF",
              initial_minor=capital,cash_minor=cash,positions=positions,
              allocations=allocations,trades=trades,observations=observations)
    return dict(kind="member_source_reconciled_not_cutover_approval",source=data,
                source_sha256=fingerprint(data),trade_count=len(trades),
                allocation_count=len(allocations),remaining_gates=[
                    "verified_native_market_mapping","fresh_conversion_and_custody",
                    "member_risk_and_execution","atomic_activation"])
