"""Out-of-process, offline FinRL stock environment compatibility smoke test.

Only arithmetic on an explicit unit-test fixture. No historical quotes,
benchmark claim, broker connector, credentials, file output or trading agent.
"""
from importlib.metadata import distribution
from math import isclose
from pathlib import Path
import json
import runpy


def exercise():
    import numpy as np
    import pandas as pd
    dist = distribution("FinRL")
    if dist.version != "0.3.7":
        raise RuntimeError("Only pinned FinRL simulation source is supported")
    target = Path(dist.locate_file("finrl/meta/env_stock_trading/env_stocktrading.py"))
    # The FinRL package imports live broker drivers on import. Load only the
    # self-contained Gym simulation class from the isolated installed wheel.
    env_class = runpy.run_path(str(target))["StockTradingEnv"]
    frame = pd.DataFrame(dict(tic=["TEST"]*3,date=["t0","t1","t2"],
                              close=[10.,10.,10.],blocked=[0,0,0]))
    sim = env_class(frame,stock_dim=1,hmax=1,initial_amount=25,num_stock_shares=[0],
                    buy_cost_pct=[.008],sell_cost_pct=[.008],reward_scaling=1.,
                    state_space=4,action_space=1,tech_indicator_list=["blocked"])
    try:
        sim.reset()
        sim.step(np.array([1.]))
        state,*_ = sim.step(np.array([-1.]))
        if not (isclose(state[0],24.84) and state[2]==0 and
                sim.trades==2 and isclose(sim.cost,.16)):
            raise AssertionError("simulator_fixture_disagrees")
        return dict(version=dist.version,fixture=True,offline=True,authority=False,
                    simulated_legs=sim.trades,fee_arithmetic=True,
                    paired_economic_test=False,production_compatible=False,
                    reason="Stock fixture lacks Qunbit executable depth, minimum fees and fractional lot rules")
    finally:
        sim.close()


if __name__ == "__main__":
    print(json.dumps(exercise()))

