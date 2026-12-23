from paper_trading.universe_strategy import below_fee_bar, prioritize_fresh


def test_forecast_cost_boundary():
    f = dict(target_fraction=0, forecast_used=.003, source_at=600)
    r = dict(reason="allocation_unchanged", forecast=f, stress_per_leg=.004)
    assert below_fee_bar(r, 899) == 600
    assert below_fee_bar(r, 900) is None
    assert below_fee_bar(dict(r, stress_per_leg=.002), 899) is None
    assert below_fee_bar(dict(r, reason="entry_price_deterioration"), 899) is None
    for change in (dict(target_fraction=.1), dict(forecast_used=float("nan")), dict(source_at=900)):
        assert below_fee_bar(dict(r, forecast=dict(f, **change)), 899) is None


def test_rotation_preserves_exits_followups_retries_and_fallback():
    rows = dict.fromkeys(["held","due","retry","flat","new","new2"])
    late = dict.fromkeys(list(rows)[:4],600)
    pinned = {"held","due","retry"}
    assert list(prioritize_fresh(rows,pinned,late,899)) == ["held","due","retry","new","new2","flat"]
    assert list(prioritize_fresh(rows,pinned,late,900)) == list(rows)
