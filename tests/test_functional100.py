from unittest.mock import patch
from decimal import Decimal as D
import math
import pytest
from paper_trading.native_signal_pipeline import target_side
from learning import ai_cooperative_learning as ai
from engines.inference.resource_manager import ComputeBusy
from engines.inference import ai_team
from scripts import configure_alpaca_paper as enrollment

def test_unchanged_target_does_not_create_floating_point_trade():
    w=0.052239268081879266
    assert target_side(math.nextafter(w,1),w)=="hold"
    assert target_side(math.nextafter(w,0),w)=="hold"
    assert target_side(w-.000001,w)=="sell"
    assert target_side(w+.000001,w)=="buy"
    assert target_side(0,w)=="sell"

def test_study_timeout_falls_back_to_actual_installed_role():
    with patch.object(ai,"ask",side_effect=[RuntimeError("Local AI team unavailable: qwen3.5:4b: TimeoutError"),
                {"model":"fixture","text":"observed"}]) as ask:
        assert ai.native_study([])["text"]=="observed"
        assert [x.kwargs["task"] for x in ask.call_args_list]==["general","automation"]
        assert all(x.kwargs["max_tokens"]==192 and not x.kwargs["allow_fallback"] for x in ask.call_args_list)

def test_no_fallback_on_busy():
    with patch.object(ai,"ask",side_effect=ComputeBusy("Local AI compute busy")) as ask:
        with pytest.raises(ComputeBusy):ai.native_study([])
        assert ask.call_count==1

def test_output_budget_reaches_model():
    with patch.object(ai_team,"chat",return_value={"model":"fixture","text":"observed"}) as chat:
        ai_team.ask([],task="general",max_tokens=192)
        assert chat.call_args.kwargs["max_tokens"]==192

def test_enrollment_rejects_bad_credentials_and_existing_vault(tmp_path):
    def no_network(*args):raise AssertionError("unexpected network")
    with pytest.raises(ValueError):enrollment.configure(tmp_path,"wrong","wrong",read=no_network)
    (tmp_path/"alpaca-paper.vault").write_bytes(b"fixture")
    with pytest.raises(FileExistsError):enrollment.configure(tmp_path,"fixture-key-000","fixture-secret-00000",read=no_network)
    assert (tmp_path/"alpaca-paper.vault").read_bytes()==b"fixture"

def test_enrollment_never_saves_restricted_account(tmp_path):
    calls=[]
    def read(url,h):
        calls.append(url)
        return {"status":"ACTIVE","currency":"USD","account_blocked":True,"trading_blocked":False},1
    with pytest.raises(ValueError):enrollment.configure(tmp_path,"fixture-key-000","fixture-secret-00000",read=read)
    assert calls==["https://paper-api.alpaca.markets/v2/account"]
    assert not list(tmp_path.iterdir())

def test_enrollment_cleans_pending_file_after_disk_failure(tmp_path):
    def read(url, headers):
        return {"status": "ACTIVE", "currency": "USD", "account_blocked": False,
                "trading_blocked": False, "quotes": {}}, 1
    with patch("backend.personal_finance.seal", return_value=b"fixture"), patch(
        "backend.personal_finance.unseal",
        return_value={"kind": "alpaca-paper-v1", "key": "fixture-key-000",
                      "secret": "fixture-secret-00000"}
    ), patch.object(enrollment.os, "fsync", side_effect=OSError("disk")):
        with pytest.raises(OSError, match="disk"):
            enrollment.configure(tmp_path, "fixture-key-000", "fixture-secret-00000", read=read)
    assert not list(tmp_path.iterdir())
