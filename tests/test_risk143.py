from decimal import Decimal as D
from types import SimpleNamespace
from paper_trading import usd139
from paper_trading.native_position_protection import inside_loss_limit
from paper_trading.native_currency import NativeQuote
from paper_trading.v2_market import Book


def fx():
    book=Book(D(".99901"),D(".99902"),D(1000),D(1000),99,99,99)
    return NativeQuote("kraken","kraken:USDTZUSD","USDT","USD",book)


def test_shared_budget():
    assert usd139.headroom(D("98.33"),D(0))==D("24.58")
    assert usd139.headroom(D("98.33"),D("20"))==D("4.58")
    assert usd139.headroom(D("98.33"),D("30"))==0
    cash=usd139.entry_cash(D("98.33"),D(0),"USDT",fx(),100)
    assert -usd139.liquidation("USDT",-cash,fx(),100)<=D("24.58")
    assert not usd139.crypto_entry({"cash_mode":usd139.MODE},"alpaca_iex")
    assert not usd139.crypto_entry({},"gate")


def test_costs_include_both_conversions():
    buy=SimpleNamespace(currency="USDT",gross=D("24"),fee=D(".05"),cash_delta=D("-24.05"))
    sale=SimpleNamespace(currency="USDT",gross=D("23.50"),fee=D(".05"),cash_delta=D("23.45"))
    assert inside_loss_limit(buy,sale,fx(),100)
    assert not inside_loss_limit(buy,sale,fx(),100,on_demand=True)
    assert usd139.liquidation("USDT",D("24.1"),fx(),100)<D("24.1")
