"""Atomic owner paper migration: run only with both actual writer locks free.

The caller supplies no conversion numbers. Public L2, exact source replay,
risk anchors, backup and seal are obtained here. No funding or live orders.
"""
from pathlib import Path
from contextlib import closing,ExitStack
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D, ROUND_CEILING
from datetime import datetime,timezone
from types import SimpleNamespace
import hashlib,json,os,sqlite3,time
from urllib.request import urlopen
from urllib.error import HTTPError
from urllib.parse import urlencode
from backend.authority import exclusive
from backend.markets import MarketUniverse
from paper_trading.native_cutover_preflight import read_snapshot,fingerprint
from paper_trading.native_epoch_rehearsal import cash_conversion,_install_epoch
from paper_trading.native_cutover_plan import plan_cutover
from paper_trading.native_owner_activation import operational_path
from paper_trading.native_currency import NativeQuote,NativeInputError
from paper_trading.native_l2_depth88 import fetch_l2
from paper_trading.native_epoch_execution import minor
from paper_trading.v2_risk import recovery_policy

ROOT=Path(__file__).resolve().parents[1]
def sha(path):
    with path.open("rb") as f:return hashlib.file_digest(f,"sha256").hexdigest()
def save(path,data):
    from scripts.release_host import put
    put(path,json.dumps(data,sort_keys=True,indent=2,allow_nan=False).encode())
def require(ok,reason):
    if not ok:raise NativeInputError(reason)

def absent_mexc(source,key,clock):
    """Check exact provider responses. A stale ticker or timeout cannot quarantine."""
    require(key.startswith("mexc:"),"missing_non_mexc_market")
    symbol=key.partition(":")[2]
    import re
    require(re.fullmatch(r"[A-Za-z0-9_]{1,60}",symbol) is not None,"market_identity")
    def get(path,params):
        try:
            with urlopen("https://api.mexc.com"+path+"?"+urlencode(params),timeout=10) as f:
                return f.status,json.load(f)
        except HTTPError as exc:
            with exc:return exc.code,json.load(exc)
    status,info=get("/api/v3/exchangeInfo",{"symbol":symbol})
    depth_status,depth=get("/api/v3/depth",{"symbol":symbol,"limit":5})
    require(status==200 and info.get("symbols")==[] and depth_status==400 and depth.get("code")==-1121,
            "market_absence_not_confirmed")
    rows=[json.loads(r["receipt"]) for r in source["source"]["market_fills"] if r.get("market_key")==key]
    currencies={r.get("quote_currency") for r in rows}
    require(len(currencies)==1 and next(iter(currencies)) in ("USD","USDT"),"missing_historical_native_identity")
    return dict(kind="mexc_invalid_symbol",venue="mexc",market=key,quote=next(iter(currencies)),
                exchange_info_symbols=0,depth_code=-1121,observed_at=clock())

def make_plan(source,cat,clock=time.time,fetch=fetch_l2):
    keys=[p["market_key"] for p in source["reconciliation"]["positions"]]
    require(None not in keys,"legacy_market_mapping_missing")
    cross="kraken:USDCHF";pegkey="kraken:USDTZUSD"
    wanted=list(dict.fromkeys([*keys,cross,pegkey]))
    def catalogue():
        now=clock()
        return {key:cat.lookup(key,now) for key in wanted}
    rows=catalogue()
    if any(not r or r.get("manual_available") is not True or
           not 0<=clock()-r.get("catalog_observed_at",0)<21600 for r in rows.values()):
        cat.refresh();rows=catalogue()
    unpriced={}
    for key in list(rows):
        r=rows[key]
        if r and r.get("manual_available") is True:continue
        require(key in keys and key.startswith("mexc:"),"current_catalog_missing")
        unpriced[key]=absent_mexc(source,key,clock)
        del rows[key]
    with ThreadPoolExecutor(max_workers=min(8,len(rows))) as pool:
        books=dict(zip(rows,pool.map(lambda r:fetch(r,clock=clock),rows.values())))
    now=clock()
    b=books[cross]
    cross_quote=SimpleNamespace(venue=b.venue,market=b.market,base=b.base,currency=b.currency,book=b.top(now))
    fx=NativeQuote(books[pegkey].venue,pegkey,"USDT","USD",books[pegkey].top(now)).validate(now)
    marks={key:NativeQuote(books[key].venue,key,books[key].base,books[key].currency,books[key].top(now)).validate(now) for key in keys if key not in unpriced}
    cash=cash_conversion(source,rows[cross],cross_quote,now,depth=b)
    plan=plan_cutover(source,now=now,usd_chf=cross_quote,cash_receipt=cash,quotes=marks,
                      usdt_usd=fx,retain_positions=True,cash_depth=b,unpriced=unpriced)
    return plan,marks,fx

def seal_risk(path,plan):
    """Retain the already-authorized paper limits and the current UTC stop."""
    plan=dict(plan);risk=dict(plan["risk"])
    risk["paper_recovery_policy"]=recovery_policy(path.parent)
    day=datetime.fromtimestamp(plan["at"],timezone.utc).date().isoformat()
    rate=D(plan["legacy_cash_conversion"]["book"]["bid"])
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
        table=db.execute("SELECT 1 FROM sqlite_master WHERE name='risk_sessions'").fetchone()
        old=db.execute("SELECT day,high,stopped_at FROM risk_sessions WHERE day=?",(day,)).fetchone() if table else None
    if old:
        risk["session_anchor"]={"day":old[0],"high_usd_minor":minor(D(old[1])/100/rate),
                                "stopped_at":old[2]}
    plan["risk"]=risk
    plan.pop("plan_sha256");plan["plan_sha256"]=fingerprint(plan)
    return plan

