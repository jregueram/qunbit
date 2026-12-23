from collections import OrderedDict
from concurrent.futures import Future
from unittest.mock import patch
from paper_trading import hybrid_allocation as model

NOW=60000.
BARS=[(NOW-(51-i)*300,1+i*.001,NOW-(51-i)*300) for i in range(52)]
PARAMS=dict(symbol="kraken:XUSD",closes=[(float(t),float(p)) for t,p,_ in BARS],as_of=NOW,
            position_fraction=0.,cash_fraction=.3,spread_fraction=.001,fee_fraction=.002,committee={},side="buy")

def test_prefetch_reuses_exact_request_and_does_not_authorize_trade():
    job=Future()
    with patch.object(model,"_jobs",OrderedDict()),patch.object(model._pool,"submit",return_value=job) as submit:
        assert model.prefetch(PARAMS["symbol"],BARS,NOW)=="pending"
        assert model.propose(**PARAMS)["target_fraction"] is None
        job.set_result(dict(forecast={"combined_return_prediction":.02},variance=.001,risk_aversion=5))
        assert model.prefetch(PARAMS["symbol"],BARS,NOW)=="ready"
        assert model.propose(**PARAMS)["target_fraction"]>0
        submit.assert_called_once()

def test_prefetch_rejects_stale_future_and_invalid():
    with patch.object(model,"_job") as job:
        assert model.prefetch("X",BARS,NOW+330)=="invalid"
        assert model.prefetch("X",BARS[:-1]+[(NOW,1.,NOW+1)],NOW)=="invalid"
        assert model.prefetch("X",BARS[:-1]+[(NOW,0.,NOW)],NOW)=="invalid"
        assert model.prefetch("X",BARS[1:],NOW)=="invalid"
        job.assert_not_called()

def test_prefetch_preserves_existing_worker_capacity():
    assert model.MAX_PENDING_FORECASTS == 8  # one owner batch, independent of active threads
    for cap in (4, 8):
        with patch.object(model, "MAX_PENDING_FORECASTS", cap), patch.object(model, "_jobs", OrderedDict()), \
                patch.object(model._pool, "submit", side_effect=lambda *a:Future()) as submit:
            for i in range(cap):
                assert model.prefetch(str(i),BARS,NOW)=="pending"
            assert model.prefetch("extra",BARS,NOW)=="capacity"
            assert model.prefetch("0",BARS,NOW)=="pending"
            assert submit.call_count==cap
            next(iter(model._jobs.values())).set_result({})
            assert model.prefetch("extra",BARS,NOW)=="pending"
            assert submit.call_count==cap+1
