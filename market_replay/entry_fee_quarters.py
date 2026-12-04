"""Independent chronological weekly replications of the frozen entry-fee screen in USD."""

import gzip
import hashlib
import json
from contextlib import ExitStack
from decimal import Decimal as D
from statistics import median
from unittest.mock import patch

from market_replay import cost_guard_study as harness
from market_replay import entry_fee_study as original
from market_replay import kraken_quarter_inputs as src
from paper_trading import v2_opportunities as scanner
from paper_trading import v2_sizing
from paper_trading.entry_fees import entry_reserve
from paper_trading.v2_market import SCALE, stamp

REPORT=src.ROOT/"docs/ENTRY_FEE_QUARTERS_STUDY.json"
PROTOCOL=src.ROOT/"docs/ENTRY_FEE_QUARTERS_PROTOCOL.md"


def prior_match():
    frozen=json.loads(harness.REPORT.read_bytes())["public_inputs"]
    expected=json.loads((src.ROOT/"docs/ENTRY_FEE_STUDY.json").read_bytes())
    if original.study(frozen)!=expected:
        raise ValueError("The archived 40-hour reference can no longer be reproduced exactly")
    return expected["public_input_sha256"]


def align(window,t):
    times=list(range(t-src.WARM*300,t+src.WEEK,300))
    data={}
    coverage={}
    for asset in harness.PRODUCTS:
        item=window[asset]
        last_at,last=item["previous"]
        if last_at>=times[0]:
            raise ValueError("Future anchor")
        real={r[0]:r for r in item["traded"]}
        if len(real)!=len(item["traded"]) or any(w not in range(times[0],t+src.WEEK,300) for w in real):
            raise ValueError("Duplicate or off-grid input")
        rows=[]
        for w in times:
            if w in real:
                ts,o,h,l,c,v,n=real[w]
                last=c
                rows.append([ts,o,h,l,c,None,v,n])
            else:
                rows.append([w,last,last,last,last,None,"0",0])
        data[asset]=rows
        covered=sum(r[7]>0 for r in rows[src.WARM:])
        coverage[asset]={"traded":covered,"untraded":len(times)-src.WARM-covered}
    return times,data,coverage


def run_rule(times,rows,enabled,cost,*,return_tape=False,fill_participation=None,previous_closes=31,
             participation_volume=None):
    # Same prior-close slice, technical intention and reserve as entry_fee_study.screen.
    # On a single path only the chosen screen is needed; the old/new paired counter is diagnostic.
    def screen(asset,history,book,**kwargs):
        override={}
        if enabled and kwargs["signal"]=="buy":
            override["cost_reserve"]=entry_reserve({"venue":"kraken","base":asset,"quote":"USD"},settlement="USD")
        return scanner.scan(asset,history,book,**kwargs,confirm_signal_cost=True,**override)
    with patch.object(harness,"scan",screen):
        result,tape=harness.simulate(times,rows,src.WARM,len(times),"guard",cost,
                                     fill_participation=fill_participation,previous_closes=previous_closes,
                                     participation_volume=participation_volume)
    return (result,tape) if return_tape else result


