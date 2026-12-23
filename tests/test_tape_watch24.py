from contextlib import closing
import sqlite3
import pytest
from learning import tape_watch24 as w

M=36000


def trades(m=M):
    return dict(ok=True,rows=[[m-45,"100","1","b",m],[m-16,"101","2","s",m+1]])


def item(at,bid="100",depth="1"):
    b=dict(bid=bid,ask=str(float(bid)+.01),bid_at=at-.5,ask_at=at-.5,received=at,
           step="0.00001",minimum="0.0001",min_quote="1",bid_size=depth,ask_size="1")
    return dict(at=at,book=b,digest="hash")


@pytest.fixture
def journal(tmp_path):
    with closing(sqlite3.connect(tmp_path/w.FILE)) as d:
        w.setup(d)
        w.forecast(d,M,trades(),M+1)
        yield d


@pytest.mark.parametrize("price,wins",[("99",0),("103",1)])
def test_finalization_once(tmp_path,journal,price,wins):
    d=journal
    with pytest.raises(sqlite3.IntegrityError):w.forecast(d,M,trades(),M+3)
    books=[item(M+20),item(M+323,price)]
    w.mature(d,books,M+320)
    assert w.state(d)["n"]==0
    w.mature(d,books,M+326)
    w.setup(d)
    w.mature(d,books,M+328)
    s=w.panel(tmp_path)
    assert (s["n"],s["positives"],s["brier"],s["baseline_brier"])==(1,wins,.25,.25)
    assert not s["execution_authority"]
    row=d.execute("select digest,label,receipt from forecasts").fetchone()
    assert w.pair.unpack(*row[1:])["parent"]==row[0]


@pytest.mark.parametrize("books",[[],[item(M+15)],[item(M+1),item(M+320)],
                                    [item(M+3,depth=".001"),item(M+310)],
                                    [item(M+5),item(M+306,depth=".00001")]])
def test_missing_never_updates(tmp_path,journal,books):
    w.mature(journal,books,M+570)
    s=w.panel(tmp_path)
    assert s["n"]==0 and s["counts"]["missing"]==1 and s["brier"] is None


def test_corrupt_forecast_not_used(journal):
    with journal:journal.execute("update forecasts set digest='changed'")
    with pytest.raises(ValueError):w.mature(journal,[item(M+5),item(M+325)],M+380)
    assert w.state(journal)["n"]==0


def test_overlapping_and_incomplete(tmp_path,journal):
    w.forecast(journal,M+60,trades(M+60),M+61)
    w.forecast(journal,M+120,dict(ok=False,rows=[]),M+121)
    w.mature(journal,[item(M+5),item(M+75),item(M+312),item(M+381,"104")],M+382)
    s=w.panel(tmp_path)
    assert s["counts"]=={"trained":2,"unavailable":1}
    assert s["brier"]==.25 and s["baseline_brier"]==.25
