"""Only SIM, no external orders. Each observation must match its requested lot."""
import time
from urllib.parse import urlencode
from backend.cross_assets import _read, _dated
from paper_trading.global_shadow114 import observe
from scripts.global_markets import quality

FX = {'EURUSD':(21,1000),'GBPUSD':(31,1000),'AUDUSD':(4,1000),
      'NZDUSD':(37,1000),'XAGUSD':(8177,10),'XAUUSD':(8176,1)}


def sample(directory, root, headers):
    result={}
    for symbol,(uid,qty) in FX.items():
        try:
            query=urlencode(dict(Uic=uid,AssetType='FxSpot',Amount=qty,FieldGroups='Quote'))
            row,_=_read(root+'/trade/v1/infoprices?'+query,headers)
            result[symbol]=saxo_book(directory,symbol,row)
            from backend.broker_feeds124 import saxo_publish,saxo_history
            if saxo_publish(symbol,row,time.time()):saxo_history(symbol,root,headers)
        except Exception as exc:
            result[symbol]=type(exc).__name__
            if getattr(exc,'code',0) in (401,403,429):
                break
    return result


def saxo_book(directory,symbol,row):
    uid,qty=FX[symbol]
    q=row.get('Quote') or {}
    if row.get('Uic')!=uid or row.get('AssetType')!='FxSpot':
        return 'identity'
    state=quality(row,time.time())
    if state!='book_only':
        return state
    if q.get('PriceSourceType')!='Firm' or q.get('Amount')!=qty or q.get('ErrorCode')!='None':
        return 'terms'
    return observe(directory,'SaxoSIM:'+symbol,_dated(row['LastUpdated']),
                   q['Bid'],q['Ask'],q['BidSize'],q['AskSize'],qty)


def iex_book(directory,symbol,row):
    if row.get('bx')!='V' or row.get('ax')!='V':
        return 'venue'
    return observe(directory,'IEX:'+symbol,_dated(row['t']),row['bp'],row['ap'],
                   row.get('bs') or 0,row.get('as') or 0,1)
