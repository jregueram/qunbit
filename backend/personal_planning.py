"""Local financial planning. Monetary computations use Decimal in the original currency."""
import calendar
import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

KINDS = {"budget", "bill", "subscription", "goal", "trip", "debt", "automation", "income"}
MONTHS = {"monthly": 1, "quarterly": 3, "yearly": 12}
DAYS = {"weekly": 7, "biweekly": 14}
ZERO = Decimal(0)
CURRENCIES = set("EUR CHF USD GBP JPY CAD AUD CNY NZD HKD SGD INR BRL SEK NOK DKK PLN CZK HUF MXN ZAR KRW KWD BHD OMR AED SAR TRY ILS RON ISK THB TWD MYR IDR PHP VND CLP COP PEN".split())


def number(value, label="importe"):
    if isinstance(value, bool):
        raise ValueError(f"{label} incorrecto")
    try:
        n = Decimal(str(value))
    except (ValueError, InvalidOperation):
        raise ValueError(f"{label} incorrecto") from None
    if not n.is_finite() or abs(n) > Decimal("1e16") or n.as_tuple().exponent < -12:
        raise ValueError(f"{label} fuera de rango")
    return n


def text(value, limit):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError("Texto inválido o demasiado largo")
    return value.strip()


def money(value, currency):
    precision = 0 if currency in {"JPY","KRW","VND","CLP","ISK"} else 3 if currency in {"KWD","BHD","OMR"} else 2
    return format(value, f".{precision}f")


def day(value):
    try:
        if not isinstance(value,str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}",value):
            raise ValueError
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError("Se necesita una fecha válida en formato AAAA-MM-DD") from None


def month_shift(origin, months):
    index = origin.year * 12 + origin.month - 1 + months
    year, m0 = divmod(index,12)
    return date(year,m0+1,min(origin.day,calendar.monthrange(year,m0+1)[1]))


