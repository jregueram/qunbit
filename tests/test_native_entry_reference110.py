from decimal import Decimal as D

import pytest

from paper_trading.native_currency import NativeInputError
from paper_trading.native_signal_scan import remaining_entry_return
import test_native_signal_pipeline88 as pipeline


@pytest.mark.parametrize("close,mid,prediction,cost,clears", [
    ("0.001218", "0.001239", ".029687680414497254", ".019196679580643483", False),
    (".1899", ".18995", ".009606440993167402", ".005681979386460623", True),
])
def test_forecast_budget_at_the_observed_midpoint(close, mid, prediction, cost, clears):
    hurdle = D("1.25") * D(cost)
    assert D(prediction) > hurdle
    assert (remaining_entry_return(D(prediction), close, mid) > hurdle) == clears


def test_lower_midpoint_does_not_inflate_the_model_forecast():
    assert remaining_entry_return(D(".01"), 10, 9) == D(".01")


@pytest.fixture
def case():
    obj = pipeline.Pipeline()
    obj.setUp()
    try:
        yield obj
    finally:
        obj.doCleanups()


class TestEntryReference:
    @staticmethod
    def propose_at(case, mean):
        case.a.operational = True
        return case.run_pipeline(lambda **k: dict(target_fraction=.12, forecast_used=mean,
                                 method="ridge_pqfm_cpu", input_digest="d" * 64), execute=True)

    def test_move_already_spent_is_screened_before_ticket(self, case):
        outcome = self.propose_at(case, .029)
        assert outcome["reason"] == "entry_forecast_below_net_cost", outcome
        assert D(outcome["screen"]["entry_reference"]["remaining_return"]) < D(".01")
        assert case.e.verify()["fills"] == 0

    def test_viable_forecast_keeps_both_references_on_the_fill(self, case):
        outcome = self.propose_at(case, .15)
        assert outcome["status"] == "native_rehearsal_fill", outcome
        evidence = outcome["decision"]["evidence"]["native_forecast"]
        assert evidence["mean"] == "0.15"
        assert D(evidence["entry_reference"]["remaining_return"]) < D(evidence["mean"])

    def test_authority_rechecks_remaining_edge_against_ticket(self, case):
        case.a.operational = True
        ticket = case.quote()
        signal = case.mean_signal(ticket, ".10")
        forecast = signal["forecast"]
        forecast["model_method"] = "ridge_cpu"
        ref = dict(closed_at=case.now-5, known_at=case.now-1, close="4.58",
                   midpoint=str(case.q.book.mid), remaining_return=".10")
        forecast["entry_reference"] = ref
        with pytest.raises(NativeInputError, match="native_entry_price_reference"):
            case.a.authorize("check-basis", ticket["ticket_id"], signal)
        ref["remaining_return"] = str(remaining_entry_return(D(".10"), ref["close"], case.q.book.mid))
        decision = case.a.authorize("check-basis", ticket["ticket_id"], signal)
        assert decision["grant"] is None

    def test_partial_sale_records_confirmation_blocker(self, case, monkeypatch):
        assert self.propose_at(case, .15)["status"] == "native_rehearsal_fill"
        monkeypatch.setattr("paper_trading.native_signal_pipeline.scan", lambda *a, **k: dict(
            candidates=24, selected=None, rejected={"signal": 17, "signal_cost": 7}))
        result = case.run_pipeline(lambda **k: dict(target_fraction=.02, forecast_used=-.01,
                                   method="ridge_pqfm_cpu", input_digest="d" * 64))
        assert result["side"] == "sell"
        assert result["reason"] == "exit_momentum_below_cost_confirmation"
