"""Personal accounts and journal. Paper trading has a separate account authority."""
from calendar import monthrange
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from security.ibm_local import transform

CURRENCIES = {c: 2 for c in "EUR CHF USD GBP CAD AUD CNY NZD SEK NOK DKK PLN CZK SGD HKD INR BRL MXN ZAR TRY ILS RON HUF".split()}
CURRENCIES.update(JPY=0, KRW=0, KWD=3)
KINDS = {"bank","savings","cash","wallet","card","investment","crypto","property","asset","liability","debt"}


ALERT_DEFAULTS = {"budget": True, "due": True, "liquidity": True, "upcoming": True, "renewal": True}

class FinanceError(ValueError):
    pass


def money(raw, currency):
    if currency not in CURRENCIES or not isinstance(raw, (str, int)) or isinstance(raw, bool):
        raise FinanceError("Comprueba el importe y su divisa.")
    try:
        value = Decimal(str(raw))
        if not value.is_finite() or abs(value) >= 10**16:
            raise FinanceError("Importe fuera de rango.")
        rounded = value.quantize(Decimal(1).scaleb(-CURRENCIES[currency]))
        if rounded != value:
            raise FinanceError("Demasiados decimales para esta divisa.")
        return rounded
    except InvalidOperation as exc:
        raise FinanceError("Importe no válido.") from exc


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", value):
        raise FinanceError("Identificador no válido.")
    return value


def day(raw):
    try:
        value = date.fromisoformat(raw)
    except (TypeError, ValueError) as exc:
        raise FinanceError("Fecha no válida.") from exc
    if value.isoformat() != raw:
        raise FinanceError("Usa el formato de fecha AAAA-MM-DD.")
    return raw


def text(raw, limit):
    if not isinstance(raw, str) or len(raw)>limit:
        raise FinanceError("Texto fuera de los límites.")
    return raw.strip()


