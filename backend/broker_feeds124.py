"""Read-only demo feeds. Only in-memory snapshots are used by owner paper."""
from pathlib import Path
import asyncio,json,logging,math,os,subprocess,sys,time
from decimal import Decimal
from backend.personal_finance import unseal
from paper_trading import native_fx124 as fx

ROOT=Path(__file__).resolve().parents[1]
LOG=logging.getLogger(__name__)


def save(directory,venue,**fields):
    p=directory/("paper-"+("tws" if venue=="ibkr_demo" else venue)+"-112.json")
    tmp=p.with_suffix(".tmp")
    data=dict(checked=time.time(),orders_enabled=False,books=fx.summary(venue),**fields)
    tmp.write_text(json.dumps(data,allow_nan=False),encoding="utf-8")
    os.replace(tmp,p)


def supervise(worker,provider,venue):
    delay=10
    while not worker.stop.is_set():
        begin=time.monotonic()
        try:
            provider(worker)
        except Exception as exc:
            LOG.warning("Read-only %s: %s",venue,type(exc).__name__)
        finally:
            fx.clear(venue)
        try:save(worker.directory,venue,connected=False,state="offline")
        except OSError:pass
        if time.monotonic()-begin>180:delay=10
        if worker.stop.wait(delay):break
        delay=min(300,delay*2)


