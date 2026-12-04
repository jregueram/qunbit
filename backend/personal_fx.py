"""Read-only ECB reference rates. Personal amounts and account identifiers stay local."""
import json
import sqlite3
import time
from contextlib import closing
from datetime import date
from decimal import Decimal
from urllib.request import urlopen
from xml.etree import ElementTree

SOURCE = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml"


class ReferenceRates:
    def __init__(self, directory):
        self.path=directory/"personal-reference-rates.sqlite3"

    def refresh(self):
        with closing(sqlite3.connect(self.path,timeout=5)) as db,db:
            db.execute("CREATE TABLE IF NOT EXISTS quotes(day TEXT, currency TEXT, rate TEXT, PRIMARY KEY(day,currency))")
            db.execute("CREATE TABLE IF NOT EXISTS fetch(id INTEGER PRIMARY KEY, checked REAL, error TEXT)")
            last=db.execute("SELECT checked,error FROM fetch WHERE id=1").fetchone()
            now=time.time()
            if last and now-last[0]<(3600 if last[1] else 43200):
                return
            try:
                with urlopen(SOURCE,timeout=5) as response:
                    payload=response.read(1100000)
                tree=ElementTree.fromstring(payload)
                rows=[]
                for block in tree.iter():
                    day=block.get("time")
                    if not day:
                        continue
                    date.fromisoformat(day)
                    for quote in block:
                        currency,rate=quote.get("currency"),quote.get("rate")
                        value=Decimal(rate)
                        if not currency or not value.is_finite() or value<=0:
                            raise ValueError("Cotización inválida")
                        rows.append((day,currency,str(value)))
                    rows.append((day,"EUR","1"))
                if not rows:
                    raise ValueError("Sin cotizaciones fechadas")
                db.executemany("INSERT OR REPLACE INTO quotes VALUES(?,?,?)",rows)
                error=None
            except (OSError,ValueError,TypeError,ArithmeticError,ElementTree.ParseError) as exc:
                error=type(exc).__name__
            db.execute("INSERT OR REPLACE INTO fetch VALUES(1,?,?)",(now,error))

    def quotes(self,as_of):
        self.refresh()
        with closing(sqlite3.connect(self.path,timeout=5)) as db:
            day=db.execute("SELECT max(day) FROM quotes WHERE day<=?",(as_of,)).fetchone()[0]
            rates=dict(db.execute("SELECT currency,rate FROM quotes WHERE day=?",(day,)))
            return dict(date=day,rates=rates,source=SOURCE,kind="reference")


def consolidated(accounts,base,quotes):
    rates=quotes["rates"]
    total=Decimal(0)
    missing=set()
    for account in accounts:
        code=account["currency"]
        amount=Decimal(account["balance"])
        if code==base or amount==0:
            total+=amount
        elif code in rates and base in rates:
            total+=amount*Decimal(rates[base])/Decimal(rates[code])
        else:
            missing.add(code)
    from backend.personal_finance import CURRENCIES
    return dict(currency=base,covered_total=str(total.quantize(Decimal(1).scaleb(-CURRENCIES[base]))),
                complete=not missing,missing=sorted(missing),as_of=quotes["date"],source=quotes["source"])
