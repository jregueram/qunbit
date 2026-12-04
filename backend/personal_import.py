"""Read local statement text without executing formulas or document instructions."""
import csv
import hashlib
import io
import json
import re
from datetime import datetime
from decimal import Decimal
from xml.etree import ElementTree

from backend.personal_finance import FinanceError, day, identifier


def statement_rows(body):
    fmt=body.get("format")
    raw=body.get("content")
    if not isinstance(raw,str) or not 1<=len(raw)<=250_000:
        raise FinanceError("El extracto debe contener entre 1 y 250.000 caracteres.")
    account=identifier(body.get("account"))
    if fmt=="csv":
        rows=list(csv.DictReader(io.StringIO(raw.lstrip("\ufeff"))))
    elif fmt=="json":
        rows=json.loads(raw)
    elif fmt=="ofx":
        if "<!DOCTYPE" in raw.upper() or "<!ENTITY" in raw.upper():
            raise FinanceError("El extracto contiene declaraciones XML no admitidas.")
        start=raw.upper().find("<OFX>")
        if start<0:
            raise FinanceError("Se necesita un extracto OFX en formato XML.")
        doc=ElementTree.fromstring(raw[start:])
        rows=[]
        for item in doc.findall(".//STMTTRN"):
            stamp=item.findtext("DTPOSTED","")[:8]
            rows.append(dict(date=datetime.strptime(stamp,"%Y%m%d").date().isoformat(),
                             amount=item.findtext("TRNAMT"),external_id=item.findtext("FITID"),
                             description=item.findtext("MEMO") or item.findtext("NAME","")))
    elif fmt=="qif":
        rows=[]
        entry={}
        for line in raw.splitlines():
            if line=="^":
                if entry:
                    datefmt=body.get("date_format")
                    if datefmt not in ("%d/%m/%Y","%m/%d/%Y","%Y-%m-%d"):
                        raise FinanceError("Indica el formato de fecha del QIF.")
                    rows.append(dict(date=datetime.strptime(entry.get("D",""),datefmt).date().isoformat(),
                                     amount=entry.get("T"),description=entry.get("P",entry.get("M","")),category=entry.get("L","Otros")))
                entry={}
            elif line and line[0] in "DTPML":
                entry[line[0]]=line[1:]
        if entry:
            raise FinanceError("El último registro QIF no está cerrado.")
    else:
        raise FinanceError("Formato de extracto no admitido.")
    if not isinstance(rows,list) or not 1<=len(rows)<=1000:
        raise FinanceError("Se admiten de 1 a 1.000 movimientos por extracto.")
    result=[]
    for row in rows:
        if not isinstance(row,dict):
            raise FinanceError("Registro de extracto no válido.")
        amount=str(row.get("amount","")).strip()
        if not re.fullmatch(r"[+-]?\d{1,16}(?:\.\d{1,8})?",amount):
            raise FinanceError("Usa números decimales con punto en el extracto.")
        value=Decimal(amount)
        when=day(row.get("date"))
        description=row.get("description","")
        category=row.get("category") or "Otros"
        ext=row.get("external_id") or row.get("id")
        identity=[account,str(ext)] if ext else [account,when,str(value.normalize()),description]
        key="import-"+hashlib.sha256(json.dumps(identity,ensure_ascii=False).encode()).hexdigest()
        result.append(dict(action="movement",id=key,date=when,account=account,kind="income" if value>0 else "expense",
                           amount=str(abs(value)),description=description,category=category,
                           source="import:"+fmt,external_id=str(ext or "")))
    if len({r["id"] for r in result})!=len(result):
        raise FinanceError("Hay movimientos indistinguibles. Añade un identificador externo único a cada uno.")
    return result
