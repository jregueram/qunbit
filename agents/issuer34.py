"""Public headline to issuer mapping. Distinct from the global macro committee."""
from datetime import datetime,timezone
from hashlib import sha256
from urllib.parse import urlsplit
import math,re,unicodedata

from agents import editorial

VERSION="news34.1"
NAMES={
    "NVDA":"nvidia|jensen huang|nvda", "AAPL":"apple inc|tim cook|aapl|apple shares|apple stock|acciones de apple",
    "MSFT":"microsoft|satya nadella|msft","AMZN":"amazon|andy jassy|amzn","GOOGL":"google|alphabet|sundar pichai|googl",
    "META":"meta platforms|mark zuckerberg|meta shares|meta stock","JPM":"jpmorgan|jp morgan|jamie dimon",
    "TSLA":"tesla|tsla","AMD":"advanced micro devices|amd","INTC":"intel|intc","TSM":"tsmc|taiwan semiconductor",
    "AVGO":"broadcom|avgo","MU":"micron technology|micron shares","NFLX":"netflix|nflx","ORCL":"oracle corp|oracle shares|orcl",
    "IBM":"ibm","DIS":"wal(t )?disney|disney shares","PLTR":"palantir|pltr","WMT":"walmart",
    "BABA":"alibaba","PYPL":"paypal","BAC":"bank of america","QCOM":"qualcomm","UBER":"uber technologies|uber shares",
    "PFE":"pfizer","NVO":"novo nordisk","KO":"coca cola","XOM":"exxonmobil|exxon mobil","CVX":"chevron",
    "ABNB":"airbnb","NKE":"nike","TM":"toyota","SHOP":"shopify","HSBC":"hsbc","HOOD":"robinhood markets",
}
PATTERNS={k:re.compile(r"\b(?:"+v+r")\b") for k,v in NAMES.items()}
HALT=r"(?:trading (?:in \w+ )?(?:has been |is )?(?:halted|suspended)|suspende(?:n)? la cotizacion|cotizacion suspendida)"
UNCERTAIN=r"\b(may|could|might|if|risk|rumou?r|reportedly|would|plan|considera|podria|posible|riesgo|niega|denies|not|no|resumes?|resumption|lifted|reanuda\w*)\b|\?"
CATEGORIES=(
    ("Restricciones a la exportación",r"export controls?|export (?:ban|restrictions?|rules?|curbs?)|match act|exportacion(?:es)?|restrictions? (?:on|a) (?:ai |chip )?exports?"),
    ("Dirección y sucesión",r"ceo|jensen huang|succession|sucesion|director ejecutivo|resigns?|dimite|leadership"),
    ("Investigación o litigio",r"lawsuit|investigation|probe|litigio|investigacion|fraud|demanda judicial"),
    ("Resultados y previsiones",r"guidance|earnings|outlook|forecast|beneficios|resultados|previsiones|quarterly"),
    ("Caída de precio",r"tumbles?|slid(?:e|es)|plunges?|cae|caida|desploma|drop(?:s|ped)?|falls?|fell"),
)
SUSPENDED="Suspensión de negociación"
def norm(s):
    return " ".join("".join(c for c in unicodedata.normalize("NFKD",s.casefold()) if not unicodedata.combining(c)).split())

def identify(title):
    t=norm(title)
    if re.search(r"\b(?:tokens?|tokenized|tokenised|tokenizad[ao]s?|xstocks?|perpetuals?|nvdaon|nvdax|ainvda|nvdag|usdt)\b",t):
        return ()
    return tuple(k for k,p in PATTERNS.items() if p.search(t))

def event(title):
    t=norm(title)
    if re.search(HALT,t) and not re.search(UNCERTAIN,t):return SUSPENDED
    return next((name for name,p in CATEGORIES if re.search(r"\b(?:"+p+r")\b",t)),"Actualidad de empresa")

def time_of(value):
    dt=datetime.fromisoformat(value)
    if dt.utcoffset() is None:raise ValueError("undated")
    return dt.timestamp()

def iso(t):return datetime.fromtimestamp(t,timezone.utc).isoformat()

def stories(records,now):
    feeds={**editorial.MARKET_FEEDS,**editorial.ISSUER_FEEDS,
        "editorial":(editorial.SOURCE,("www.bbc.com","www.bbc.co.uk"),""),
        "mundo":("BBC News Mundo",("www.bbc.com","www.bbc.co.uk"),"")}
    items=[]
    statuses=[]
    seen=set()
    for key,(name,domain,_) in feeds.items():
        record=records.get(key) or {}
        at=record.get("timestamp")
        ok=type(at) in (float,int) and math.isfinite(at) and 0<=now-at<3600
        if key in editorial.ISSUER_FEEDS:
            statuses.append(dict(source=name,status="fresh" if ok else "unavailable",received_at=iso(at) if ok else None))
        if not ok:continue
        for doc in (record.get("data") or [])[:40]:
            try:
                published=time_of(doc["published_at"])
                if not published<=at or not 0<=now-published<72*3600:continue
                url=urlsplit(doc["url"])
                allowed=domain if isinstance(domain,tuple) else (domain,)
                if url.scheme!="https" or url.netloc not in allowed or not url.path.startswith("/"):continue
                clean=url._replace(query="",fragment="").geturl()
                symbols=identify(doc["title"])
                if not symbols or clean in seen:continue
                seen.add(clean)
                items.append(dict(source=name,url=clean,symbols34=list(symbols),title=doc["title"],
                    summary=doc.get("summary") or "",published_at=iso(published),received_at=iso(at),
                    language=doc.get("language","en"),economic_topics=[event(doc["title"])],
                    desk34="BBC" if name.startswith("BBC") else name))
            except (AttributeError,TypeError,ValueError,KeyError,OverflowError,OSError):continue
    return sorted(items,key=lambda x:x["published_at"],reverse=True),statuses

