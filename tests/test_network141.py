from unittest.mock import patch, MagicMock
from types import SimpleNamespace as NS
from paper_trading import network141 as net


def test_age_and_pins():
    with patch.object(net, "_samples", {}):
        for i in range(4):
            net.record("gate", .4, i != 1)
        assert net.entry_budget("gate") == 59.35
        assert net.entry_budget("mexc") == 60
        rows={k:dict(venue=k,base="BTC",quote="USDT",manual_available=True,catalog_fee_bps=20) for k in ("gate","mexc")}
        assert list(net.prioritize(rows, set(), {}, 10))==["mexc","gate"]
        assert list(net.prioritize(rows, {"gate"}, {}, 10))==list(rows)
        def book(price):
            return NS(received=10,asks=[NS(price=100,quantity=2)],bids=[NS(price=price,quantity=1)])
        assert list(net.prioritize(rows,set(),dict(gate=book(99),mexc=book(98)),11))==list(rows)
        with patch.object(net,"monotonic",return_value=10**12):
            assert net.entry_budget("gate")==60


def test_connection_reuse():
    with patch.object(net,"_pool",net.LifoQueue(4)), patch.object(net,"getproxies",return_value={}), patch.object(net,"HTTPSConnection") as ctor:
        response=ctor.return_value.getresponse.return_value.__enter__.return_value
        response.status=200
        response.read.side_effect=[b"{}",b"[1]"]
        assert net.gate_book("BTC_USDT",None)=={}
        assert net.gate_book("ETH_USDT",None)==[1]
        assert ctor.call_count==1
        response.status=302
        try: net.gate_book("ETH_USDT",None)
        except OSError: pass
        else: raise AssertionError()
        assert net._pool.empty()


def test_server_matches_release():
    from pathlib import Path
    import xml.etree.ElementTree as ET
    root=Path(__file__).resolve().parents[1]
    version=ET.parse(root/"android/AndroidManifest.xml").getroot().attrib["{http://schemas.android.com/apk/res/android}versionName"]
    assert f'"release_version": "{version}"' in (root/"backend/server.py").read_text("utf8")