def seal(data):
    return transform(json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf8"), decrypt=False)


def unseal(blob):
    return json.loads(transform(blob, decrypt=True))


class PersonalFinance:
    def __init__(self, directory):
        self.path = Path(directory)/"personal-finance.sqlite3"

    def db(self):
        db = sqlite3.connect(self.path,timeout=8)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            version=db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0,1):
                raise FinanceError("Versión del libro personal incompatible.")
            if version==0:
                db.executescript("""BEGIN IMMEDIATE;
                    CREATE TABLE IF NOT EXISTS records(owner TEXT NOT NULL,kind TEXT NOT NULL,id TEXT NOT NULL,
                    payload BLOB NOT NULL,PRIMARY KEY(owner,kind,id));
                    CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY,owner TEXT NOT NULL,
                    stamp TEXT NOT NULL,event BLOB NOT NULL);
                    PRAGMA user_version=1;
                    COMMIT;""")
            return db
        except BaseException:
            db.close()
            raise

    @staticmethod
    def owner(name):
        return hashlib.sha256(name.encode("utf8")).hexdigest()

    @staticmethod
    def row(db, owner, kind, key):
        row=db.execute("SELECT payload FROM records WHERE owner=? AND kind=? AND id=?",
                       (owner,kind,key)).fetchone()
        return unseal(row[0]) if row else None

    def apply(self, name, body):
        owner=self.owner(name)
        action=body.get("action")
        with closing(self.db()) as db,db:
            db.execute("BEGIN IMMEDIATE")
            if action=="import":
                from backend.personal_import import statement_rows
                try:
                    rows=statement_rows(body)
                except (TypeError, ValueError, ArithmeticError, SyntaxError) as exc:
                    raise FinanceError("Revisa el formato, las fechas y los importes del extracto.") from exc
                added=0
                for entry in rows:
                    record=self.movement(db,owner,entry["id"],entry)
                    record.update(source=entry["source"],external_id=entry["external_id"])
                    previous=self.row(db,owner,"movement",entry["id"])
                    if previous is not None:
                        if previous!=record:
                            raise FinanceError("Un identificador importado tiene datos distintos.")
                        continue
                    db.execute("INSERT INTO records VALUES(?,?,?,?)",(owner,"movement",entry["id"],seal(record)))
                    added+=1
                db.execute("INSERT INTO audit(owner,stamp,event) VALUES(?,?,?)",
                    (owner,datetime.now(timezone.utc).isoformat(),seal(dict(action="import",added=added,ids=[r["id"] for r in rows]))))
                return dict(ok=True,added=added,duplicates=len(rows)-added)
            key=action if action in ("profile","alert_preferences","statement_balance") else identifier(body.get("id"))
            if action=="statement_balance":
                allowed={"action","account_hash","last_four","currency","date","amount","bank_iid","account"}
                if body.keys()-allowed or body.get("bank_iid")!="09000":
                    raise FinanceError("Selecciona un extracto suizo de PostFinance.")
                account_hash=body.get("account_hash")
                if not isinstance(account_hash,str) or not re.fullmatch(r"[a-f0-9]{64}",account_hash):
                    raise FinanceError("Identificador del extracto incorrecto.")
                when=day(body.get("date"))
                if when>date.today().isoformat():
                    raise FinanceError("La fecha de cierre debe haber transcurrido.")
                currency=body.get("currency")
                if not isinstance(currency,str) or currency not in CURRENCIES:
                    raise FinanceError("Divisa de extracto no admitida.")
                amount=money(body.get("amount"),currency)
                ref=identifier(body.get("last_four"))
                if not re.fullmatch(r"[A-Z0-9]{4}",ref):
                    raise FinanceError("Terminación de cuenta no válida.")
                link_key=account_hash+"-"+currency
                if body.get("account"):
                    linked=identifier(body["account"])
                    manual=self.row(db,owner,"account",linked)
                    if not manual or manual["kind"] not in ("bank","savings") or manual["currency"]!=currency or manual["date"]>when:
                        raise FinanceError("La cuenta seleccionada debe ser bancaria, anterior al cierre y de la misma divisa.")
                    for item,blob in db.execute("SELECT id,payload FROM records WHERE kind='statement_link' AND owner=?",(owner,)):
                        if (item==link_key)!=(unseal(blob)["account"]==linked):
                            raise FinanceError("La cuenta ya tiene un extracto vinculado distinto.")
                    link=dict(account=linked,key=link_key)
                    if not self.row(db,owner,"statement_link",link_key):
                        db.execute("INSERT INTO records VALUES(?,?,?,?)",(owner,"statement_link",link_key,seal(link)))
                        db.execute("INSERT INTO audit(owner,stamp,event) VALUES(?,?,?)",
                                   (owner,datetime.now(timezone.utc).isoformat(),seal(dict(action="statement_link",**link))))
                key=hashlib.sha256((account_hash+currency+when).encode()).hexdigest()
                record=dict(id=key,date=when,account_hash=account_hash,last_four=ref,
                            currency=currency,amount=str(amount),source="camt.053")
            elif action=="account":
                currency=body.get("currency")
                opening=money(body.get("opening","0"),currency)
                kind=body.get("kind")
                label=text(body.get("name"),100)
                if kind not in KINDS or not label:
                    raise FinanceError("Indica nombre y tipo de cuenta.")
                record=dict(id=key,name=label,currency=currency,opening=str(opening),
                            kind=kind,date=day(body.get("date")),source="manual")
            elif action=="movement":
                record=self.movement(db,owner,key,body)
            elif action=="category_rule":
                merchant=text(body.get("merchant"),160).casefold()
                category=text(body.get("category"),100)
                if not merchant or not category:
                    raise FinanceError("Introduce el concepto y la categoría que quieres recordar.")
                key=hashlib.sha256(merchant.encode()).hexdigest()
                record=dict(id=key,merchant=merchant,category=category)
            elif action=="reconcile":
                original=identifier(body.get("movement"))
                if not self.row(db,owner,"movement",original) or key!=original:
                    raise FinanceError("Selecciona un movimiento de tu libro.")
                status=body.get("status")
                if status not in ("pending","reconciled"):
                    raise FinanceError("Estado de conciliación no válido.")
                record=dict(id=key,status=status)
            elif action=="reverse":
                original_id=identifier(body.get("movement"))
                original=self.row(db,owner,"movement",original_id)
                if original is None:
                    raise FinanceError("Selecciona un movimiento histórico de esta cuenta.")
                when=day(body.get("date"))
                if when<original["date"] or key!=original_id:
                    raise FinanceError("La corrección debe enlazar el movimiento y tener una fecha válida.")
                record=dict(id=key,date=when,reason=text(body.get("reason",""),350))
                if not record["reason"]:
                    raise FinanceError("Explica el motivo de la corrección.")
            elif action=="alert_preferences":
                record=body.get("preferences")
                if not isinstance(record,dict) or record.keys()!=ALERT_DEFAULTS.keys() or any(type(v) is not bool for v in record.values()):
                    raise FinanceError("Selecciona los tipos de aviso que quieres recibir.")
            elif action=="profile":
                record={k:text(v,250) for k,v in body.items() if k in
                    ("country","currency","income_stability","risk_tolerance","loss_capacity","horizon","preferences")}
                if record.get("currency") not in CURRENCIES:
                    raise FinanceError("Selecciona una divisa principal.")
            elif action=="plan":
                from backend.personal_planning import validate_plan
                record=validate_plan(body)
            else:
                raise FinanceError("Acción financiera desconocida.")
            previous=self.row(db,owner,action,key)
            if previous==record:
                return dict(ok=True,id=key)
            if previous and action in ("account","movement","reverse","statement_balance"):
                raise FinanceError("El identificador ya pertenece a otro registro.")
            db.execute("INSERT OR REPLACE INTO records VALUES(?,?,?,?)",(owner,action,key,seal(record)))
            stamp=datetime.now(timezone.utc).isoformat()
            db.execute("INSERT INTO audit(owner,stamp,event) VALUES(?,?,?)",
                       (owner,stamp,seal(dict(action=action,id=key,before=previous,after=record))))
            return dict(ok=True,id=key)

    def movement(self,db,owner,key,body):
        source=identifier(body.get("account"))
        account=self.row(db,owner,"account",source)
        if not account:
            raise FinanceError("La cuenta de origen no existe.")
        currency=account["currency"]
        amount=money(body.get("amount"),currency)
        fee=money(body.get("fee","0"),currency)
        kind=body.get("kind")
        when=day(body.get("date"))
        if amount<=0 or fee<0 or when<account["date"] or kind not in ("income","expense","transfer"):
            raise FinanceError("Revisa el importe, la fecha y el tipo de movimiento.")
        record=dict(id=key,date=when,kind=kind,currency=currency,amount=str(amount),fee=str(fee),
                    account=source,category=text(body.get("category","Otros"),100),
                    description=text(body.get("description",""),500),source="manual",status="confirmed")
        if body.get("plan_id") or body.get("due_date"):
            plan_id=identifier(body.get("plan_id"))
            plan=self.row(db,owner,"plan",plan_id)
            if not plan or plan["currency"]!=currency or plan.get("account") not in (None,"",source):
                raise FinanceError("El plan debe corresponder a la cuenta y divisa del movimiento.")
            expected="income" if plan["kind"]=="income" else "expense"
            if kind!=expected or plan["kind"] not in ("income","trip","bill","subscription","debt"):
                raise FinanceError("El movimiento no corresponde a este plan.")
            record["plan_id"]=plan_id
            if plan["kind"]!="trip":
                from backend.personal_planning import occurrences
                due=date.fromisoformat(day(body.get("due_date")))
                if not any(occurrences(plan,due,due)):
                    raise FinanceError("Selecciona un vencimiento del plan.")
                record["due_date"]=due.isoformat()
        merchant=record["description"].casefold()
        if record["category"]=="Otros" and merchant:
            rule=self.row(db,owner,"category_rule",hashlib.sha256(merchant.encode()).hexdigest())
            if rule:
                record["category"]=rule["category"]
        if "splits" in body:
            splits=body["splits"]
            if kind!="expense" or not isinstance(splits,list) or not 1<=len(splits)<=50:
                raise FinanceError("El reparto debe contener entre una y cincuenta categorías de gasto.")
            parts=[]
            for item in splits:
                if not isinstance(item,dict):
                    raise FinanceError("Categoría de reparto no válida.")
                label=text(item.get("category"),100)
                part=money(item.get("amount"),currency)
                if not label or part<=0:
                    raise FinanceError("Indica una categoría y un importe positivo.")
                parts.append(dict(category=label,amount=str(part)))
            if sum(Decimal(i["amount"]) for i in parts)!=amount:
                raise FinanceError("La suma del reparto debe coincidir con el gasto.")
            record["splits"]=parts
        if kind=="transfer":
            dest=identifier(body.get("destination"))
            target=self.row(db,owner,"account",dest)
            if not target or dest==source or when<target["date"]:
                raise FinanceError("La cuenta de destino no es válida.")
            other=target["currency"]
            received=money(body.get("received",record["amount"] if currency==other else None),other)
            if received<=0 or (currency==other and received!=amount):
                raise FinanceError("Comprueba el importe recibido y registra las comisiones aparte.")
            record.update(destination=dest,received=str(received),destination_currency=other,
                          exchange_rate=str(received/amount),rate_source="manual_executed",rate_date=when)
        return record

    def summary(self,name,month,as_of=None):
        first=date.fromisoformat(day(month+"-01"))
        end=first.replace(day=monthrange(first.year,first.month)[1]).isoformat()
        cutoff=min(day(as_of),end) if as_of else end
        owner=self.owner(name)
        with closing(self.db()) as db:
            rows=db.execute("SELECT kind,payload FROM records WHERE owner=? ORDER BY rowid",(owner,)).fetchall()
        groups={kind:[] for kind in ("account","movement","plan","profile","reverse","category_rule","reconcile","alert_preferences")}
        for kind,blob in rows:
            groups.setdefault(kind,[]).append(unseal(blob))
        accounts=groups["account"]
        balances={a["id"]:Decimal(a["opening"]) for a in accounts if a["date"]<=cutoff}
        flows={}
        weeks={}
        category_lines={}
        reconciled={r["id"]:r["status"] for r in groups["reconcile"]}
        for movement in groups["movement"]:
            movement["reconciliation"]=reconciled.get(movement["id"],"pending")
        reversals={r["id"]:r for r in groups["reverse"]}
        entries=[(m,1) for m in groups["movement"]]
        for m in groups["movement"]:
            if m["id"] in reversals:
                reversal=reversals[m["id"]]
                entries.append((dict(m,date=reversal["date"],reverses=m["id"]),-1))
        statement_accounts={}
        linked_by_key={r["key"]:r["account"] for r in groups.get("statement_link",[])}
        confirmed_dates={}
        for statement in sorted(groups.get("statement_balance",[]),key=lambda row:row["date"]):
            if statement["date"]>cutoff:
                continue
            fingerprint=statement["account_hash"]+"-"+statement["currency"]
            key=linked_by_key.get(fingerprint,"statement-"+fingerprint)
            original=next((a for a in accounts if a["id"]==key),None)
            if original and original["date"]>statement["date"]:
                continue
            confirmed_dates[key]=statement["date"]
            balances[key]=Decimal(statement["amount"])
            statement_accounts[key]=dict(id=key,name=original["name"] if original else "PostFinance · "+statement["last_four"],
                kind=original["kind"] if original else "bank",currency=statement["currency"],
                date=original["date"] if original else statement["date"],statement_date=statement["date"],
                statement_amount=statement["amount"],source="camt.053",read_only=not bool(original))
        for m,sign in entries:
            if m["date"]>cutoff:
                continue
            currency=m["currency"]
            amount,fee=sign*Decimal(m["amount"]),sign*Decimal(m["fee"])
            if m["date"]>confirmed_dates.get(m["account"],""):
                balances[m["account"]]+=(amount if m["kind"]=="income" else -amount)-fee
            if m["kind"]=="transfer" and m["date"]>confirmed_dates.get(m["destination"],""):
                balances[m["destination"]]+=sign*Decimal(m["received"])
            if m["date"].startswith(month):
                def empty_flow():
                    return dict(income=money("0",currency),expense=money("0",currency))
                breakdown=category_lines.setdefault(currency,{})
                def add_line(label,value,part):
                    group=breakdown.setdefault(label,{"net":Decimal(0),"entries":[]})
                    group["net"]+=value
                    group["entries"].append(dict(id=m["id"],date=m["date"],sign=sign,amount=str(value),part=part))
                if m["kind"]=="expense":
                    portions=m.get("splits") or [{"category":m.get("category"),"amount":m["amount"]}]
                    for portion in portions:
                        add_line(portion.get("category") or "Otros",sign*Decimal(portion["amount"]),"expense")
                if fee:
                    add_line("Comisiones",fee,"fee")
                flow=flows.setdefault(currency,empty_flow())
                week=(int(m["date"][-2:])-1)//7
                weekly=weeks.setdefault(currency,{}).setdefault(week,empty_flow())
                for bucket in (flow,weekly):
                    if m["kind"]!="transfer":
                        bucket[m["kind"]]+=amount
                    bucket["expense"]+=fee
        visible={a["id"]:a for a in accounts if a["id"] in balances}
        visible.update(statement_accounts)
        return dict(month=month,accounts=[dict(a,balance=str(balances[key])) for key,a in visible.items()],
                    flows={c:{k:str(v) for k,v in values.items()} for c,values in flows.items()},
                    category_spending={c:[dict(category=label,net=str(group["net"]),
                                               entries=sorted(group["entries"],key=lambda entry:entry["date"],reverse=True))
                                          for label,group in sorted(categories.items(),key=lambda item:(-item[1]["net"],item[0]))]
                                       for c,categories in category_lines.items() if categories},
                    weekly_flows={c:{w:{k:str(v) for k,v in totals.items()} for w,totals in blocks.items()}
                                  for c,blocks in weeks.items()},
                    net_flow={c:str(t["income"]-t["expense"]) for c,t in flows.items()},
                    movements=sorted([dict(m,sign=sign) for m,sign in entries if m["date"]<=cutoff],key=lambda m:m["date"],reverse=True),
                    reversals=[r for r in groups["reverse"] if r["date"]<=cutoff],
                    alert_preferences={**ALERT_DEFAULTS,**next(iter(groups["alert_preferences"]),{})},
                    plans=groups["plan"],profile=next(iter(groups["profile"]),{}),currencies=CURRENCIES)
