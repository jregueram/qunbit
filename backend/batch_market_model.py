"""Causal screening of venue snapshots. It only prioritises further research."""
import math
from statistics import median


def observe(previous, bid, ask, elapsed, buy_cost, sell_cost):
    if not previous or not elapsed or buy_cost is None or sell_cost is None:
        return None
    prior_mid = (previous["ask"] + previous["bid"]) / 2
    mid = (bid + ask) / 2
    if not 0 < prior_mid or not 0 < mid or not ask >= bid > 0:
        return None
    # Keep one unit of time across snapshots. Unix timestamps are validated upstream.
    change = math.log(mid / prior_mid) * 10000 / elapsed
    history = ((previous.get("batch_model") or {}).get("changes", []) + [change])[-24:]
    result = dict(changes=history, samples=len(history), method="ridge_snapshot_cpu", unit="bps_per_second")
    if len(history) < 6:
        return result

    # Compare one-step predictions with zero return; each target becomes available
    # only at the subsequent observation. Standardise with the training data.
    def forecast(series):
        x, y = series[:-1], series[1:]
        mx, my = sum(x)/len(x), sum(y)/len(y)
        variance = sum((v-mx)**2 for v in x)
        covariance = sum((a-mx)*(b-my) for a,b in zip(x,y))
        slope = covariance / (variance * (1+1/len(x))) if variance else 0
        return my + slope * (series[-1]-mx)

    errors = [abs(history[i])-abs(history[i]-forecast(history[:i])) for i in range(4,len(history))]
    velocity = forecast(history)
    # Use the actual observed interval and current bid/ask for two-sided costs.
    delta = velocity*elapsed
    net = max(delta-buy_cost, -delta-sell_cost)
    result.update(prediction_bps=delta, net_bps=net, median_error_gain=median(errors),
                  comparisons=len(errors))
    return result


def research_priority(row):
    model = row.get("batch_model") or {}
    # Use a paired, prequential advantage for routing research only.
    if model.get("comparisons",0) >= 8 and model.get("median_error_gain",0)>0:
        return model["net_bps"]
    return row.get("rank_bps") or 0
