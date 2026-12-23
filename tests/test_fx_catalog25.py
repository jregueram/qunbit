import pytest
from backend.markets import MarketUniverse
from backend.market_sources import catalogue
from paper_trading.native_currency import NativeInputError
from paper_trading.native_l2_depth88 import fetch_l2

KEY="kraken:USDTZUSD"
AT=100000
def universe(tmp_path,status="online"):
    u=MarketUniverse(tmp_path)
    m=catalogue("kraken",dict(error=[],result={
        "USDTZUSD":dict(wsname="USDT/USD",altname="USDTUSD",status=status,lot_decimals=8,ordermin="5",costmin="0.5"),
        "OTHER":dict(wsname="TEST/USD",status="online",lot_decimals=8,ordermin="5",costmin="0.5")}))
    for item in m.values():item["catalog_observed_at"]=AT
    u.catalogs["kraken"]=(AT,m)
    return u

@pytest.mark.parametrize("invalid",[True,False])
def test_metadata_never_substitutes_for_prices(tmp_path,invalid):
    u=universe(tmp_path)
    if invalid:
        u.by_key[KEY]=dict(u.catalogs["kraken"][1]["USDTZUSD"],status="invalid_book",manual_available=False,bid=2,ask=1)
    row=u.native_reference(KEY,AT+10)
    assert row and row["status"]=="settlement_metadata_only" and row["manual_available"]
    assert not any(k in row for k in ("bid","ask","last","received_at","spread_bps","source_at"))
    assert not (u.lookup(KEY,AT+10) or {}).get("manual_available")
    assert not u.shortlist(AT+10)
    assert u.native_reference("kraken:OTHER",AT+10) is None
    def fetch(t):
        return lambda *a:dict(error=[],result=dict(USDTZUSD=dict(asks=[["1","100",t]],bids=[["0.999","100",t]])))
    with pytest.raises(NativeInputError,match="stale"):
        fetch_l2(row,fetch=fetch(AT-100),clock=lambda:AT+10)
    book=fetch_l2(row,fetch=fetch(AT+9),clock=lambda:AT+10)
    assert book.market==KEY and book.received==AT+10
    row["base"]="BAD"
    assert u.native_reference(KEY,AT+20)["base"]=="USDT"

@pytest.mark.parametrize("key,bad",[("venue","mexc"),("base","USD"),("quote","EUR"),("asset_class","crypto"),
      ("market_id","USDCUSD"),("altname","USDTZUSD"),("wsname","USDT/EUR"),("quantity_step","0"),
      ("min_quantity",None),("min_quote","NaN"),("catalog_observed_at",AT-2)])
def test_bad_catalog_fails_closed(tmp_path,key,bad):
    u=universe(tmp_path)
    u.catalogs["kraken"][1]["USDTZUSD"][key]=bad
    assert u.native_reference(KEY,AT+10) is None

def test_no_override_closed_clock_or_inconsistent(tmp_path):
    u=universe(tmp_path)
    assert not u.native_reference(KEY,AT-1) and not u.native_reference(KEY,AT+21600)
    for status in ("closed","clock_skew","reference","invalid_book"):
        u.by_key[KEY]=dict(u.catalogs["kraken"][1]["USDTZUSD"],status=status,manual_available=False,min_quote="1.5")
        assert u.native_reference(KEY,AT+10) is None
    assert universe(tmp_path,"offline").native_reference(KEY,AT+10) is None
