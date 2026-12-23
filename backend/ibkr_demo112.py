"""Local read-only TWS demo check. No account identifiers or balances in output."""
import asyncio
import json
import logging
import math
from pathlib import Path
import sys
from datetime import datetime, timezone

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / '.tools/ibkr/python'))
if __name__=="__main__":logging.disable(logging.CRITICAL)

def allowed(accounts):
    return bool(accounts) and all(a.startswith('DU') and a[2:].isdigit() for a in accounts)

async def check():
    from ib_async import IB, Stock, Forex, StartupFetch
    api = IB()
    codes = set()
    api.errorEvent += lambda req, code, *args: codes.add(code)
    result = dict(connected=False, demo=False, orders_enabled=False)
    try:
        await api.connectAsync('127.0.0.1',7497,clientId=1127,timeout=8,
                               readonly=True,fetchFields=StartupFetch(0))
        result['connected'] = api.isConnected()
        if not allowed(api.managedAccounts()):
            result['state']='unconfirmed_demo'
            return result
        result['demo']=True
        stamp=await asyncio.wait_for(api.reqCurrentTimeAsync(),6)
        result['server_time']=stamp.isoformat()
        result['clock_difference_seconds']=round(abs((datetime.now(timezone.utc)-stamp).total_seconds()),1)
        api.reqMarketDataType(1)
        pairs=['EURUSD','GBPUSD','AUDUSD','NZDUSD','USDJPY','USDCAD','USDCHF']
        streams=[]
        result["books"]={}
        try:
            contracts=await asyncio.wait_for(api.qualifyContractsAsync(*(Forex(x) for x in pairs)),8)
            for x in contracts:
                if x is not None:
                    streams.append((x,api.reqMktData(x)))
            await asyncio.sleep(6)
            now=datetime.now(timezone.utc)
            for x,t in streams:
                pair=x.symbol+x.currency
                age=(now-t.time).total_seconds() if t.time and t.time.tzinfo else None
                valid=bool(t.marketDataType==1 and age is not None and 0<=age<=10
                           and all(v is not None and math.isfinite(v) and v>0
                                   for v in (t.bid,t.ask,t.bidSize,t.askSize)) and t.bid<=t.ask)
                book=dict(kind=t.marketDataType,valid=valid,quote_currency=x.currency)
                if valid:
                    book.update(bid=t.bid,ask=t.ask,bid_size=t.bidSize,ask_size=t.askSize,
                                received_at=t.time.timestamp(),expires_at=t.time.timestamp()+10)
                result["books"][pair]=book
        except (ValueError,TypeError,asyncio.TimeoutError) as exc:
            result["fx_error"]=type(exc).__name__
        finally:
            for x,t in streams:api.cancelMktData(x)
        result["fx_type"]=result["books"].get("EURUSD",{}).get("kind")
        result["fx_book"]=result["books"].get("EURUSD",{}).get("valid",False)
        contracts=await asyncio.wait_for(api.qualifyContractsAsync(Stock('AAPL','SMART','USD')),10)
        if not contracts:
            result['state']='contract_unavailable'
            return result
        result['symbol']=contracts[0].symbol
        api.reqMarketDataType(3)
        ticker=api.reqMktData(contracts[0])
        try:
            await asyncio.sleep(15)
            result['quote_observed']=bool(ticker.bid and ticker.ask and 0<ticker.bid<=ticker.ask and math.isfinite(ticker.ask))
            result['data_type']=ticker.marketDataType
            result['last_available']=bool(ticker.last and ticker.last>0)
            result['close_available']=bool(ticker.close and ticker.close>0)
        finally:
            api.cancelMktData(contracts[0])
        result['state']='demo_read_only'
        return result
    except Exception as exc:
        result['state']=type(exc).__name__
        return result
    finally:
        api.disconnect()
        result['codes']=sorted(codes)

if __name__=='__main__':
    report=asyncio.run(check())
    report['checked_utc']=datetime.now(timezone.utc).isoformat()
    print(json.dumps(report))
