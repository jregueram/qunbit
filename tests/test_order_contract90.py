from decimal import Decimal as D
from paper_trading.v2_market import Book
from paper_trading.order_contract import supported,commit_error,paper_route

def test_matrix_distinguishes_adapter_and_exchange():
    assert not supported("binance","spot","market","DAY",adapter="lean")
    assert not supported("bybit","future","limit","GTD",adapter="lean",now=1,expires_at=2)
    assert supported("bybit","future","limit","GTC",adapter="lean")
    assert supported("kraken","spot","limit","GTD",now=1,expires_at=2)
    assert not supported("kraken","spot","limit","FOK")
    assert supported("gate","spot","market","FOK")
    assert not supported("gate","spot","market","GTC")
    assert supported("mexc","spot","limit","IOC")
    assert not supported("unknown","spot","limit","GTC")
    assert not paper_route("kraken",mode="real")
    assert not paper_route("kraken",order_type="limit",tif="GTC")
    assert paper_route("kraken")

def test_commit_deadlines_and_clock_regressions():
    book=Book(D(10),D("10.1"),D(10),D(10),100,100,100)
    assert commit_error(book,101,quote_expires=120,signal_expires=121,grant_issued=100,grant_expires=119) is None
    assert commit_error(book,120,quote_expires=120)=="quote_expired"
    assert commit_error(book,120,signal_expires=120)=="signal_expired"
    assert commit_error(book,119,grant_expires=119)=="grant_expired"
    assert commit_error(book,101,grant_issued=102)=="grant_not_yet_valid"
    assert commit_error(book,161)=="stale_quote"
    assert commit_error(book,float("nan"))=="stale_quote"
