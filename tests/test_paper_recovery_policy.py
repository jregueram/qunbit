from paper_trading.v2_risk import loss_limit, recovery_cash_cap, recovery_order_veto, recovery_policy, RECOVERY_POLICY
import json

def test_policy_is_explicit_and_never_resets_peak(tmp_path):
    assert loss_limit(8770,10073,8832)=="drawdown_limit"
    assert recovery_policy(tmp_path) is None
    (tmp_path/"paper-recovery-policy.json").write_text(json.dumps(RECOVERY_POLICY))
    p=recovery_policy(tmp_path)
    assert loss_limit(8770,10073,8832,policy=p) is None
    assert loss_limit(8500,10073,8832,policy=p)=="drawdown_limit"
    assert loss_limit(8700,10073,9300,policy=p)=="daily_loss_limit"
    assert recovery_cash_cap(8770,10073,p)==701
    assert recovery_order_veto(8770,10073,702,p)=="recovery_order_size_limit"
    assert recovery_order_veto(8770,10073,701,p) is None
    assert recovery_cash_cap(9200,10073,p) is None
    assert loss_limit(8770,10073,8832,policy={"mode":"live","max_drawdown_pct":15})=="drawdown_limit"