def dukascopy(worker):
    d=ROOT/".tools/dukascopy"
    java=ROOT/".tools/android/jdk/jdk-17.0.21.1+2/bin"
    src=Path(__file__).resolve().parents[1]/"extensions/dukascopy/DemoQuotes.java"
    cp=(d/"cp.txt").read_text().strip()+os.pathsep+"."
    secret=unseal((ROOT/"data/qunbit-v02/dukascopy-demo.vault").read_bytes())
    if secret.get("kind")!="dukascopy-demo":raise ValueError("demo only")
    flags=getattr(subprocess,"CREATE_NO_WINDOW",0)
    subprocess.run([str(java/"javac.exe"),"-proc:none","-cp",cp,"-d",str(d),str(src)],
        cwd=d,check=True,timeout=60,creationflags=flags,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    proc=subprocess.Popen([str(java/"java.exe"),"-Xmx384m","-Djava.awt.headless=true","-cp",cp,
        "DemoQuotes","stream"],cwd=d,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,text=True,encoding="utf-8",creationflags=flags)
    worker.duk_process=proc
    try:
        proc.stdin.write(secret["user"]+"\n"+secret["password"]+"\n")
        proc.stdin.flush()
        ready=False
        due=0
        for line in proc.stdout:
            if worker.stop.is_set():break
            fields=line.strip().split()
            if fields==["CONNECTED_DEMO"]:ready=True
            if not ready:continue
            now=time.time()
            if len(fields) in (4,7):
                kind,pair,stamp,*values=fields
                symbol=pair.replace("/","")
                if symbol not in fx.PAIRS:continue
                t=int(stamp)/1000
                if kind=="QUOTE" and len(values)==4:
                    bid,ask,b,a=map(Decimal,values)
                    # FX: cap paper fills at 0.1% of displayed million-unit lots.
                    fx.publish("dukascopy",symbol,t,bid,ask,b*1000,a*1000,now)
                elif kind=="BAR" and len(values)==1:
                    fx.add_bar("dukascopy",symbol,t,float(values[0]),now)
            if now>=due:
                save(worker.directory,"dukascopy",connected=True,demo=True,state="demo_read_only")
                due=now+10
    finally:
        proc.stdin.close()
        if proc.poll() is None:proc.terminate()
        proc.wait(timeout=8)
        worker.duk_process=None


def tws(worker):
    if str(ROOT/".tools/ibkr/python") not in sys.path:
        sys.path.append(str(ROOT/".tools/ibkr/python"))
    loop=asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:loop.run_until_complete(ib_session(worker))
    finally:
        for t in asyncio.all_tasks(loop):t.cancel()
        loop.run_until_complete(asyncio.sleep(0))
        loop.close()

async def ib_session(worker):
    from ib_async import IB,Forex,StartupFetch,Stock
    from backend.ibkr_demo112 import allowed
    api=IB()
    try:
        await api.connectAsync("127.0.0.1",7497,clientId=1247,timeout=8,
                               readonly=True,fetchFields=StartupFetch(0))
        if not allowed(api.managedAccounts()):raise ValueError("unconfirmed demo")
        api.reqMarketDataType(1)
        contracts=await asyncio.wait_for(api.qualifyContractsAsync(*(Forex(x) for x in fx.PAIRS)),15)
        streams={}
        fresh={}
        def changed(t):
            pair=t.contract.symbol+t.contract.currency
            if pair not in fx.PAIRS or t.marketDataType!=1 or not t.time:return
            for tick in t.ticks:
                if tick.tickType in (1,2):fresh[pair,tick.tickType]=t.time.timestamp()
            stamp=min(fresh.get((pair,i),0) for i in (1,2))
            if stamp<=0 or not all(v is not None and math.isfinite(v) and v>0
                    for v in (t.bid,t.ask,t.bidSize,t.askSize)) or t.bid>t.ask:return
            fx.publish("ibkr_demo",pair,stamp,t.bid,t.ask,t.bidSize,t.askSize,time.time())
        for contract in contracts:
            if contract and contract.currency=="USD" and contract.secType=="CASH":
                t=api.reqMktData(contract)
                streams[contract.symbol]=t
                t.updateEvent+=changed
        if not streams:raise ValueError("no FX")
        stock=None
        try:
            api.reqMarketDataType(3)
            stock=api.reqMktData(Stock("AAPL","SMART","USD"))
            api.reqMarketDataType(1)
        except ValueError:pass
        due=report=0
        while not worker.stop.is_set() and api.isConnected():
            now=time.time()
            if now>=due:
                stamp=await asyncio.wait_for(api.reqCurrentTimeAsync(),8)
                if abs(stamp.timestamp()-time.time())>6:raise ValueError("clock skew")
                for t in streams.values():
                    bars=await api.reqHistoricalDataAsync(t.contract,"","1 D","5 mins","BID",
                                      False,formatDate=2,timeout=10)
                    known=time.time()
                    for b in bars[-145:]:
                        fx.add_bar("ibkr_demo",t.contract.symbol+"USD",b.date.timestamp()+300,float(b.close),known)
                due=max(now+30,(int(now//300)+1)*300+3)
            if now>=report:
                save(worker.directory,"ibkr_demo",state="demo_read_only",connected=True,demo=True,
                     fx_book=bool(fx.summary("ibkr_demo")),symbol="AAPL",data_type=stock.marketDataType if stock else None,
                     quote_observed=bool(stock and 0<stock.bid<=stock.ask))
                report=now+10
            await asyncio.sleep(.5)
    finally:
        api.disconnect()

def saxo_publish(symbol,row,now):
    from backend.global_quotes114 import FX,quality,_dated
    uid,size=FX[symbol]
    q=row.get("Quote",{})
    if (row.get("Uic")!=uid or row.get("AssetType")!="FxSpot" or quality(row,now)!="book_only"
            or q.get("PriceSourceType")!="Firm" or q.get("Amount")!=size
            or q.get("ErrorCode")!="None" or min(q["BidSize"],q["AskSize"])<size):
        return False
    return fx.publish("saxo_sim",symbol,_dated(row["LastUpdated"]),q["Bid"],q["Ask"],size,size,now)


def saxo_history(symbol,root,headers):
    from backend.global_quotes114 import FX,_read,_dated
    uid,_=FX[symbol]
    if fx.history("saxo_sim",symbol,time.time()):return
    rows,at=_read(root+f"/chart/v3/charts?Uic={uid}&AssetType=FxSpot&Horizon=5&Count=144",headers)
    for bar in rows["Data"]:
        t=_dated(bar.get("Time"))
        if t and 0<bar.get("CloseBid",0)<=bar.get("CloseAsk",0):
            fx.add_bar("saxo_sim",symbol,t+300,bar["CloseBid"],at)


def saxo_refresh(symbol):
    from backend.global_quotes114 import FX,_read
    from backend.paper_brokers112 import SIM
    uid,size=FX[symbol]
    saved=unseal((ROOT/"data/qunbit-v02/saxo-sim.vault").read_bytes())
    if saved["kind"]!="saxo-sim":return
    row,at=_read(SIM+f"/trade/v1/infoprices?Uic={uid}&AssetType=FxSpot&Amount={size}&FieldGroups=Quote",
                {"Authorization":"Bearer "+saved["access_token"]})
    saxo_publish(symbol,row,at)
