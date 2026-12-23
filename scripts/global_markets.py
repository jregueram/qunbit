"""Read-only SIM venue sampling. A listed venue does not grant data rights."""
import json
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode
from backend.cross_assets import _read
from backend.personal_finance import unseal


def quality(row, now):
    q = row.get("Quote", {})
    if 'NoAccess' in (q.get('PriceTypeBid'), q.get('PriceTypeAsk')):
        return 'no_access'
    if q.get("DelayedByMinutes") != 0:
        return "delayed_or_unknown"
    if q.get("MarketState") != "Open":
        return "closed_or_unknown"
    if any(q.get('PriceType'+side) != 'Tradable' for side in ('Bid','Ask')):
        return 'indicative'
    try:
        stamp = datetime.fromisoformat(row['LastUpdated'].replace('Z','+00:00'))
        if not stamp.tzinfo or not 0 <= now-stamp.timestamp() <= 10:
            return 'stale'
        if 0 < q['Bid'] <= q['Ask'] < float('inf') and min(q['BidSize'],q['AskSize']) > 0:
            return 'book_only'
    except (ValueError, KeyError, TypeError):
        pass
    return 'incomplete'


def scan(directory, limit=20):
    headers = {'Authorization':'Bearer '+unseal((directory/'saxo-sim.vault').read_bytes())['access_token']}
    def get(path, **args):
        time.sleep(1.25)
        return _read('https://gateway.saxobank.com/sim/openapi/'+path+'?'+urlencode(args), headers)[0]

    venues = get('ref/v1/exchanges')['Data']
    lookup = {v['ExchangeId']:v['CountryCode'] for v in venues}
    out = directory/'global-sim-samples.json'
    state = json.loads(out.read_text()) if out.exists() else {}
    first = 'SIBE LSE_SETS LSE_ETF XETR HKEX ASX TYO TYOn SWX PAR AMS MIL SGX TSX SBFX CME MTU'.split()
    ids = list(dict.fromkeys([x for x in first if x in lookup]+list(lookup)))
    for ex in sorted(ids,key=lambda x:state.get(x,{}).get('checked',0))[:limit]:
        record = dict(country=lookup[ex],checked=time.time())
        try:
            page = state.get(ex,{}).get('next',0)
            rows = get('ref/v1/instruments',ExchangeId=ex,**{'$top':1,'$skip':page})
            record['next'] = page+1 if rows.get('__next') else 0
            record['status'] = 'empty'
            for item in rows['Data'][:1]:
                if item.get('ExchangeId') != ex:
                    record['status'] = 'venue_mismatch'
                    continue
                args = dict(Uic=item['Identifier'],AssetType=item['AssetType'])
                record.update(args, currency=item.get('CurrencyCode'))
                row = get('trade/v1/infoprices',**args,FieldGroups='Quote')
                record['status'] = (quality(row,time.time()) if all(row.get(k)==v for k,v in args.items())
                                    else 'identity_mismatch')
        except Exception as exc:
            if getattr(exc,'code',0) in (401,429):
                raise
            record['status'] = type(exc).__name__+str(getattr(exc,'code',''))
        state[ex] = record
        temp = out.with_suffix('.tmp')
        temp.write_text(json.dumps(state))
        temp.replace(out)
    return len(lookup), len(set(lookup.values()))


if __name__ == '__main__':
    print(scan(Path('data/qunbit-v02')))