def merge(panel,records,now):
    rows,status=stories(records,now)
    by_url={x["url"]:x for x in panel["items"]}
    for x in rows:
        if x["url"] not in by_url:by_url[x["url"]]=x
        else:by_url[x["url"]]=dict(by_url[x["url"]],symbols34=x["symbols34"])
    return dict(panel,items=sorted(by_url.values(),key=lambda x:x["published_at"],reverse=True),
                market_feeds=panel.get("market_feeds",[])+status)

def groups(rows,now):
    data={}
    for row in rows:
        event_name=row["economic_topics"][0]
        for symbol in row["symbols34"]:
            data.setdefault((symbol,event_name),[]).append(row)
    result=[]
    for (symbol,kind),items in data.items():
        seen=set()
        texts=[]
        linked=[]
        for x in sorted(items,key=lambda r:r["published_at"],reverse=True):
            title=set(re.findall(r"\w+",norm(x["title"])))
            if x["desk34"] in seen or any(len(t&title)/max(1,len(t|title))>=.8 for t in texts):continue
            seen.add(x["desk34"])
            texts.append(title)
            linked.append(x)
        first=linked[0]
        until=0
        # Only distinct recent desks naming a single issuer can change review order.
        current=[x for x in linked if len(x["symbols34"])==1 and 0<=now-time_of(x["published_at"])<86400]
        if len(current)>=2 and kind!="Actualidad de empresa":
            until=min(min(time_of(x["received_at"])+3600,time_of(x["published_at"])+86400) for x in current[:2])
        result.append(dict(symbol=symbol,event=kind,published_at=first["published_at"],sources=len(items),
            independent=len(linked),until=until,links=[dict(source=x["source"],url=x["url"]) for x in linked[:5]],
            evidence=[sha256((x["url"]+"\n"+x["published_at"]+"\n"+x["title"]).encode()).hexdigest() for x in linked]))
    return sorted(result,key=lambda g:(g["event"]==SUSPENDED,g["until"]>now,g["independent"],g["published_at"]),reverse=True)

def live(registry,now):
    panel=getattr(registry,"issuer34",None)
    if not isinstance(panel,dict) or panel.get("version")!=VERSION or not 0<=now-panel["checked"]<150:return {}
    return {x["symbol"]:x for x in reversed(panel["items"]) if now<x["until"]}

def prioritize(keys,registry,retries,evaluated,now):
    """Move at most one already eligible stock. No extra slots, no bypass of pending work."""
    active=live(registry,now)
    candidate=next((k for k in keys if k.startswith("alpaca_iex:") and k not in retries
                    and now-evaluated.get(k,0)>=1800 and k.split(":",1)[1] in active
                    and active[k.split(":",1)[1]]["event"]!=SUSPENDED),None)
    if candidate is None:return keys
    n=next(i for i,k in enumerate(keys) if k not in retries)
    return keys[:n]+[candidate]+[k for k in keys[n:] if k!=candidate]

def hold(registry,market,side,now):
    if side!="buy" or not market.startswith("alpaca_iex:"):return None
    x=live(registry,now).get(market.split(":",1)[1])
    if not x or x["event"]!=SUSPENDED:return None
    return dict(status="native_news_veto",reason="issuer_trading_suspension",
                issuer34=dict(version=VERSION,event=x["event"],until=x["until"],evidence=x["evidence"]))


def rotate(first,stocks,choices,registry,retries,evaluated,now,add):
    before=dict(first)
    add(before,stocks,choices,2)
    ranked=prioritize(choices,registry,retries,evaluated,now)
    add(first,stocks,ranked,2)
    original=[k for k in before if k in stocks]
    selected=[k for k in first if k in stocks]
    if original==selected:return
    for key in selected:
        if key in original and original.index(key)<=selected.index(key):continue
        source=live(registry,now).get(key.split(':',1)[1])
        if not source:continue
        proof=dict(version=VERSION,at=now,stage="equity_review",without=original,with_news=selected,
                   issuer_event=source["event"],evidence=source["evidence"],order_authority=False)
        first[key]=dict(first[key],issuer_review34=proof)
