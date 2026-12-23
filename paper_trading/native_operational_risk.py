"""Apply native paper campaign loss and recovery sizing limits."""
from paper_trading.native_campaign_risk import model_sized_campaign
from paper_trading.v2_risk import loss_limit,recovery_order_veto

def buy_veto(db,plan,risk,equity,projected,spend,now,*,repair=False,manual=False):
    if model_sized_campaign(plan) and not manual:
        return None
    settings=plan["risk"].get("paper_recovery_policy")
    reason=loss_limit(projected,risk["peak_usd_minor"],risk["day_open_usd_minor"],policy=settings)
    if reason:return reason
    return recovery_order_veto(equity,risk["peak_usd_minor"],spend,settings)
