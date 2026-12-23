from threading import RLock
from paper_trading.universe_strategy import owner_rotation


def test_owner_breadth():
    class Catalog:
        lock=RLock()
        by_key={}
        def lookup(self,k,t):
            return self.by_key.get(k)
    cat=Catalog()
    now=1800000000
    def add(k,kind,venue="kraken",currency="USD",**extra):
        cat.by_key[k]=dict(dict(market_key=k,venue=venue,quote=currency,asset_class=kind,
            manual_available=True,received_at=now-2,expires_at=now+5,status="below_cost",comparison_s=10),**extra)
    add("eur","fiat")
    add("silver","crypto",base="SLVON")
    add("stock","tokenized_equity")
    add("stale","fiat",expires_at=now,quote_volume_24h=900)
    add("cash","fiat",quote_volume_24h=500)
    add("blocked","fiat",manual_available=False)
    add("unfunded","fiat","gate","USDT")
    add("cross","fiat","alpaca_iex")
    def select(skip=(),last=None,cool=None,limit=2):
        return [r["market_key"] for r in owner_rotation(cat,now,{("kraken","USD"),("alpaca_iex","USD")},
            skip,last or {},cool or {},lambda r:r["market_key"]=="cash",limit)]
    assert select()==["eur","silver"]
    assert select(last={"eur":now-280})==["silver","stock"]
    assert select(["stock"],cool={"silver":now+1})==["eur"]
    assert select(limit=0)==[]
    assert select(["eur","stock","silver"])==[]
