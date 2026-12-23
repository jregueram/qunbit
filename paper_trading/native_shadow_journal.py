"""Atomic native research ledger; deliberately separate from production accounts.

Opening balances must be supplied by an independently reconciled cutover plan.
This module does NOT convert legacy balances or approve a production cutover.
"""
from contextlib import closing,contextmanager
from dataclasses import asdict
from hashlib import sha256
import json,re,sqlite3
from pathlib import Path
from paper_trading.native_currency import CURRENCIES,decimal,apply,NativeInputError

SCHEMA="""
CREATE TABLE IF NOT EXISTS opening(id INTEGER PRIMARY KEY CHECK(id=1), digest TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS balances(venue TEXT, currency TEXT, amount TEXT NOT NULL, PRIMARY KEY(venue,currency));
CREATE TABLE IF NOT EXISTS positions(venue TEXT, market TEXT, base TEXT, quantity TEXT NOT NULL, PRIMARY KEY(venue,market,base));
CREATE TABLE IF NOT EXISTS fills(request_id TEXT PRIMARY KEY, digest TEXT NOT NULL, payload TEXT NOT NULL);
"""
def encode(x):return json.dumps(x,sort_keys=True,separators=(",",":"),ensure_ascii=True,allow_nan=False)
def hash_text(x):return sha256(x.encode("utf-8")).hexdigest()
def nonempty(x):
    if not isinstance(x,str) or not re.fullmatch(r"[A-Za-z0-9._:/-]{1,160}",x):raise NativeInputError("invalid_identity")
    return x
class ShadowJournal:
    def __init__(self,path):
        self.path=Path(path).resolve()
        # Explicit namespace, no reuse of any operational ledger or its SQLite files.
        if self.path.name!="native-currency-shadow.sqlite3" or "qunbit-v02" in self.path.parts or self.path.exists() and self.path.is_symlink():
            raise NativeInputError("shadow_path_required")
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with closing(sqlite3.connect(self.path,timeout=3)) as c,c:c.executescript(SCHEMA)
    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path,timeout=3,isolation_level=None)) as c:
            c.execute("BEGIN IMMEDIATE")
            try:yield c;c.commit()
            except BaseException:c.rollback();raise
    @staticmethod
    def _balances(c):
        return {(v,s):decimal(a) for v,s,a in c.execute("SELECT venue,currency,amount FROM balances")}
    @staticmethod
    def _positions(c):
        return {(v,m,b):decimal(q) for v,m,b,q in c.execute("SELECT venue,market,base,quantity FROM positions")}
    def snapshot(self):
        with closing(sqlite3.connect(self.path,timeout=3)) as c:
            c.execute("BEGIN")
            return self._balances(c),self._positions(c)
    def initialize(self,*,source_digest,cutover_id,cash,positions):
        if not isinstance(source_digest,str) or not re.fullmatch(r"[0-9a-f]{64}",source_digest):
            raise NativeInputError("legacy_receipt_required")
        nonempty(cutover_id)
        bs=[];ps=[]
        for (v,s),a in sorted(cash.items()):
            nonempty(v)
            if s not in CURRENCIES:raise NativeInputError("unsupported_reference")
            bs.append((v,s,str(decimal(a))))
        for (v,m,b),q in sorted(positions.items()):
            for x in (v,m,b):nonempty(x)
            ps.append((v,m,b,str(decimal(q))))
        payload=encode(dict(kind="reconciled_opening_input_required",source_digest=source_digest,cutover_id=cutover_id,cash=bs,positions=ps))
        digest=hash_text(payload)
        with self.transaction() as c:
            old=c.execute("SELECT digest FROM opening WHERE id=1").fetchone()
            if old:
                if old[0]!=digest:raise NativeInputError("opening_conflict")
                return "already_initialized"
            c.execute("INSERT INTO opening VALUES(1,?,?)",(digest,payload))
            c.executemany("INSERT INTO balances VALUES(?,?,?)",bs)
            c.executemany("INSERT INTO positions VALUES(?,?,?,?)",ps)
        return "initialized"
    def record(self,request_id,fill):
        nonempty(request_id)
        payload=encode({k:str(v) for k,v in asdict(fill).items()})
        digest=hash_text(payload)
        if fill.currency not in CURRENCIES or fill.side not in ("buy","sell"):raise NativeInputError("unsupported_route")
        for x in (fill.venue,fill.market,fill.base):nonempty(x)
        for x in (fill.quantity,fill.price,fill.gross):decimal(x,positive=True)
        if decimal(fill.fee)>=decimal(fill.gross):raise NativeInputError("cost_exceeds_gross")
        with self.transaction() as c:
            if not c.execute("SELECT id FROM opening").fetchone():raise NativeInputError("opening_required")
            old=c.execute("SELECT digest FROM fills WHERE request_id=?",(request_id,)).fetchone()
            if old:
                if old[0]!=digest:raise NativeInputError("request_conflict")
                return "already_recorded"
            cash,pos=apply(self._balances(c),self._positions(c),fill)
            ck=(fill.venue,fill.currency);pk=(fill.venue,fill.market,fill.base)
            c.execute("INSERT INTO balances VALUES(?,?,?) ON CONFLICT(venue,currency) DO UPDATE SET amount=excluded.amount",(*ck,str(cash[ck])))
            c.execute("INSERT INTO positions VALUES(?,?,?,?) ON CONFLICT(venue,market,base) DO UPDATE SET quantity=excluded.quantity",(*pk,str(pos[pk])))
            c.execute("INSERT INTO fills VALUES(?,?,?)",(request_id,digest,payload))
        return "recorded"
