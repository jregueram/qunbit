"""Owner-private securities research using provider-published delayed records.

No broker orders, no currency conversion of holdings, no fabricated depth.
Raw restricted venue data never enters the public market catalogue or
multiuser dashboard. Only counts, status and source provenance are exposed.
"""
import csv,io,json,math,re,sqlite3,time,zipfile,threading,logging,html
from pathlib import Path
from urllib.request import Request,build_opener,HTTPSHandler
from urllib.parse import urlparse,urljoin
from datetime import datetime,timezone
from decimal import Decimal as D
from contextlib import closing
from collections import defaultdict
from hashlib import sha256
from paper_trading.v2_market import FixedEndpoint
import ssl,certifi

LOG=logging.getLogger(__name__)
BME="https://www.bolsasymercados.es"
BME_PAGE=BME+"/es/bme-exchange/regulacion/mifid/renta-variable/ficheros-transparencia.html"
EUR="https://marketdata.euronext.com/data-reporting-service/trades-file/download/"
CNMV="https://www.cnmv.es/portal/publicaciones/descarga-informacion-individual?lang=es"
MAX_COMPRESSED=20_000_000;MAX_CSV=120_000_000
ISIN=re.compile(r"[A-Z]{2}[A-Z0-9]{9}[0-9]")
SCHEMA="""
CREATE TABLE IF NOT EXISTS source_checks(source TEXT PRIMARY KEY,checked REAL NOT NULL,state TEXT NOT NULL,
 records INTEGER NOT NULL,instruments INTEGER NOT NULL,digest TEXT,error TEXT,latest_event REAL);
CREATE TABLE IF NOT EXISTS reference_bars(source TEXT NOT NULL,venue TEXT NOT NULL,isin TEXT NOT NULL,
 asset_class TEXT NOT NULL,currency TEXT NOT NULL,bucket INTEGER NOT NULL,event REAL NOT NULL,
 publication REAL NOT NULL,received REAL NOT NULL,price TEXT NOT NULL,trade_id TEXT NOT NULL,
 digest TEXT NOT NULL,PRIMARY KEY(source,venue,isin,currency,bucket));
CREATE TABLE IF NOT EXISTS forecasts(source TEXT NOT NULL,venue TEXT NOT NULL,isin TEXT NOT NULL,
 currency TEXT NOT NULL,entry_bucket INTEGER NOT NULL,known REAL NOT NULL,target_after REAL NOT NULL,
 predicted REAL NOT NULL,entry_price TEXT NOT NULL,realized REAL,observed REAL,
 PRIMARY KEY(source,venue,isin,currency,entry_bucket));
"""
def connect(directory):
    db=sqlite3.connect(Path(directory)/"securities-research98.sqlite3",timeout=3)
    db.execute("PRAGMA journal_mode=WAL");db.executescript(SCHEMA)
    return db
def ts(raw):
    t=datetime.fromisoformat(raw)
    if t.utcoffset() is None:raise ValueError("timezone_required")
    return t.timestamp()
def get(url,limit,*,timeout=12):
    p=urlparse(url)
    if p.scheme!="https" or p.hostname not in ("www.bolsasymercados.es","marketdata.euronext.com","www.cnmv.es","internet.cnmv.es"):
        raise ValueError("source_not_allowlisted")
    op=build_opener(FixedEndpoint(),HTTPSHandler(context=ssl.create_default_context(cafile=certifi.where())))
    with op.open(Request(url,headers={"User-Agent":"Qunbit owner internal market research","Accept":"*/*"}),timeout=timeout) as f:
        raw=f.read(limit+1)
    if len(raw)>limit:raise ValueError("source_size_limit")
    return raw,time.time()
