import json
from decimal import Decimal
import pytest
from backend.community import Community
from backend.identity import Denied
from backend import native_member_runtime as native

def test_new_private_capital_is_really_usd_and_idempotent(tmp_path):
    c=Community(tmp_path/"community.sqlite3",tmp_path/"unused.sqlite3",clock=lambda:10000.)
    u=c.user(c.register("private@example.org",None,"long-secure-test-password-1",private=True))
    assert c.me(u)["capital_setup_required"]
    value=c.choose_capital(u,{"capital_usd_cents":12550})
    assert value["reference"]=="USD" and value["capital_setup_required"] is False
    assert Decimal(value["cash_usd"])==Decimal("125.50")
    assert "cash_chf" not in value and "capital_chf" not in value
    assert c.choose_capital(u,{"capital_usd_cents":12550})["cash_usd"]==value["cash_usd"]
    with pytest.raises(Denied):c.choose_capital(u,{"capital_usd_cents":12551})
    chart=c.paper_chart(u)
    assert chart["state"]["native_portfolio"]["reference"]=="USD"
    assert Decimal(chart["stats"]["equity"][0]["value_usd"])==Decimal("125.50")

def test_new_public_member_genesis_and_ranking(tmp_path):
    (tmp_path/"native-member-policy.json").write_text(json.dumps({"reference":"USD","crypto_reference":"USDT"}))
    c=Community(tmp_path/"community.sqlite3",tmp_path/"unused.sqlite3",clock=lambda:10000.)
    u=c.user(c.register("public@example.org","public_user","long-secure-test-password-2"))
    assert native.active(c,u) and Decimal(c.me(u)["cash_usd"])==100
    c.market=lambda:None
    row=c.ranking()["items"][0]
    assert row["reference"]=="USD" and row["equity_usd"]==100 and row["return_pct"]==0

def test_existing_legacy_capital_cannot_be_renamed_as_genesis(tmp_path):
    c=Community(tmp_path/"community.sqlite3",tmp_path/"unused.sqlite3",clock=lambda:10000.)
    u=c.user(c.register("legacy@example.org",None,"long-secure-test-password-3",private=True))
    c.choose_capital(u,{"capital_cents":10000})
    with pytest.raises(Denied):c.choose_capital(u,{"capital_usd_cents":10000})
    assert not native.active(c,u)
