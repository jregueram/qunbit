"""Future Qunbit host integration example: returns proposals, never sends orders.

Run this independent file first. Do not replace any Qunbit engine automatically.
The account/session fixture is synthetic and is not the user's original account.
"""
import json
import numpy as np
import pandas as pd

from qunbit_extension.integration import propose_for_existing_qunbit

rng = np.random.default_rng(7)
prices = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, .01, (160, 4)), axis=0)),
                      index=pd.date_range("2024-01-01", periods=160, tz="UTC"),
                      columns=["SYNTH_A", "SYNTH_B", "SYNTH_C", "SYNTH_D"])
account = {
    "equity_cents": 1000000,
    "cash_cents": 1000000,
    "peak_cents": 1000000,
    "day_open_cents": 1000000,
    "as_of": prices.index[-1].isoformat(),
    "data_age_seconds": 0,
    "halted": False,
    "session": {
        "day": prices.index[-1].date().isoformat(),
        "opening_equity": 1000000,
        "opening_capital": 1000000,
        "high": 1000000,
        "stopped_at": None,
        "capital": 1000000,
    },
}
proposal = propose_for_existing_qunbit(prices, account=account, quantum_enabled=True)
print(json.dumps(proposal, indent=2, ensure_ascii=False, allow_nan=False))