def isin_ok(s):
    if not ISIN.fullmatch(s or ""):return False
    digits="".join(str(ord(x)-55) if x.isalpha() else x for x in s)
    return sum(int(x)*(2 if i%2 else 1)//10+int(x)*(2 if i%2 else 1)%10 for i,x in enumerate(reversed(digits)))%10==0
def rows_csv(raw,source,kind,now):
    """Only continuous regular monetary trades; no cancelled/amended records."""
    text=io.TextIOWrapper(io.BytesIO(raw),encoding="utf-8-sig",errors="strict",newline="")
    if source.startswith("euronext"):
        line=text.readline()
        if "Euronext" not in line or "delayed data" not in line.lower():raise ValueError("euronext_source_header")
        reader=csv.DictReader(text)
        fields=("TradingDateTime","PublicationDateTime","MifidInstrumentID","MifidPrice","MifidQuantity",
                "MifidPriceNotation","MifidCurrency","Venue","TradeUniqueIdentifier")
        if not set(fields)<=set(reader.fieldnames or []):raise ValueError("euronext_schema")
        def parse(x):
            if (x["MmtMarketMechanism"]!="1" or x["MmtModificationIndicator"]!="-" or x["MmtBenchMarkIndicator"]!="-"
                or x["MmtContributionToPrice"]!="-" or x["MmtContingentTransactionIndicator"]!="-" or x.get("MissingPrice")):return None
            return [x[k] for k in fields]
    else:
        reader=csv.DictReader(text,delimiter=";")
        fields=("TradingDateTime","PublicationDateTime","InstrumentIdentificationCode","Price","Quantity",
                "PriceNotation","PriceCurrency","VenueOfExecution","TransactionIdentificationCode")
        if not set(fields)<=set(reader.fieldnames or []):raise ValueError("bme_schema")
        def parse(x):
            if x["TradingSystem"]!="CLOB" or x.get("MissingPrice") or x.get("Flags") not in ("","ALGO"):return None
            return [x[k] for k in fields]
    bins={};n=0;identities=set()
    for x in reader:
        v=parse(x)
        if not v:continue
        event,published,isin,price,qty,notation,ccy,venue,tradeid=v
        if not isin_ok(isin) or ccy not in ("EUR","USD","GBP","CHF") or ccy=="CHF" or notation!="MONE":continue
        if not re.fullmatch(r"[A-Z0-9]{4}",venue or "") or not tradeid:continue
        try:
            a,b=ts(event),ts(published);p,q=D(price),D(qty)
            if not p.is_finite() or not q.is_finite() or p<=0 or q<=0:continue
            if not 0<a<=now-900 or not a-1<=b<=now or a<now-3*86400:continue
            # 15 minute windows cannot be used for execution. Use last
            # eligible trade, never manufacture a close or a bid/ask.
            bucket=int(a//900)*900+900
            if bucket>now-900:continue
        except (ValueError,TypeError,ArithmeticError,OverflowError):continue
        key=(venue,isin,ccy,bucket);record=(source,venue,isin,kind,ccy,bucket,a,b,now,str(p),tradeid)
        prev=bins.get(key)
        if prev is None or (a,tradeid)>(prev[6],prev[10]):bins[key]=record
        n+=1;identities.add((venue,isin,ccy))
    return list(bins.values()),n,len(identities)
def unzip(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        files=[x for x in z.infolist() if x.filename in ("Trades_Equities.csv","Trades_ETFSFunds.csv")]
        if len(files)!=1 or files[0].file_size>MAX_CSV:raise ValueError("archive_schema")
        with z.open(files[0]) as f:body=f.read(MAX_CSV+1)
        if len(body)>MAX_CSV:raise ValueError("archive_limit")
        return body
def bme_files(segment):
    raw,_=get(BME_PAGE,2_000_000);page=raw.decode("utf-8")
    configs=[json.loads(html.unescape(x)) for x in re.findall(r'data-six-dialog="([^"]+)"',page)]
    item=[c for c in configs if c.get("segment")==segment and c.get("prefix")=="POST"]
    if len(item)!=1:raise ValueError("bme_component")
    u=item[0]["react_component_path"]+".documents.POST."+segment+".json"
    raw,_=get(u,2_000_000);rows=json.loads(raw)
    files=[]
    for x in rows:
        path=x.get("path","")
        if re.fullmatch(r"/descargas/transparencia/"+segment+r"/POST_"+segment+r"_\d{8}_\d{4}\.csv",path):
            files.append(path)
    # A bounded sample spread over the most recent published half-hours.
    chosen={};now=time.time()
    for path in sorted(set(files),reverse=True):
        t=datetime.strptime(path[-17:-4],"%Y%m%d_%H%M").replace(tzinfo=timezone.utc).timestamp()
        if 0<=now-t<=36*3600:chosen.setdefault(int(t//1800),path)
        if len(chosen)>=12:break
    return list(chosen.values())
def store(directory,source,kind,raw,received,*,zipped=False):
    digest=sha256(raw).hexdigest();body=unzip(raw) if zipped else raw
    bars,n,ids=rows_csv(body,source,kind,received)
    with closing(connect(directory)) as db,db:
        db.executemany("""INSERT INTO reference_bars VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(source,venue,isin,currency,bucket) DO UPDATE SET
            event=excluded.event,publication=excluded.publication,received=excluded.received,
            price=excluded.price,trade_id=excluded.trade_id,digest=excluded.digest
            WHERE excluded.event>reference_bars.event""",[(*row,digest) for row in bars])
        db.execute("""INSERT INTO source_checks VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(source) DO UPDATE SET checked=excluded.checked,state=excluded.state,records=excluded.records,
              instruments=excluded.instruments,digest=excluded.digest,error=excluded.error,latest_event=excluded.latest_event""",
            (source,received,"observed_delayed" if n else "no_eligible_records",n,ids,digest,None,max((r[6] for r in bars),default=None)))
    return n
def fail(directory,source,exc):
    with closing(connect(directory)) as db,db:
        db.execute("""INSERT INTO source_checks VALUES(?,?,'unavailable',0,0,NULL,?,NULL)
            ON CONFLICT(source) DO UPDATE SET checked=excluded.checked,state='unavailable',error=excluded.error""",
            (source,time.time(),type(exc).__name__))
def learn(directory,now=None):
    """Fit a conservative reference-price forecast, frozen before its future label.

    The return is an observed price change, not a transaction or simulated PnL.
    Delayed prices and EUR denominations remain explicit; never fund the wallet.
    """
    now=now or time.time()
    with closing(connect(directory)) as db,db:
        for src,venue,isin,ccy in db.execute("""SELECT source,venue,isin,currency FROM reference_bars
                    GROUP BY 1,2,3,4 HAVING count(*)>=3 ORDER BY count(*) DESC LIMIT 200""").fetchall():
            rows=db.execute("""SELECT bucket,event,received,price FROM reference_bars
                   WHERE source=? AND venue=? AND isin=? AND currency=? ORDER BY bucket DESC LIMIT 20""",
                   (src,venue,isin,ccy)).fetchall()[::-1]
            for entry,known,target,price in db.execute("""SELECT entry_bucket,known,target_after,entry_price FROM forecasts
                   WHERE source=? AND venue=? AND isin=? AND currency=? AND realized IS NULL""",(src,venue,isin,ccy)).fetchall():
                later=next((x for x in rows if x[1]>=target and x[2]>=known),None)
                if later:
                    change=float(D(later[3])/D(price)-1)
                    db.execute("""UPDATE forecasts SET realized=?,observed=? WHERE source=? AND venue=? AND isin=? AND currency=?
                         AND entry_bucket=? AND realized IS NULL""",(change,later[2],src,venue,isin,ccy,entry))
            b,e,received,p=rows[-1]
            if not 0<=now-received<=3600 or now-e>1800:continue
            prices=[float(x[3]) for x in rows[-6:]]
            if any(not math.isfinite(x) or x<=0 for x in prices):continue
            changes=[b/a-1 for a,b in zip(prices,prices[1:])]
            prediction=sum(changes)/len(changes)*.5
            db.execute("INSERT OR IGNORE INTO forecasts VALUES(?,?,?,?,?,?,?,?,?,NULL,NULL)",
                       (src,venue,isin,ccy,b,now,now+900,prediction,p))
def refresh(directory):
    for kind,loc,asset in (("EQUITIES","LIS","equity"),("EQUITIES","PAR","equity"),("ETFS_FUNDS","PAR","listed_fund_or_etf")):
        name="euronext_"+loc+"_"+kind
        try:
            raw,received=get(EUR+kind+"/CURRENT_TRADING_DAY/"+loc,MAX_COMPRESSED)
            store(directory,name,asset,raw,received,zipped=True)
        except (OSError,ValueError,KeyError,TypeError,zipfile.BadZipFile,UnicodeError) as e:fail(directory,name,e)
    for segment,asset in (("EQ","equity"),("TF","listed_fund_or_etf")):
        try:
            files=bme_files(segment)
            if not files:raise ValueError("no_bme_files")
            for path in reversed(files):
                raw,received=get(BME+path,4_000_000)
                store(directory,"bme_"+segment,asset,raw,received)
        except (OSError,ValueError,TypeError,KeyError,UnicodeError) as e:fail(directory,"bme_"+segment,e)
    # Public benchmark already supported in the project (not executable).
    try:
        from backend.cross_assets import _ibm
        refs=_ibm()
        with closing(connect(directory)) as db,db:
            db.execute("INSERT OR REPLACE INTO source_checks VALUES(?,?,?,?,?,?,?,?)",
                ("us_alpha_vantage_demo",time.time(),"daily_reference" if refs else "unavailable",
                 len(refs),len(refs),None,None,max((x["source_at"] for x in refs),default=None)))
    except (OSError,ValueError,KeyError,TypeError) as e:fail(directory,"us_alpha_vantage_demo",e)
    learn(directory)
def status(directory):
    from backend.alpaca_paper99 import status as alpaca_status
    alpaca=alpaca_status(directory)
    result={"scope":"owner_internal_research","execution_authority":False,"base_currency":"USD","raw_market_data_exposed":False,
        "alpaca":alpaca,
        "routes":[{"region":"EEUU","type":"Acciones y ETF","provider":"Alpaca IEX",
                    "state":alpaca["state"]},
                   {"region":"España","type":"Acciones y ETF","provider":"BME","state":"delayed_research_only"},
                   {"region":"Europa","type":"Acciones y ETF","provider":"Euronext / IBKR paper",
                    "state":"delayed_research_only"},
                   {"region":"Fondos no cotizados","type":"Fondos indexados NAV","provider":"CNMV / gestora",
                    "state":"nav_and_subscription_rules_required"}],"sources":[]}
    p=Path(directory)/"securities-research98.sqlite3"
    if not p.is_file():return result
    try:
        with closing(sqlite3.connect(p.resolve().as_uri()+"?mode=ro",uri=True,timeout=.1)) as db:
            result["sources"]=[dict(source=s,checked=t,state=v,records=n,instruments=i,latest_event=last,error=err)
                for s,t,v,n,i,last,err in db.execute("SELECT source,checked,state,records,instruments,latest_event,error FROM source_checks ORDER BY source")]
            result["observed_instruments"]=[dict(source=s,kind=k,currency=c,instruments=n,bars=b)
                 for s,k,c,n,b in db.execute("SELECT source,asset_class,currency,count(DISTINCT isin),count(*) FROM reference_bars GROUP BY 1,2,3")]
            result["forecasts"],result["matured"]=db.execute("SELECT count(*),count(realized) FROM forecasts").fetchone()
    except sqlite3.Error:result["temporarily_unavailable"]=True
    return result
class Worker:
    def __init__(self,directory):
        self.directory=Path(directory);self.stop=threading.Event()
        self.thread=threading.Thread(target=self.run,name="securities-reference-research",daemon=True)
    def start(self):self.thread.start()
    def close(self):self.stop.set();self.thread.join(3)
    def run(self):
        while not self.stop.is_set():
            try:refresh(self.directory)
            except Exception as e:LOG.warning("Securities research deferred: %s",type(e).__name__)
            if self.stop.wait(1800):break
