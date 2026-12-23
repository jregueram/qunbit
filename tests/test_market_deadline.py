import threading
from concurrent.futures import ThreadPoolExecutor
from backend import markets
from test_market_universe import PublicBatchFixture


def test_slow_cross_never_blocks_two_fresh_spot_batches(tmp_path,monkeypatch):
    feed=PublicBatchFixture()
    monkeypatch.setattr(markets,"PUBLISH_BUDGET",.18)
    entered,release=threading.Event(),threading.Event()
    calls=[]
    def cross(now):
        calls.append(now)
        entered.set()
        release.wait(5)
        return []
    u=markets.MarketUniverse(tmp_path,clock=lambda:feed.t,transport=feed,cross=cross)
    try:
        with ThreadPoolExecutor(1) as executor:
            first=executor.submit(u.refresh)
            assert entered.wait(1)
            first.result(timeout=1.5)
            assert u.rate["deferred_sources"]==["cross"]
            assert u.rate["observed_products"]>0
            feed.t+=30
            feed.price+=1
            executor.submit(u.refresh).result(timeout=1.5)
            assert u.rate["compared_products"]>0
            assert len(calls)==1 and list(u._inflight)==["cross"]
            release.set()
            u._inflight["cross"].result(timeout=1)
            feed.t+=30
            u.refresh()
            assert u.rate["deferred_sources"]==[]
            assert u.meta["cross"]["error"] is None
    finally:
        release.set()
        u.close()


def test_expired_late_spot_never_replaces_a_book(tmp_path,monkeypatch):
    feed=PublicBatchFixture()
    monkeypatch.setattr(markets,"PUBLISH_BUDGET",.18)
    u=markets.MarketUniverse(tmp_path,transport=feed,clock=lambda:feed.t)
    release=threading.Event()
    try:
        u.refresh()
        previous=u.venues["kraken"]
        ref=u._venue
        def slow(v,now):
            result=ref(v,now)
            if v=="kraken":
                release.wait(3)
            return result
        monkeypatch.setattr(u,"_venue",slow)
        feed.t+=30
        u.refresh()
        assert u.rate["deferred_sources"]==["kraken"]
        release.set()
        f=u._inflight["kraken"]
        f.result(timeout=1)
        feed.t+=100
        u.refresh()
        assert u.meta["kraken"]["error"]=="expired_response"
        assert u.venues["kraken"] is previous
        assert not u.lookup(next(iter(previous)),feed.t)["manual_available"]
        feed.t+=30
        u.refresh()
        assert u.meta["kraken"]["error"] is None
        assert u.venues["kraken"] is not previous
    finally:
        release.set()
        u.close()
