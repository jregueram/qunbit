"""Only decline an otherwise approved native paper allocation exceeding a fresh physical ceiling."""
from math import isfinite


def contrast(d, finished):
    try:
        ev = d["evidence"]
        review = ev["quantum_review"]
        auth = d["native_authorization"]
        if (auth["account_scope"] != "owner" or ev["route"] != "native_epoch_rehearsal"
                or d["action"] != "pass" or d["side"] != "buy" or "position_protection" in ev
                or ev["native_forecast"].get("profit_protection")
                or review["status"] != "disagree" or review.get("policy") != "physical-buy-ceiling-v1"
                or not d["at"] <= finished < min(review["expires"],ev["expires"],ev["signal_expires"])):
            return
        target = 100 * ev["native_forecast"]["allocation_trace"]["effective_target"]
        if not 0 < target <= 100 or target != review["target_pct"]:
            return
        rows = d["physical"]
        for r in rows:
            if (r["side"] != "buy" or r["instrument"] != d["market"]
                    or r["input_hash"] != review["input_hash"] or not r["job_id"] or not r["backend"]
                    or not r["received"] <= d["at"] or r["expires"] != review["expires"]
                    or not isfinite(r["target_pct"]) or not 0 <= r["target_pct"] <= 100):
                return
        cap = min(r["target_pct"] for r in rows)
        if cap == review["physical_bound_pct"] and cap < target:
            return dict(policy=review["policy"],without_qpu="pass",with_qpu="wait",
                        market=d["market"],side="buy",proposed_qty=d["quantity"],authorized_qty="0",
                        target_pct=target,ceiling_pct=cap,at=finished,
                        blocking_jobs=[r["job_id"] for r in rows if r["target_pct"] < target])
    except (KeyError,TypeError,ValueError,ArithmeticError,AttributeError):
        return
