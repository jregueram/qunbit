from backend.currency_reference import display_reference,portfolio_reference
from test_currency_reference import Universe
from paper_trading.v2_market import stamp

def test_display_reference_has_only_usd_usdt_and_observed_conversion():
    now=200000
    source={"equity_chf":88,"capital_chf":100,"cash_chf":38,"pnl_chf":-12,"fees_chf":2.5,"asof":stamp(now)}
    view=display_reference(portfolio_reference(source,Universe(now),now))
    assert set(view["values"])=={"USD","USDT"}
    assert view["primary"]=="USD" and view["secondary"]=="USDT"
    assert view["values"]["USD"]["equity"]==110
    assert view["values"]["USD"]["cash"]==47.5
    assert view["values"]["USD"]["pnl"]==-15
    assert view["legacy_unit_to_usd"]==1.25
    assert view["native_settlement"] is False
    assert view["history_kind"]=="current_fx_equivalent_not_historical_usd_return"
    assert abs(view["usdt_usd"]["usd_per_usdt"]-.98)<1e-10
    assert source["cash_chf"]==38

def test_no_rate_means_no_usd_balance_not_a_legacy_fallback():
    now=200000
    source={"equity_chf":88,"cash_chf":38,"asof":stamp(now)}
    view=display_reference(portfolio_reference(source,None,now,core={}))
    assert view["legacy_unit_to_usd"] is None
    assert view["values"]["USD"]["equity"] is None
    assert view["values"]["USD"]["cash"] is None
    assert not view["values"]["USD"]["available"]
    assert view["usdt_usd"] is None
