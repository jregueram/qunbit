"""Private personal-finance endpoints for the authenticated HP owner."""
from calendar import monthrange
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from backend.personal_finance import PersonalFinance, FinanceError, day, unseal
from backend.personal_fx import ReferenceRates, consolidated
from backend.personal_planning import analyze, advise, scenario
from backend.imagin_ais import bank_action, bank_data, store as ais_store


def overview(book,owner,month):
    if not isinstance(month,str) or len(month)!=7:
        raise FinanceError("Selecciona un mes válido.")
    first=date.fromisoformat(day(month+"-01"))
    cut=min(date.today(), first.replace(day=monthrange(first.year,first.month)[1]))
    data=book.summary(owner,month,as_of=cut.isoformat())
    data["as_of"]=cut.isoformat()
    bank = bank_data(book,owner,cut.isoformat())
    data["bank_connections"]={k:v for k,v in bank.items() if k!="accounts"}
    data["accounts"].extend(bank["accounts"])
    data.update(analyze(data))
    today = date.today()
    horizon = today + timedelta(days=7)
    obligations = data["obligations"]
    if month == today.isoformat()[:7] and today.month != horizon.month:
        next_snapshot = book.summary(owner,horizon.isoformat()[:7],as_of=today.isoformat())
        next_snapshot["as_of"] = today.isoformat()
        obligations = obligations + analyze(next_snapshot)["obligations"]
    seen = set()
    for row in obligations:
        due = date.fromisoformat(row["due"])
        key = (row["id"],row["due"])
        if today <= due <= horizon and row["state"] == "pendiente" and key not in seen:
            seen.add(key)
            label, kind = ("Renovación", "renewal") if row["kind"] == "subscription" else ("Vencimiento", "upcoming")
            data["alerts"].append(dict(currency=row["currency"],kind=kind,
                message=f'{label} el {due.isoformat()} · {row["name"]} · {row["remaining"]} {row["currency"]}'))
    data["alerts"] = [alert for alert in data["alerts"] if data["alert_preferences"].get(alert["kind"], True)]
    base=data["profile"].get("currency","CHF")
    quotes=dict(date=None,rates={},source=None,kind="reference")
    if data["accounts"]:
        quotes=ReferenceRates(book.path.parent).quotes(cut.isoformat())
    data["valuation"]=consolidated(data["accounts"],base,quotes)
    data["wealth_display"]={code:consolidated(data["accounts"],code,quotes) for code in ("CHF","EUR","USD")}
    data["rates"]=quotes
    return data


def serve(directory,owner,method,args,body):
    book=PersonalFinance(Path(directory))
    today=date.today().isoformat()
    if method=="GET":
        return overview(book,owner,args.get("month",today[:7]))
    action=body.get("action")
    if action in {"bank_start","bank_finish","bank_sync","bank_disconnect"}:
        return bank_action(book,owner,body)
    if action in ("advise","scenario"):
        summary=overview(book,owner,body.get("month",today[:7]))
        return advise(summary,body.get("question","")) if action=="advise" else scenario(summary,body)
    if action=="export":
        with closing(book.db()) as db,db:
            db.execute("BEGIN")
            key=book.owner(owner)
            records=[dict(type=t,record=unseal(blob)) for t,blob in db.execute(
                "SELECT kind,payload FROM records WHERE owner=? ORDER BY rowid",(key,))]
            audit=[dict(date=stamp,event=unseal(blob)) for stamp,blob in db.execute(
                "SELECT stamp,event FROM audit WHERE owner=? ORDER BY seq",(key,))]
            ais_store(db)
            balances=[unseal(r[0]) for r in db.execute("SELECT payload FROM ais_balances WHERE owner=? ORDER BY day,account",(key,))]
        return dict(version=1,domain="personal",exported=today,records=records,audit=audit,bank_balances=balances)
    if action=="delete_personal":
        if body.get("confirmation")!="ELIMINAR MIS FINANZAS PERSONALES":
            raise FinanceError("Introduce la confirmación completa para eliminar tus datos personales.")
        with closing(book.db()) as db,db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            key=book.owner(owner)
            ais_store(db)
            db.execute("DELETE FROM ais_private WHERE owner=?",(key,))
            db.execute("DELETE FROM ais_balances WHERE owner=?",(key,))
            db.execute("DELETE FROM records WHERE owner=?",(key,))
            db.execute("DELETE FROM audit WHERE owner=?",(key,))
        return dict(ok=True)
    return book.apply(owner,body)
