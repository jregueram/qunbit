"""Offline pre-entry stress checks. No grants, portfolio calls or executable signals."""
from decimal import Decimal as D

# Product risk is distinct from economic exposure and issuer/venue risk.
METALS={"SLVON":"silver","GLDON":"gold","GLDX":"gold","PAXG":"gold","XAUT":"gold"}


def limits(order,positions,remaining_usd,limits_usd,*,as_of,freeze_until):
    """Extra constraints on a pre-existing maximum. Missing data means abstain."""
    def qty(x):
        v=D(str(x))
        if not v.is_finite() or v<0:
            raise ValueError
        return v
    def underlying(x):
        base=x["base"]
        return METALS.get(base) or x.get('reference') or base
    def keys(x):
        return ("portfolio", "underlying:"+underlying(x), "factor:"+x["factor"],
                "venue:"+x["venue"], "currency:"+x["quote"], "issuer:"+x["issuer"])
    try:
        if not (order["observed_at"]<=as_of<min(order["expires"],freeze_until)):
            return ("stale",)
        if order["quote"] not in {"USD","USDT"}:
            return ("unsupported",)
        order_keys=keys(order)
        amount=qty(order["all_in_usd"])
        if not amount:
            return ("empty",)
        failures=[]
        if amount>qty(remaining_usd):
            failures.append("existing_limit")
        if amount>qty(order["depth_usd"]):
            failures.append("depth")
        if qty(order["session_loss_usd"])>=qty(limits_usd["session_loss"]):
            failures.append("loss")
        used={k:D(0) for k in order_keys}
        for lot in positions:
            if lot["epoch"]!=order["epoch"] or lot["marked_at"]>as_of:
                return ("unmatched_inventory",)
            for key in keys(lot):
                if key in used:
                    used[key]+=qty(lot["exposure_usd"])
        for key,value in used.items():
            cap=qty(limits_usd[key])
            if key.startswith("underlying:"):
                cap=min(cap,qty(order["equity_usd"])*D(".25"))
            if value+amount>cap:
                failures.append(key)
        return tuple(failures)
    except (TypeError,KeyError,ArithmeticError,ValueError):
        return ("incomplete_evidence",)