def fresh_plan(source,path,now,*,capital="100.00"):
    """The owner requested a new independent USD paper campaign. No FX or sale."""
    from paper_trading.v2_sizing import MIN_FEE_CENTS
    if capital not in ("100.00","2000.00"): raise ValueError("paper_capital")
    minor_cap=int(D(capital)*100)
    r=source["reconciliation"];day=datetime.fromtimestamp(now,timezone.utc).date().isoformat()
    fee=str(D(MIN_FEE_CENTS)/100)
    output=dict(kind="native_owner_fresh_paper_v1",source_sha256=source["source_sha256"],
        reference="USD",crypto_reference="USDT",at=now,
        fee_minima={"USD":fee,"USDT":fee},balances=[{"venue":"kraken","currency":"USD","amount":capital}],
        positions=[],equity_usd_bid_mark=capital,equity_usd_liquidation=capital,
        exit_depth_shortfalls=[],history_mode="immutable_source_epoch",
        risk=dict(peak_usd_minor=minor_cap,day_open_usd_minor=minor_cap,
                  halted=bool(source["source"]["portfolio"][0]["halted"]),
                  new_buys_blocked=False,mark_type="cash_genesis",unpriced_markets=[],
                  paper_recovery_policy=recovery_policy(path.parent),
                  session_anchor=dict(day=day,high_usd_minor=minor_cap,stopped_at=None)),
        reset_event=dict(kind="owner_requested_new_paper_campaign",new_capital_usd=capital,
            previous_inventory=r["positions"],previous_fill_count=r["fill_count"],
            previous_cash_minor=r["legacy_cash_minor"],simulated_sales=False,history_retained=True))
    return dict(output,plan_sha256=fingerprint(output))

def migrate(path,*,clock=time.time,fresh_start=False):
    path=Path(path).resolve(strict=True)
    require(operational_path(path),"owner_activation_path")
    require(all(os.getenv(k,"paper")=="paper" for k in ("QUNBIT_MODE","INVEST_MODE")),"paper_mode_required")
    with ExitStack() as stack:
        if (path.parent/"maintenance-coordination/journal.sqlite3").is_file():
            from scripts.specialized_maintenance import specialized_operation
            gate=stack.enter_context(specialized_operation(path.parent/"maintenance-coordination",
                                      "native-owner-paper-cutover",owner_manual=True))
            require(gate.acquired,gate.reason)
        # The ordinary backend holds the first lock for its lifetime; Engine
        # holds the second. The caller must stop Qunbit before this operation.
        stack.enter_context(exclusive(path.parent))
        stack.enter_context(exclusive(path.parent/"automatic-authority"))
        source=read_snapshot(path)
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
            require(not db.execute("SELECT 1 FROM sqlite_master WHERE name='native_epoch'").fetchone(),"owner_epoch_already_exists")
        out=ROOT/"work-handoff"/("owner-native-cutover-"+str(int(clock())))
        out.mkdir(parents=True,exist_ok=False)
        backup=out/"paper_v2.sqlite3"
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=5)) as db,closing(sqlite3.connect(backup)) as dest:
            db.backup(dest)
            require(dest.execute("PRAGMA quick_check").fetchone()==("ok",),"owner_backup_integrity")
        require(read_snapshot(backup)["source_sha256"]==source["source_sha256"],"owner_backup_source_mismatch")
        backup_sha=sha(backup)
        if fresh_start:
            plan=fresh_plan(source,path,clock());marks={};fx=None
        else:
            cat=MarketUniverse(path.parent,reserve_entry_fees=True)
            plan,marks,fx=make_plan(source,cat,clock)
            plan=seal_risk(path,plan)
        activation=dict(kind="owner_operational_paper_v1",scope="owner",mode="paper",
                        source_sha256=source["source_sha256"],plan_sha256=plan["plan_sha256"],
                        backup_sha256=backup_sha,at=plan["at"],owner_reset=bool(fresh_start))
        save(out/"plan.json",plan)
        save(out/"activation.json",activation)
        state=_install_epoch(path,source,plan,activation=activation,clock=clock)
        from paper_trading.native_epoch_authorization import NativeRehearsalAuthority
        a=NativeRehearsalAuthority(path,account_scope="owner",clock=clock)
        proof=a.executor.verify()
        portfolio=a.portfolio_view(account_scope="owner",marks=marks,usdt_usd=fx)
        result={"status":state,"reference":"USD","crypto_reference":"USDT",
                "source_preserved":read_snapshot(path)["source_sha256"]==source["source_sha256"],
                "history_fills":source["reconciliation"]["fill_count"],"positions":len(plan["positions"]),
                "fresh_campaign":fresh_start,
                "archived_positions":len(source["reconciliation"]["positions"]),
                "simulated_sales":0,
                "opening_equity_usd":plan["equity_usd_bid_mark"],"balances":plan["balances"],
                "equity_usd":portfolio["equity_usd"],"risk":plan["risk"],"depth_shortfalls":plan["exit_depth_shortfalls"],
                "unpriced_markets":plan["risk"].get("unpriced_markets",[]),
                "valuation_complete":portfolio["valuation_fresh"],
                "known_subtotal_usd":portfolio.get("known_subtotal_usd"),
                "verification":proof,"backup":str(backup),"backup_sha256":backup_sha}
        save(out/"receipt.json",result)
        return result

if __name__=="__main__":
    import argparse
    parser=argparse.ArgumentParser()
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--activate-paper-owner",action="store_true")
    group.add_argument("--start-fresh-100-usd",action="store_true")
    args=parser.parse_args()
    print(json.dumps(migrate(ROOT/"data/qunbit-v02/paper_v2.sqlite3",fresh_start=args.start_fresh_100_usd),sort_keys=True),flush=True)
