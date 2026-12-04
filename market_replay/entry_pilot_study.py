"""Observed-sample development contrast: isolate a 1% extended-entry pilot, without simulated graduation."""

from decimal import Decimal as D
import gzip
import hashlib
import json
from unittest.mock import patch

from market_replay import entry_fee_quarters as prior
from paper_trading.entry_calibration import PILOT_PCT
from paper_trading.v2_opportunities import scan

OUT = prior.src.ROOT/"docs/ENTRY_PILOT_DEVELOPMENT.json"


def pilot_scan(asset,history,book,**kwargs):
    if kwargs["signal"]=="buy":
        held=D(str(kwargs["held_units"]))*book.mid
        room=max(D(0),D(str(kwargs["equity_chf"]))*D(str(PILOT_PCT))/100-held)
        kwargs["cash_chf"]=min(D(str(kwargs["cash_chf"])),room)
        prior_cap=kwargs.get("max_buy_target_pct")
        kwargs["max_buy_target_pct"]=min(PILOT_PCT,prior_cap) if prior_cap is not None else PILOT_PCT
    return scan(asset,history,book,**kwargs)


def study():
    archived=json.loads(prior.REPORT.read_bytes())
    digest=hashlib.sha256(prior.src.ARCHIVE.read_bytes()).hexdigest()
    if archived["archive_sha256"]!=digest:
        raise ValueError("Four-week input mismatch")
    raw=json.loads(gzip.decompress(prior.src.ARCHIVE.read_bytes()))
    weeks={}
    for t in prior.src.STARTS:
        date=prior.stamp(t)
        times,rows,_=prior.align(raw["windows"][str(t)],t)
        outputs={}
        for scenario,original in archived["weeks"][date]["scenarios"].items():
            cost=prior.harness.SCENARIOS[scenario]
            with patch.object(prior.scanner,"scan",pilot_scan):
                result=prior.metrics(prior.run_rule(times,rows,True,cost))
            baseline=original["reserved"]
            outputs[scenario]=dict(original=baseline,pilot=result,
                                   difference_pl_usd=round(result["liquidation_net_pl_usd"]-baseline["liquidation_net_pl_usd"],2),
                                   difference_drawdown_pct=round(result["max_marked_drawdown_pct"]-baseline["max_marked_drawdown_pct"],5),
                                   cash_net_usd=0,passive_net_usd=original["passive"]["liquidation_net_pl_usd"])
        weeks[date]=outputs
    return dict(sample="development_after_four_week_results_were_observed",pilot_pct=PILOT_PCT,
                graduation="not_replayed_without_actual_paired_proposal_history",archive_sha256=digest,weeks=weeks)


if __name__=="__main__":
    result=study()
    OUT.write_text(json.dumps(result,indent=2,allow_nan=False)+"\n","utf-8")
    for date,week in result["weeks"].items():
        print(date,{k:(v["original"]["liquidation_net_pl_usd"],v["pilot"]["liquidation_net_pl_usd"]) for k,v in week.items()})