def buy_and_hold(times,rows,cost,*,fill_participation=None,return_tape=False,participation_volume=None):
    if participation_volume is not None and fill_participation is None:
        raise ValueError("A volume source requires a participation limit")
    if fill_participation is not None and not 0 < fill_participation <= 1:
        raise ValueError("Participation must be positive and at most one")
    first=src.WARM
    w=harness.Wallet()
    with ExitStack() as context:
        context.enter_context(patch.object(v2_sizing,"FEE",D(cost["fee_bp"])/10000))
        context.enter_context(patch.object(v2_sizing,"SLIPPAGE",D(cost["slippage_bp"])/10000))
        for j in range(first,len(times)):
            when=times[j]
            opens={a:D(rs[j][1]) for a,rs in rows.items()}
            w.mark(opens,when)
            if j==first:
                for a,rs in rows.items():
                    if not rs[j][7]:
                        continue
                    depth=D(".005")*median(D(r[6]) for r in rs[j-12:j])
                    book=harness.make_book(opens[a],depth,when,cost["full_spread_bp"])
                    limit=D(harness.INITIAL)/10/100
                    sizing_book=book
                    if fill_participation is not None:
                        sizing_book=harness.make_book(D(rs[j-1][4]),depth,when,cost["full_spread_bp"])
                    qty=int(SCALE*min(depth,limit/(sizing_book.ask*(1+v2_sizing.SLIPPAGE)*(1+v2_sizing.FEE))))
                    if fill_participation is not None:
                        affordable=int(SCALE*limit/(book.ask*(1+v2_sizing.SLIPPAGE)*(1+v2_sizing.FEE)))
                        qty=min(qty,affordable)
                        volume=participation_volume(a,rs[j]) if participation_volume else D(rs[j][6])
                        qty=min(qty,int(volume*fill_participation*SCALE))
                    if qty<=0:
                        continue
                    price,gross,fee=v2_sizing.amount(book,"buy",qty)
                    if gross+fee>int(limit*100):
                        # Round the maximum fill down far enough for integer cent fees and consideration.
                        qty=max(0,qty-int(D(".02")*SCALE/price)-1)
                        _,gross,fee=v2_sizing.amount(book,"buy",qty)
                    if not qty or gross<100:
                        continue
                    if gross+fee>int(limit*100):
                        raise ValueError("Passive sleeve over budget")
                    w.units[a]=qty
                    w.cash-=gross+fee
                    w.flow[a]-=gross+fee
                    w.fees[a]+=fee
                    w.drag[a]+=gross-v2_sizing.value(qty,book.mid)
                    w.gross+=gross
                    fill_at=when if fill_participation is None else when+src.INTERVAL
                    w.fills.append([fill_at,a,"buy",qty,gross,fee,when])
            marks={a:D(rs[j][4]) for a,rs in rows.items()}
            w.mark(marks,when+src.INTERVAL if fill_participation is not None else when+src.INTERVAL-.001)
        depth={a:D(".005")*median(D(r[6]) for r in rs[-12:]) for a,rs in rows.items()}
        result=w.summary(marks,depth,times[-1]+300,cost)
        result["initial_fill_count"]=len(w.fills)
        return (result,{"fills":w.fills}) if return_tape else result


def metrics(r):
    return {k:r[k] for k in ("liquidation_net_pl_usd","ending_marked_pl_usd","estimated_final_exit_cost_usd",
            "inventory_multiple_of_final_modeled_depth","max_marked_drawdown_pct","turnover_usd","fees_paid_usd",
            "buys","sells","net_pl_by_market_usd","fill_trace_sha256")}


def study(raw, reference):
    years={}
    for t in src.STARTS:
        times,rows,cov=align(raw["windows"][str(t)],t)
        result={}
        for scenario in ("paper_10bp","sensitivity_80bp"):
            cost=harness.SCENARIOS[scenario]
            protocols={"previous":metrics(run_rule(times,rows,False,cost)),
                       "reserved":metrics(run_rule(times,rows,True,cost)),
                       "passive":metrics(buy_and_hold(times,rows,cost)),
                       "cash":{"liquidation_net_pl_usd":0,"max_marked_drawdown_pct":0,"buys":0,"sells":0}}
            passive=protocols["passive"]["liquidation_net_pl_usd"]
            previous=protocols["previous"]["liquidation_net_pl_usd"]
            for value in protocols.values():
                pnl=value["liquidation_net_pl_usd"]
                value["net_return_pct"]=round(100*pnl/(harness.INITIAL/100),5)
                value["excess_cash_usd"]=pnl
                value["excess_passive_usd"]=round(pnl-passive,2)
                value["difference_from_previous_usd"]=round(pnl-previous,2)
            result[scenario]=protocols
        years[stamp(t)]={"end_exclusive":stamp(t+src.WEEK),"coverage":cov,"scenarios":result}
    return {"protocol_sha256":hashlib.sha256(PROTOCOL.read_bytes()).hexdigest(),
            "archive_sha256":hashlib.sha256(src.ARCHIVE.read_bytes()).hexdigest(),
            "verified_original_reference_sha256":reference,"currency":"USD","starting_cash":10000,
            "source":src.SUPPORT,"weeks":years}


if __name__=="__main__":
    reference=prior_match()
    result=study(json.loads(gzip.decompress(src.ARCHIVE.read_bytes())),reference)
    REPORT.write_text(json.dumps(result,indent=2,allow_nan=False)+"\n","utf-8")
    for period,week in result["weeks"].items():
        for scenario,r in week["scenarios"].items():
            print(period,scenario,{k:v["liquidation_net_pl_usd"] for k,v in r.items()})
