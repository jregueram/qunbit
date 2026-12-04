"""Frozen historical walk-forward for Qunbit's single-market allocator (USD)."""
from dataclasses import dataclass, field
import gzip
import hashlib
import json
from pathlib import Path
from statistics import median
import sys
import time

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "extensions/hybrid"))
from qunbit_extension.hybrid import HybridConfig, HybridInvestmentAlgorithm
from paper_trading.hybrid_allocation import _live_weight

INPUT = ROOT / "docs/integracion/validacion-coinbase-btcusd.json.gz"
EXPECTED = "0b1cef1fa20e0a790660f395fb73f4b209f433bdd1940d01c3e9b44a5685ad7a"
OUTPUT = ROOT / "docs/integracion/validacion-resultados.json"
SYMBOL = "BTC-USD"
MODES = ("hybrid", "ridge", "hold", "cash")


@dataclass
class Wallet:
    cash: float = 10000.
    units: float = 0.
    trades: int = 0
    notional: float = 0.
    costs: float = 0.
    path: list = field(default_factory=lambda: [10000.])

    def equity(self, mark):
        return self.cash + self.units * mark

    def fill(self, desired_units, price, capacity, multiplier):
        # The target quantity was fixed at decision time. Account/venue can fill less.
        difference = desired_units - self.units
        direction = 1 if difference >= 0 else -1
        execution = price * (1 + direction * .001 * multiplier)
        fee_rate = .001 * multiplier
        available = self.cash / (execution * (1 + fee_rate)) if direction == 1 else self.units
        amount = min(abs(difference), capacity, available)
        if amount * price < .01:
            return
        gross = amount * execution
        self.cash -= direction * gross + gross * fee_rate
        self.units += direction * amount
        self.costs += amount * abs(price - execution) + gross * fee_rate
        self.trades += 1
        self.notional += amount * price
        if self.cash < -1e-8 or self.units < -1e-8:
            raise ValueError("Invalid settlement")

    def metrics(self):
        values = np.asarray(self.path)
        moves = np.diff(values) / values[:-1]
        drawdown = values / np.maximum.accumulate(values) - 1
        wins, losses = moves[moves > 0].sum(), -moves[moves < 0].sum()
        downside = np.sqrt(np.mean(np.minimum(0., moves)**2))
        return dict(net_pct=100*(values[-1]/values[0]-1), costs_usd=self.costs,
                    gross_pnl_usd=values[-1]-values[0]+self.costs, executions=self.trades,
                    turnover=self.notional/values[0], drawdown_pct=100*drawdown.min(),
                    sharpe_per_bar=float(moves.mean()/moves.std(ddof=1)) if moves.std(ddof=1)>0 else None,
                    sortino_per_bar=float(moves.mean()/downside) if downside>0 else None,
                    bar_profit_factor=float(wins/losses) if losses>0 else None)


def evaluate(rows):
    if any(b[0]-a[0]!=300 for a,b in zip(rows,rows[1:])) or len(rows)!=288:
        raise ValueError("Invalid timestamps")
    if any(not (0 < low <= min(op,cl) <= max(op,cl) <= high and vol>0)
           for _, low, high, op, cl, vol in rows):
        raise ValueError("Invalid market observation")
    closes = pd.DataFrame({SYMBOL:[r[4] for r in rows]},
                          index=pd.to_datetime([r[0]+300 for r in rows],unit="s",utc=True))
    wallets = {stress:{k:Wallet() for k in MODES} for stress in (1,2)}
    models = {k:HybridInvestmentAlgorithm(HybridConfig(quantum_enabled=(k=="hybrid"),
        original_features_enabled=False, transaction_cost_bps=15)) for k in ("hybrid","ridge")}
    correct = {k:0 for k in models}
    timed = {k:[] for k in models}
    for i in range(142,len(rows)):
        frame = closes.iloc[i-142:i]
        mark = rows[i-1][4]
        weights = {"hold":1., "cash":0.}
        # Stress replays the baseline weight instructions with doubled fill friction.
        for k, model in models.items():
            w = wallets[1][k]
            start = time.perf_counter()
            out = model.propose(frame, equity=1., peak_equity=1., day_start_equity=1.,
                                previous_weights=[min(1.,max(0.,w.units*mark/w.equity(mark)))])
            timed[k].append(time.perf_counter()-start)
            if not out["risk_decision"]["allowed"] or out["physical_qpu"]:
                raise ValueError("Unexpected model route")
            forecast = out["forecasts"][SYMBOL]
            assert pd.Timestamp(forecast["last_training_label_at"]) <= frame.index[-1]
            correct[k] += int(np.sign(forecast["combined_return_prediction"])==np.sign(rows[i][4]-mark))
            previous = min(1., max(0., w.units*mark/w.equity(mark)))
            variance = frame[SYMBOL].pct_change().dropna().tail(120).var()
            weights[k] = _live_weight(forecast["combined_return_prediction"], variance,
                                      model.config.risk_aversion, previous, .0015)
        for stress, accounts in wallets.items():
            for k, w in accounts.items():
                target = weights[k] * w.equity(mark) / mark
                if k!="hold" or i==142:
                    w.fill(target,rows[i][3],min(rows[i-1][5],rows[i][5]),stress)
                if i==len(rows)-1:
                    if w.units > rows[i][5]:
                        raise ValueError("Cannot liquidate against observed volume")
                    w.fill(0.,rows[i][4],rows[i][5],stress)
                w.path.append(w.equity(rows[i][4]))
    return dict(models={k:dict(correct=correct[k], observations=len(timed[k]),
                                mean_seconds=float(np.mean(timed[k])), p95_seconds=float(np.quantile(timed[k],.95)))
                        for k in models},
                scenarios={str(s):{k:w.metrics() for k,w in group.items()} for s,group in wallets.items()})


def main():
    raw=INPUT.read_bytes()
    if hashlib.sha256(raw).hexdigest()!=EXPECTED:
        raise ValueError("Input changed")
    samples=json.loads(gzip.decompress(raw))
    result={}
    for day, sample in sorted(samples.items()):
        result[day]=evaluate(sample["bars"])
        print(day, flush=True)
    rng=np.random.default_rng(20261204)
    deltas=[v["scenarios"]["1"]["hybrid"]["net_pct"]-v["scenarios"]["1"]["ridge"]["net_pct"] for v in result.values()]
    mc=rng.choice(deltas,(10000,len(deltas)),replace=True).mean(axis=1)
    report=dict(data_sha256=EXPECTED, physical_qpu=False, windows=result, delta_pct_points=deltas,
                median_delta=median(deltas), bootstrap_mean_difference_p025_p975=np.quantile(mc,[.025,.975]).tolist())
    OUTPUT.write_text(json.dumps(report,indent=2,allow_nan=False)+"\n",encoding="utf-8")


if __name__=="__main__":
    main()
