"""Single analytical request on stdin; no wallet, broker or order interfaces."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pandas as pd
from qunbit_extension.hybrid import HybridConfig, HybridInvestmentAlgorithm

def forecast(request):
    times, values = zip(*request["points"])
    symbol = request["symbol"]
    frame = pd.DataFrame({symbol: values}, index=pd.to_datetime(times, unit="s", utc=True))
    config = HybridConfig(training_window=min(120, len(frame)-22),
                          original_features_enabled=False)
    model = HybridInvestmentAlgorithm(config)
    proposal = model.propose(frame, equity=1., peak_equity=1., day_start_equity=1.,
                             previous_weights=[0.])
    if not proposal["risk_decision"]["allowed"]:
        raise ValueError("Invalid allocation")
    return {"variance": float(frame[symbol].pct_change().dropna().tail(config.training_window).var()),
                      "risk_aversion": config.risk_aversion,
                      "forecast": proposal["forecasts"][symbol]}

if __name__ == "__main__":
    if "--stream" in sys.argv:
        for line in sys.stdin:
            try:
                response = forecast(json.loads(line))
            except (ValueError, KeyError, TypeError, ArithmeticError, RuntimeError) as exc:
                response = {"error": type(exc).__name__}
            print(json.dumps(response, allow_nan=False), flush=True)
    else:
        print(json.dumps(forecast(json.load(sys.stdin)), allow_nan=False))