def occurrences(plan, start, end):
    origin = day(plan["date"])
    until = min(end, day(plan["end_date"])) if plan.get("end_date") else end
    if until < origin or start > until or not plan.get("enabled",True):
        return
    freq = plan["frequency"]
    if freq == "once":
        if start <= origin <= until:
            yield origin
        return
    if freq in DAYS:
        step = DAYS[freq]
        index = max(0,(start-origin).days//step)
        advance = lambda i: origin+timedelta(days=i*step)
    else:
        step = MONTHS[freq]
        index = max(0, ((start.year-origin.year)*12 + start.month-origin.month)//step)
        advance = lambda i: month_shift(origin,i*step)
    while True:
        occurrence = advance(index)
        if occurrence > until:
            return
        if occurrence >= start:
            yield occurrence
        index += 1


def validate_plan(body):
    if not isinstance(body,dict) or body.get("kind") not in KINDS:
        raise ValueError("Tipo de plan desconocido")
    kind = body["kind"]
    currency = text(body.get("currency",""),3).upper()
    if currency not in CURRENCIES:
        raise ValueError("Divisa no admitida")
    name = text(body.get("name",""),150)
    if not name:
        raise ValueError("El plan necesita un nombre")
    freq = body.get("frequency") or ("monthly" if kind in {"budget","income","subscription","debt"} else "once")
    if freq not in {"once",*MONTHS,*DAYS}:
        raise ValueError("Frecuencia desconocida")
    p = dict(kind=kind, name=name, currency=currency, frequency=freq, date=day(body.get("date")).isoformat())
    for key in ("id","account","destination","category","priority","beneficiary","status","destination_name"):
        if key in body and body[key] is not None:
            p[key] = text(str(body[key]),150)
    if body.get("end_date"):
        finish = day(body["end_date"])
        if finish < day(p["date"]):
            raise ValueError("La fecha final precede a la fecha inicial")
        p["end_date"] = finish.isoformat()
    for key in ("enabled","essential"):
        value=body.get(key, key=="enabled")
        if not isinstance(value,bool):
            raise ValueError("Indicador inválido")
        p[key]=value
    for key in ("amount","saved","apr","payment","contribution","minimum_balance"):
        if key != "amount" and body.get(key) in (None,""):
            continue
        n=number(body.get(key),key)
        if n < 0 or (key=="amount" and not n):
            raise ValueError("El importe debe ser positivo")
        if key != "apr" and Decimal(money(n,currency)) != n:
            raise ValueError("Precisión incorrecta para esta divisa")
        if key=="apr" and n > 1000:
            raise ValueError("Tipo anual fuera de rango")
        p[key] = format(n,"f")
    if kind=="debt" and body.get("extra_payment") not in ("",None):
        extra=number(body["extra_payment"],"pago anticipado")
        if extra < 0 or extra > number(p["amount"]):
            raise ValueError("El pago anticipado debe estar entre cero y el capital pendiente")
        p["extra_payment"]=format(extra,"f")
    if body.get("paid_through"):
        p["paid_through"]=day(body["paid_through"]).isoformat()
    if body.get("trial_end"):
        p["trial_end"]=day(body["trial_end"]).isoformat()
    if p.get("status","pending") not in {"pending","paid","cancelled","planned","active","completed"}:
        raise ValueError("Estado desconocido")
    if kind=="automation" and p.get("destination") and p["destination"] == p.get("account"):
        raise ValueError("Seleccione dos cuentas diferentes")
    return p


def debt_schedule(principal, rate, payment):
    if principal <= 0 or payment <= 0:
        return None
    monthly = rate / Decimal(1200)
    if payment <= principal*monthly:
        return None
    remaining, interest = principal, ZERO
    for months in range(1,1201):
        charge = remaining*monthly
        interest += charge
        remaining += charge-payment
        if remaining <= 0:
            return months,interest
    return None

def analyze(snapshot):
    first = day(snapshot["month"] + "-01")
    last = month_shift(first,1)-timedelta(days=1)
    asof = day(snapshot["as_of"][:10]) if snapshot.get("as_of") else date.today()
    balances = defaultdict(Decimal)
    accounts = {a["id"]:a for a in snapshot.get("accounts",[])}
    for a in accounts.values():
        if a.get("kind") in {"bank","cash","wallet","savings","checking","digital","digital_wallet","multicurrency","current"}:
            balances[a["currency"]] += number(a["balance"])
    movements = snapshot.get("movements",[])
    spent = defaultdict(Decimal)
    linked = defaultdict(Decimal)
    for m in movements:
        posted = day(m["date"][:10])
        if posted > min(asof,last):
            continue
        sign=number(m.get("sign",1))
        value=sign*number(m["amount"])
        if m.get("plan_id") and m.get("due_date"):
            linked[m["plan_id"],m["due_date"]] += value
        if posted >= first and m["kind"]=="expense":
            parts=m.get("splits") or [{"category":m.get("category",""),"amount":m["amount"]}]
            for part in parts:
                spent[m["currency"],part["category"]] += sign*number(part["amount"])
    out={k:[] for k in ("budgets","obligations","goals","debts","trips","automations","alerts","monthly_plan","health","forecast")}
    out["by_currency"]={}
    outgoing=defaultdict(Decimal)
    incoming=defaultdict(Decimal)
    byaccount=defaultdict(Decimal)
    plans=sorted(snapshot.get("plans",[]),key=lambda p:(p.get("date",""),p.get("id","")))
    flows=snapshot.get("flows",{})
    currencies=set(balances)|set(flows)
    for p in plans:
        currency=p["currency"]
        currencies.add(currency)
        if not p.get("enabled",True) or p.get("status") in {"cancelled","completed"}:
            continue
        amount=number(p["amount"])
        kind=p["kind"]
        header={k:p[k] for k in ("id","kind","name","currency","date") if k in p}
        if kind in {"goal","trip"}:
            saved=number(p.get("saved",0))
            remaining=max(ZERO,amount-saved)
            deadline=day(p.get("end_date") or p["date"])
            months=max(0,(deadline.year-asof.year)*12+deadline.month-asof.month+int(deadline.day>=asof.day))
            contribution=number(p.get("contribution",0))
            row=dict(header,target=money(amount,currency),saved=money(saved,currency),remaining=money(remaining,currency),
                     deadline=deadline.isoformat(),required_monthly=money(remaining/months,currency) if months else None,
                     projected_savings=money(saved+months*contribution,currency))
            if kind=="trip":
                trip_spent=sum((number(m["amount"])*number(m.get("sign",1)) for m in movements
                                if m.get("plan_id")==p.get("id") and p.get("id") and m.get("kind")=="expense"
                                and m.get("currency")==currency and day(m["date"][:10])<=min(last,asof)),ZERO)
                row.update(spent=money(trip_spent,currency),budget_remaining=money(amount-trip_spent,currency))
            out["goals" if kind=="goal" else "trips"].append(row)
            continue
        if kind=="debt":
            payment=number(p.get("payment",0))
            apr=number(p.get("apr",0))
            result=debt_schedule(amount,apr,payment) if p["frequency"]=="monthly" else None
            out["debts"].append(dict(header,principal=money(amount,currency),apr=format(apr,"f"),payment=money(payment,currency),
                                     months=result[0] if result else None,interest=money(result[1],currency) if result else None))
            if result and p.get("extra_payment"):
                reduced=max(ZERO,amount-number(p["extra_payment"]))
                alternative=debt_schedule(reduced,apr,payment) if reduced else (0,ZERO)
                if alternative:
                    out["debts"][-1].update(months_saved=result[0]-alternative[0], interest_saved=money(result[1]-alternative[1],currency))
            amount=payment
        start=first
        if kind in {"bill","debt"} and p["frequency"]=="once" and p.get("status","pending")!="paid":
            start=min(day(p["date"]),first)
        dates=list(occurrences(p,start,last))
        if kind=="budget":
            if dates:
                limit=amount*len(dates)
                used=spent[currency,p["category"]] if p.get("category") else number(flows.get(currency,{}).get("expense",0))
                out["budgets"].append(dict(header,category=p.get("category",""),limit=money(limit,currency),
                                           spent=money(used,currency),remaining=money(limit-used,currency)))
                if used>limit:
                    out["alerts"].append(dict(currency=currency,kind="budget",message=f'{p["name"]} supera su presupuesto en {money(used-limit,currency)} {currency}.'))
            continue
        for due in dates:
            left=max(ZERO,amount-linked[p.get("id",""),due.isoformat()])
            if p.get("status")=="paid" or (p.get("paid_through") and due<=day(p["paid_through"])):
                left=ZERO
            row=dict(header,due=due.isoformat(),amount=money(amount,currency),remaining=money(left,currency))
            if kind=="subscription":
                calendar_year_start=date(first.year,1,1)
                calendar_year_end=date(first.year,12,31)
                annual=sum(1 for _ in occurrences(p,calendar_year_start,calendar_year_end))*amount
                row.update(annual_cost=money(annual,currency),trial_end=p.get("trial_end"))
            if kind=="income":
                if due>=asof: incoming[currency]+=left
                row["state"]="previsto"
            elif kind=="automation":
                row["state"]="simulación"
                account=accounts.get(p.get("account"))
                dest=accounts.get(p.get("destination"))
                valid=bool(account and dest and account["currency"]==currency and dest["currency"]==currency)
                if valid and due>=asof:
                    available=number(account["balance"])-byaccount[account["id"]]
                    valid=available-left>=number(p.get("minimum_balance",0))
                    if valid: byaccount[account["id"]]+=left
                else:
                    valid=False
                row["eligible"]=valid
                row["reason"]="Transferencia simulable" if valid else "Revisar fecha, cuentas o saldo disponible"
                out["automations"].append(row)
            else:
                row["state"]="cubierta" if not left else "vencida" if due<asof else "pendiente"
                out["obligations"].append(row)
                outgoing[currency]+=left
                if row["state"]=="vencida":
                    out["alerts"].append(dict(currency=currency,kind="due",message=f'{p["name"]} tiene {money(left,currency)} {currency} pendientes desde {due.isoformat()}.'))
            out["monthly_plan"].append(row)
    for currency in sorted(currencies):
        f=flows.get(currency,{})
        income,expense=number(f.get("income",0)),number(f.get("expense",0))
        liquid,reserved=balances[currency],outgoing[currency]
        available=liquid-reserved
        forecast=available+incoming[currency]
        values=dict(income=income,expense=expense,liquid=liquid,reserved=reserved,expected_income=incoming[currency],
                    forecast=forecast,available_after_obligations=available)
        row={key:money(value,currency) for key,value in values.items()}
        row["currency"]=currency
        out["by_currency"][currency]=row
        out["forecast"].append(row)
        factors=[dict(name="Liquidez tras obligaciones",value=money(available,currency),explanation="Saldo de cuentas líquidas menos obligaciones registradas pendientes."),
                 dict(name="Ahorro observado",value=money(income-expense,currency),explanation="Ingresos confirmados del mes menos gastos confirmados.")]
        out["health"].append(dict(currency=currency,factors=factors))
        if forecast<0:
            out["alerts"].append(dict(currency=currency,kind="liquidity",message=f"Faltarían {money(-forecast,currency)} {currency} para cubrir los pagos registrados."))
    out["habits"]=observed_habits(movements,min(last,asof))
    out["monthly_plan"].sort(key=lambda row:row["due"])
    return out


def observed_habits(movements, cutoff):
    """Infer observed recurring charges from distinct monthly postings, excluding reversed items."""
    net=defaultdict(Decimal)
    postings={}
    for entry in movements:
        if entry.get("kind") not in {"income","expense"} or day(entry["date"][:10])>cutoff:
            continue
        description=" ".join(str(entry.get("description","")).casefold().split())
        if not description or not entry.get("id"):
            continue
        key=(entry["account"],entry["id"])
        net[key]+=number(entry.get("sign",1))*number(entry["amount"])
        if number(entry.get("sign",1))>0:
            postings[key]=(description,entry)
    grouped=defaultdict(dict)
    for key,amount in net.items():
        if amount<=0 or key not in postings:
            continue
        description,entry=postings[key]
        group=(entry["currency"],entry["kind"],description)
        month=entry["date"][:7]
        bucket=grouped[group].setdefault(month,dict(count=0,amount=ZERO))
        bucket["count"]+=1
        bucket["amount"]+=amount
    habits=[]
    for (ccy,kind,merchant),values in grouped.items():
        months=sorted(values)
        if len(months)<3:
            continue
        observed=months[-3:]
        origin=day(observed[0]+"-01")
        if any(month_shift(origin,i).isoformat()[:7]!=m or values[m]["count"]!=1 for i,m in enumerate(observed)):
            continue
        observed_amounts=[values[m]["amount"] for m in observed]
        habits.append(dict(description=merchant,currency=ccy,kind=kind,months=observed,
                           last_amount=money(observed_amounts[-1],ccy),
                           price_change=money(observed_amounts[-1]-observed_amounts[-2],ccy),
                           evidence="Un movimiento en cada uno de tres meses consecutivos."))
    return habits


def scenario(snapshot,body):
    data=analyze(snapshot)["by_currency"]
    ccy=body.get("currency")
    if ccy not in data:
        raise ValueError("Seleccione una divisa con datos.")
    months=body.get("months",1)
    if isinstance(months,bool) or str(months) not in {str(i) for i in range(1,121)}:
        raise ValueError("El horizonte debe estar entre 1 y 120 meses")
    row=data[ccy]
    income,expense=number(row["income"]),number(row["expense"])
    delta_income=number(body.get("income_change_pct",0))
    delta_expense=number(body.get("expense_change_pct",0))
    one_off=number(body.get("one_off_expense",0))
    if min(delta_income,delta_expense)<-100 or one_off<0:
        raise ValueError("Variación o gasto extraordinario inválidos")
    def project(i,e):
        return number(row["liquid"])+(income*(1+i/100)-expense*(1+e/100))*int(months)-one_off
    scenarios=[]
    for name,i,e in (("Central",delta_income,delta_expense),("Favorable",max(ZERO,delta_income),min(ZERO,delta_expense)),("Adverso",min(ZERO,delta_income),max(ZERO,delta_expense))):
        scenarios.append(dict(name=name,closing_balance=money(project(i,e),ccy),assumptions=f"Ingresos {i:+f} %, gastos {e:+f} %, gasto puntual {money(one_off,ccy)} {ccy}."))
    return dict(currency=ccy,months=int(months),scenarios=scenarios,basis="Proyección lineal del flujo observado en el mes seleccionado, incluso si es parcial. Sin rentabilidad supuesta.")


def advise(snapshot,question):
    import unicodedata
    prompt=text(question,2000)
    if not prompt:
        raise ValueError("Escriba una pregunta.")
    q="".join(c for c in unicodedata.normalize("NFD",prompt.lower()) if not unicodedata.combining(c))
    data=analyze(snapshot)
    facts=[]
    if any(w in q for w in ("factura","suscrip","pago")):
        rows=[r for r in data["obligations"] if "suscrip" not in q or r["kind"]=="subscription"]
        facts=[f'{r["name"]}: {r["remaining"]} {r["currency"]}, {r["state"]} ({r["due"]}).' for r in rows if number(r["remaining"])]
    elif any(w in q for w in ("viaje","objetivo","meta")):
        rows=data["trips"] if "viaje" in q else data["goals"]
        facts=[f'{r["name"]}: faltan {r["remaining"]} {r["currency"]} para la fecha {r["deadline"]}.' for r in rows]
    elif any(w in q for w in ("deuda","prestamo","hipoteca")):
        facts=[f'{r["name"]}: quedan {r["principal"]} {r["currency"]} y la cuota registrada es {r["payment"]}.' for r in data["debts"]]
    elif any(w in q for w in ("presupuesto","categoria","categoría")):
        facts=[f'{r["name"]}: has gastado {r["spent"]} de {r["limit"]} {r["currency"]}. Quedan {r["remaining"]}.' for r in data["budgets"]]
    elif any(w in q for w in ("ahorr","gasto","gastado","gastando")):
        for r in data["forecast"]:
            net=number(r["income"])-number(r["expense"])
            facts.append(f'En el mes registrado entraron {r["income"]} {r["currency"]} y salieron {r["expense"]}. La diferencia es {money(net,r["currency"])} {r["currency"]}.')
    elif any(w in q for w in ("riesgo","invert","coche","pais","país","hipotet","escenario","salario","trabajo")):
        facts.append("Para evaluar ese cambio necesito su importe, plazo y gastos previstos. Puedes introducirlos en el simulador y comparar los saldos.")
    else:
        for r in data["forecast"]:
            facts.append(f'Tienes {r["liquid"]} {r["currency"]} en cuentas líquidas. Tras reservar {r["reserved"]} para pagos registrados, quedan {r["available_after_obligations"]} {r["currency"]}.')
    return dict(answer=" ".join(facts[:4]) if facts else "Me faltan datos registrados para responder a esa pregunta.",facts=facts,
                basis=f'Movimientos, cuentas y planes personales del mes {snapshot["month"]}.')
