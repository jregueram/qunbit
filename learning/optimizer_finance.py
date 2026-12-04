"""Read-only portfolio attribution from the authoritative paper fills and valuation history."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import statistics
import time

SCHEMA=(
"""CREATE TABLE IF NOT EXISTS finance_receipts(
 id TEXT PRIMARY KEY, digest TEXT NOT NULL, payload TEXT NOT NULL, at REAL NOT NULL, seq INTEGER NOT NULL)""",
"""CREATE TABLE IF NOT EXISTS finance_changes(
 seq INTEGER PRIMARY KEY, id TEXT NOT NULL, at REAL NOT NULL, prior TEXT, following TEXT, change TEXT)""",
"""CREATE TABLE IF NOT EXISTS finance_source(
 id INTEGER PRIMARY KEY CHECK(id=1), file_hash TEXT, funding TEXT NOT NULL, generated_at TEXT, size INTEGER)""",
"""CREATE TABLE IF NOT EXISTS finance_episodes(
 episode_id TEXT PRIMARY KEY, instrument TEXT, opened_at REAL, closed_at REAL, net_pnl_chf REAL, cost_basis_chf REAL)"""
)
ZERO=Decimal(0)
DAY=86400


def number(value):
    value=Decimal(str(value))
    if not value.is_finite():
        raise ValueError("Importe no finito")
    return value


def instant(value):
    if isinstance(value,str):
        date=datetime.fromisoformat(value)
        if date.tzinfo is None:
            raise ValueError("Fecha sin zona horaria")
        return date.timestamp()
    return float(number(value))


def money(value):
    return float(round(value,2)) if value is not None else None


def closed_episodes(db):
    for row in db.execute("""SELECT episode_id,instrument,opened_at,closed_at,net_pnl_chf,cost_basis_chf
                             FROM finance_episodes ORDER BY closed_at,episode_id"""):
        yield dict(zip(("episode_id","instrument","opened_at","closed_at","net_pnl_chf","cost_basis_chf"),row))


def ingest(db,path):
    raw=path.read_bytes()
    signature=hashlib.sha256(raw).hexdigest()
    prev=db.execute("SELECT file_hash,funding FROM finance_source WHERE id=1").fetchone()
    summary=dict(ledger_changed=False,added=0,modified=0,removed=0,unchanged_file=bool(prev and prev[0]==signature),sha256=signature)
    if summary["unchanged_file"]:
        return summary
    file=json.loads(raw)
    if file.get("mode")!="paper" or file.get("currency")!="CHF" or file.get("schema_version")!=1:
        raise ValueError("Exportación incompatible")
    rows=file["operations"]
    if len(rows)!=file["totals"]["operations"]:
        raise ValueError("El total difiere del número de recibos")
    existing=dict(db.execute("SELECT id,digest FROM finance_receipts"))
    seen=set()
    stamp=time.time()
    for seq,row in enumerate(rows):
        if row.get("execution")!="paper" or row["side"] not in ("buy","sell") or not row.get("id"):
            raise ValueError("Recibo incompleto o ejecución ajena al perfil paper")
        key=str(row["id"])
        if key in seen:
            raise ValueError("Identificador de operación duplicado")
        seen.add(key)
        at=instant(row["at"])
        if number(row["quantity"])<=0 or number(row["gross_chf"])<=0 or number(row["fee_chf"])<0:
            raise ValueError("Unidades, importe o comisión inválidos")
        expected=number(row["gross_chf"])*(1 if row["side"]=="sell" else -1)-number(row["fee_chf"])
        if "cash_flow_chf" in row and expected!=number(row["cash_flow_chf"]):
            raise ValueError("El flujo de efectivo no concilia con el recibo")
        whole=json.dumps(row,sort_keys=True,allow_nan=False,ensure_ascii=False,separators=(",",":"))
        digest=hashlib.sha256(whole.encode()).hexdigest()
        prior=existing.get(key)
        if prior!=digest:
            change="modified" if prior else "added"
            db.execute("INSERT INTO finance_changes(id,at,prior,following,change) VALUES(?,?,?,?,?)",(key,stamp,prior,digest,change))
            db.execute("INSERT OR REPLACE INTO finance_receipts VALUES(?,?,?,?,?)",(key,digest,whole,at,seq))
            summary[change]+=1
        else:
            moved = db.execute("UPDATE finance_receipts SET seq=? WHERE id=? AND seq<>?",(seq,key,seq))
            if moved.rowcount:
                summary["ledger_changed"] = True
    for key in existing.keys()-seen:
        db.execute("INSERT INTO finance_changes(id,at,prior,following,change) VALUES(?,?,?,?,?)",
                   (key,stamp,existing[key],None,"removed"))
        db.execute("DELETE FROM finance_receipts WHERE id=?",(key,))
        summary["removed"]+=1
    funding=file["capital_movements"]
    summary["ledger_changed"] = bool(
        summary["ledger_changed"] or summary["added"] or summary["modified"] or summary["removed"]
        or prev is None or json.loads(prev[1]) != funding
    )
    for row in funding:
        instant(row["at"]);number(row["value_chf"]);number(row["quantity"])
    db.execute("INSERT OR REPLACE INTO finance_source VALUES(1,?,?,?,?)",(signature,json.dumps(funding),file.get("generated_at"),len(raw)))
    return summary


def market_snapshot(path):
    if not path.is_file():
        return {},[],None,None
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.5)) as db:
        db.execute("BEGIN")
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        row=db.execute("SELECT at,books,equity FROM cycles ORDER BY id DESC LIMIT 1").fetchone() if "cycles" in tables else None
        marks={}
        if row:
            for asset,q in json.loads(row[1]).items():
                marks[("native",asset)]=((number(q["bid"])+number(q["ask"]))/2,min(instant(q["bid_at"]),instant(q["ask_at"])))
        if "market_instruments" in tables:
            for market,price,at in db.execute("SELECT market_key,price,marked_at FROM market_instruments"):
                if price is not None and at is not None:
                    marks[("market",market)]=(number(price),instant(at))
        history=[]
        if "history" in tables:
            history=db.execute("""SELECT last_at,last_equity FROM history WHERE bucket>=0 ORDER BY last_at""").fetchall()
        return marks,history,(row[0] if row else None),(number(row[2])/100 if row else None)


def risk_metrics(history,flows):
    peak=1.
    wealth=1.
    drawdown=0.
    closes={}
    previous=None
    sorted_flows=sorted(flows)
    index=0
    for at,cents in history:
        deposit=0.
        while index<len(sorted_flows) and sorted_flows[index][0]<=at:
            deposit+=float(sorted_flows[index][1])
            index+=1
        eq=float(cents)/100
        if previous is not None and previous>0:
            wealth*=1+(eq-deposit-previous)/previous
        if wealth<=0:
            return dict(drawdown_pct=None,sharpe=None,sortino=None,daily_returns_count=0)
        peak=max(peak,wealth);drawdown=max(drawdown,1-wealth/peak)
        closes[int(at//DAY)]=(at,wealth)
        previous=eq
    # Close-to-close UTC returns with genuine observations near midnight; only
    # complete consecutive sessions count. Risk-free rate and MAR = zero.
    daily=[]
    for day,(at,value) in sorted(closes.items()):
        prior=closes.get(day-1)
        if prior and (day+1)*DAY-at<=300 and day*DAY-prior[0]<=300:
            daily.append(value/prior[1]-1)
    sharpe=sortino=None
    if len(daily)>=30:
        avg=statistics.mean(daily)
        vol=statistics.stdev(daily)
        down=math.sqrt(statistics.mean(min(0,r)**2 for r in daily))
        sharpe=math.sqrt(365)*avg/vol if vol>0 else None
        sortino=math.sqrt(365)*avg/down if down>0 else None
    return dict(drawdown_pct=round(100*drawdown,6) if history else None,sharpe=sharpe,sortino=sortino,
                daily_returns_count=len(daily),risk_basis="Cierres UTC consecutivos, 30 retornos diarios mínimos, base 365, tipo libre de riesgo y objetivo cero.")


def attribute(db,funding,marks,refresh):
    lots={}
    groups={}
    cash=ZERO
    fees=ZERO
    buys=sells=0
    diagnostics=[]
    events=[(instant(f["at"]),0,n,f) for n,f in enumerate(funding)]
    events.extend((at,1,n,json.loads(raw)) for at,n,raw in db.execute("SELECT at,seq,payload FROM finance_receipts"))
    if refresh:
        db.execute("DELETE FROM finance_episodes")
    for at,kind,_,r in sorted(events,key=lambda e:e[:3]):
        asset=r["asset"]
        if not kind and asset=="CHF":
            cash+=number(r["quantity"])
            continue
        market=r.get("market_key") or asset
        extended=bool(r.get("order_id"))
        bucket=("market",market) if extended else ("native",asset)
        lot=lots.setdefault(bucket,dict(units=ZERO,cost=ZERO,ep_pnl=ZERO,ep_cost=ZERO,ep_start=None,ep_id=None,qualified=True))
        if not kind and market==asset and bucket in lots:
            market=next((x["market_key"] for _,k,_,x in events if k and x["asset"]==asset and x.get("market_key") and not x.get("order_id")),asset)
        group=groups.setdefault(market,dict(instrument=market,quantity=ZERO,fees=ZERO,realized=ZERO,cost=ZERO,unrealized=ZERO,
                                           buy_count=0,sell_count=0,priced=True,mark_at=None))
        lot["instrument"]=market
        q=number(r["quantity"])
        if q<=0:
            raise ValueError("Cantidad de aportación no positiva")
        if not kind:
            lot["qualified"]=False
            lot["units"]+=q;lot["cost"]+=number(r["value_chf"])
            continue
        fee=number(r["fee_chf"]);gross=number(r["gross_chf"])
        group["fees"]+=fee;fees+=fee
        if r["side"]=="buy":
            buys+=1;group["buy_count"]+=1
            if lot["units"]==0:
                lot.update(ep_start=at,ep_id=str(r["id"]),ep_pnl=ZERO,ep_cost=ZERO,qualified=True)
            outlay=gross+fee
            lot["cost"]+=outlay;lot["units"]+=q;lot["ep_cost"]+=outlay;cash-=outlay
        else:
            if q>lot["units"]:
                raise ValueError("Venta superior al inventario reconstruido")
            sells+=1;group["sell_count"]+=1
            released=lot["cost"]*q/lot["units"]
            net=gross-fee
            pnl=net-released
            group["realized"]+=pnl;lot["ep_pnl"]+=pnl;cash+=net
            lot["units"]-=q;lot["cost"]-=released
            if lot["units"]==0 and lot["qualified"] and refresh:
                db.execute("INSERT INTO finance_episodes VALUES(?,?,?,?,?,?)",(lot["ep_id"],market,lot["ep_start"],at,
                           float(lot["ep_pnl"]),float(lot["ep_cost"])))
    for key,lot in lots.items():
        g=groups[lot["instrument"]];g["quantity"]+=lot["units"];g["cost"]+=lot["cost"]
        if not lot["units"]:continue
        if key not in marks:
            diagnostics.append("Falta valoración de "+lot["instrument"]);g["priced"]=False
        else:
            price,at=marks[key]
            if price<=0:
                raise ValueError("Precio de valoración no positivo")
            g["unrealized"]+=lot["units"]*price-lot["cost"]
            g["mark_at"]=min(g["mark_at"],at) if g["mark_at"] is not None else at
    return cash,fees,buys,sells,groups,diagnostics

def audit(db,project,directory):
    project=Path(project)
    directory=Path(directory)
    source=directory/"operaciones_qunbit.json"
    if not source.exists():
        source=project/"operaciones_qunbit.json"
    if not source.is_file():
        return dict(status="missing",diagnostics=["Falta la exportación de operaciones de esta cartera."],instruments=[])
    db.execute("SAVEPOINT optimizer_finance")
    try:
        for statement in SCHEMA:db.execute(statement)
        ingestion=ingest(db,source)
        raw,generated=db.execute("SELECT funding,generated_at FROM finance_source WHERE id=1").fetchone()
        funding=json.loads(raw)
        marks,history,stamp,authority_equity=market_snapshot(directory/"paper_v2.sqlite3")
        cash,fees,buys,sells,groups,diagnostics=attribute(db,funding,marks,ingestion["ledger_changed"])
        capital=sum((number(f["value_chf"]) for f in funding),ZERO)
        realized=sum((r["realized"] for r in groups.values()),ZERO)
        unreal=sum((r["unrealized"] for r in groups.values()),ZERO) if all(r["priced"] for r in groups.values()) else None
        net=realized+unreal if unreal is not None else None
        equity=capital+net if net is not None else None
        diff=equity-authority_equity if equity is not None and authority_equity is not None else None
        if diff is not None and abs(diff)>Decimal(".02"):
            diagnostics.append("La valoración reconstruida difiere del patrimonio del último ciclo. Comprueba los cortes horarios.")
        if unreal is not None and stamp is not None:
            stale=[r["instrument"] for r in groups.values() if r["mark_at"] is not None and stamp-r["mark_at"]>300]
            if stale:diagnostics.append(f"{len(stale)} instrumentos abiertos usan una marca anterior en más de cinco minutos al ciclo.")
        if authority_equity is None:diagnostics.append("Sin patrimonio del servidor para conciliar.")
        risk=risk_metrics(history,[(instant(f["at"]),number(f["value_chf"])) for f in funding])
        if risk["daily_returns_count"]<30:
            diagnostics.append("Muestra diaria insuficiente para Sharpe y Sortino.")
        instruments=[dict(instrument=k,quantity=str(r["quantity"]),buy_count=r["buy_count"],sell_count=r["sell_count"],
                          fees_chf=money(r["fees"]),realized_pnl_chf=money(r["realized"]),cost_basis_open_chf=money(r["cost"]),
                          unrealized_pnl_chf=money(r["unrealized"]) if r["priced"] else None,mark_at=r["mark_at"])
                     for k,r in sorted(groups.items())]
        report=dict(status="measured" if net is not None else "partial",as_of=stamp,export_generated_at=generated,
                    campaign_started=min((instant(f["at"]) for f in funding),default=None),
                    operations=buys+sells,buys=buys,sells=sells,fees_chf=money(fees),cash_chf=money(cash),
                    realized_pnl_chf=money(realized),unrealized_pnl_chf=money(unreal),net_pnl_chf=money(net),
                    equity_chf=money(equity),capital_contributed_chf=money(capital),instruments=instruments,
                    diagnostics=diagnostics,ingest=ingestion,closed_episodes=db.execute("SELECT count(*) FROM finance_episodes").fetchone()[0],
                    cost_basis_method="coste medio ponderado por inventario; compra incorpora comisión y venta la deduce",
                    reconciliation=dict(authority_equity_chf=money(authority_equity),difference_chf=money(diff)),**risk)
    except (OSError,ValueError,TypeError,KeyError,ArithmeticError,sqlite3.Error) as exc:
        db.execute("ROLLBACK TO optimizer_finance")
        db.execute("RELEASE optimizer_finance")
        return dict(status="unavailable",diagnostics=[str(exc)[:240]],instruments=[])
    db.execute("RELEASE optimizer_finance")
    return report
