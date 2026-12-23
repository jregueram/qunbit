"""Tests for Kraken public prints. All requests are simulated."""
import json
from unittest.mock import Mock, patch

import pytest

from learning import kraken_prints22 as k


PAIR = "XXBTZUSD"
NOW = 1797895000
START = NOW-100
END = START+30


def trade(t, i):
    return ["123.00000","1.00000000",t,"b","l","",i]


def page(*prints, symbol=PAIR,last=None):
    if last is None:
        last=str(k._nanos(prints[-1][2]))
    return dict(error=[], result={symbol:list(prints),"last":last})


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(k.time,"time",lambda:NOW)
    monkeypatch.setattr(k.time,"sleep",lambda _:None)
    monkeypatch.setattr(k.http.client,"HTTPSConnection",Mock(side_effect=AssertionError("unexpected HTTP")))


def run(*responses):
    with patch.object(k,"_get",side_effect=responses):
        return k.read(PAIR,START,END)


@pytest.mark.parametrize("symbol",sorted(k.SYMBOLS))
def test_wire_contract_and_interval(symbol,monkeypatch):
    connection = Mock()
    monkeypatch.setattr(k.http.client, "HTTPSConnection", connection)
    client = connection.return_value
    response = client.getresponse.return_value
    response.status = 200
    observed = trade(START+1,3)
    observed[3:5] = ["s","m"]
    data=page(trade(START,1),observed,trade(END,4),trade(END+1,5),symbol=symbol)
    response.read.return_value=json.dumps(data).encode()
    result=k.read(symbol,START,END)
    assert result==dict(ok=True,reason=None,pages=1,rows=[
        [float(START+1),"123.00000","1.00000000","s",3],
        [float(END),"123.00000","1.00000000","b",4]])
    assert type(result["rows"][0][0]) is float
    connection.assert_called_once_with("api.kraken.com",timeout=3)
    client.request.assert_called_once_with(
        "GET",f"/0/public/Trades?pair={symbol}&since={START}000000000&count=1000",
        headers={"Accept":"application/json"})
    client.close.assert_called_once()


def test_exact_inclusive_nanosecond_cursor_and_tied_times(monkeypatch):
    monkeypatch.setattr(k,"COUNT",3)
    bound=trade(END,5)
    cursor=f"{END}000000064"
    a=page(trade(START,1),trade(START+1,2),bound,last=cursor)
    b=page(bound,trade(END,6),trade(END+2,8))
    with patch.object(k,"_get",side_effect=[a,b]) as send:
        out=k.read(PAIR,START,END)
        assert out["ok"] and out["pages"]==2
        assert [row[-1] for row in out["rows"]]==[2,5,6]
        assert send.call_args.args==(PAIR,cursor)


def test_reject_gap_conflict_nonadvance_and_truncated_page(monkeypatch):
    monkeypatch.setattr(k,"COUNT",2)
    a=page(trade(START+1,1),trade(START+2,2))
    gap=page(trade(START+3,3),trade(END+1,4))
    assert run(a,gap)["reason"]=="page_gap"
    stall=page(trade(START+2,2),trade(START+2,3))
    assert run(a,stall)["reason"]=="cursor"
    assert run(page(trade(END,2)))["reason"]=="incomplete"
    monkeypatch.setattr(k,"MAX_PAGES",1)
    out=run(a)
    assert out==dict(ok=False,rows=[],reason="page_limit",pages=1)


@pytest.mark.parametrize("index,bad",[
    (0,"NaN"),(0,"0"),(0,".1"),(0,1),(1,"-1"),(1,"Infinity"),
    (2,True),(2,float("nan")),(2,NOW+20),(3,"x"),(4,"x"),(5,None),
    (6,True),(6,-1),(6,0),(6,1.5)])
def test_bad_print_fails_whole_interval(index,bad):
    row=trade(START+2,3)
    row[index]=bad
    out=run(page(trade(START+1,2),row,trade(END+1,4)))
    assert not out["ok"] and out["rows"]==[]


@pytest.mark.parametrize("symbol,a,b",[
    ("XBT/USD",START,END),("ETHUSDT",START,END),("XXBTZUSD&other",START,END),
    (PAIR,START,START),(PAIR,END,START),(PAIR,START-271,END),(PAIR,START,NOW+1),
    (PAIR,True,END),(PAIR,float("nan"),END)])
def test_no_network_for_invalid_request(symbol,a,b):
    assert not k.read(symbol,a,b)["ok"]


def test_duplicate_and_order_checks():
    trade1=trade(START+3,1)
    trade2=trade(END+1,3)
    assert len(run(page(trade1,trade1,trade2))["rows"])==1
    conflict=list(trade1)
    conflict[1]="5"
    assert run(page(trade1,conflict,trade2))["reason"]=="conflicting_id"
    assert run(page(trade1,trade(START+2,2),trade2))["reason"]=="order"
    assert run(page(trade1,trade(START+4,4),trade2))["reason"]=="order"
    assert run(page(trade(START-2,1),trade2))["reason"]=="since"


def test_failure_and_empty_coverage():
    later=trade(END+1,1)
    assert run(page(later))==dict(ok=True,rows=[],reason=None,pages=1)
    assert run(page(later,symbol="XETHZUSD"))["reason"]=="identity"
    assert run(page(later,last="9999999999999999999"))["reason"]=="cursor_time"
    assert run(dict(error=["rate limit"]))["reason"]=="provider"
    assert run(TimeoutError())["reason"]=="transport"
    assert run({"result":{PAIR:[],"last":"0"},"error":[]})["reason"]=="incomplete"


def test_bounded_http_and_duplicate_identity(monkeypatch):
    connection=Mock()
    monkeypatch.setattr(k.http.client,"HTTPSConnection",connection)
    response=connection.return_value.getresponse.return_value
    response.status=301
    assert k.read(PAIR,START,END)["reason"]=="http"
    response.status=200
    response.read.return_value=b"x"*(k.MAX_BYTES+1)
    assert k.read(PAIR,START,END)["reason"]=="oversize"
    response.read.return_value=b'{"error":[],"result":{},"result":{}}'
    assert k.read(PAIR,START,END)["reason"]=="duplicate_key"

