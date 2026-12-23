from contextlib import closing
from datetime import datetime, timezone
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from agents import role_impact
from engines.inference import role_cuda
from learning import paired15
from learning.hybrid_tournament_v93 import Tournament
from learning.timed_probes import observe


def make(at=12000, currency="USD", blocked=False):
    quote = dict(bid="10", ask="10.001", bid_size="20", ask_size="20",
                 bid_at=str(at), ask_at=str(at), received_at=str(at))
    stamps = [at-300*(39-i) for i in range(40)]
    role = dict(id=26, effect=.95, weight_bps=10000, applied=True, veto=blocked,
                data_at=datetime.fromtimestamp(at,timezone.utc).isoformat())
    return dict(at=at, bar=at, market="kraken:X"+currency, base="X", currency=currency,
        signal_cycle="1", quote=quote, step=".001", min_quantity=".001", min_notional="1",
        fee_fraction=.001, minimum_fee=".05", slippage=.0005,
        closed_bars=[[t,6.1+i*.1,t] for i,t in enumerate(stamps)],
        committee=dict(factor=0 if blocked else .05, veto=blocked, source_cycle="1", source_roles=[role]))


def capture(tmp, currency="USD", blocked=False):
    with closing(Tournament(tmp).connect()) as db, db:
        s = make(currency=currency,blocked=blocked)
        observe(db,s)
        q = make(12908)["quote"]
        q.update(bid="9.0",ask="9.1")
        rules={k:s[k] for k in ("step","min_quantity","min_notional")}
        paired15.mark(db,s["market"],currency,"X",q,rules,12908,"scanner_l2")


class ImpactTests(TestCase):
    def test_matured_same_lot_debit_currency_separation_and_recovery(self):
        with TemporaryDirectory() as tmp, closing(sqlite3.connect(":memory:")) as db:
            capture(tmp)
            capture(tmp,"USDT")
            role_impact.update(db,tmp,13000)
            self.assertEqual(role_impact.scores(db,13000),{})
            role_impact.update(db,tmp,13050,limit=1)
            role_impact.update(db,tmp,13051,limit=1)
            role_impact.update(db,tmp,13052)
            s=role_impact.scores(db,13052)[26]
            self.assertEqual(set(s),{"USD","USDT"})
            self.assertEqual(s["USD"]["eligible"],1)
            self.assertEqual(s["USD"]["helped"],1)
            self.assertGreater(s["USD"]["mean_contribution"],0)
            self.assertEqual(role_impact.scores(db,12001),{})

    def test_invalid_commitment_and_no_veto_removal(self):
        with TemporaryDirectory() as tmp, closing(sqlite3.connect(":memory:")) as db:
            capture(tmp,blocked=True)
            capture(tmp,"USDT")
            with closing(Tournament(tmp).connect()) as source, source:
                source.execute("UPDATE paired15 SET digest='altered' WHERE currency='USDT'")
            role_impact.update(db,tmp,13050)
            self.assertEqual(role_impact.scores(db,13050),{})
            self.assertEqual(db.execute("SELECT invalid FROM role_probe_progress").fetchone()[0],1)

    def test_cuda_falls_back_before_running_on_unknown_or_hot_board(self):
        spec=dict(retry=False,priority=False,resident=False,num_ctx=2048)
        with patch.object(role_cuda,"telemetry",return_value={"name":"RTX 2000 Ada","temp_c":85}):
            self.assertFalse(role_cuda.eligible("qwen3.5:9b",spec))
        self.assertFalse(role_cuda.eligible("qwen3.5:9b",dict(spec,priority=True)))
        self.assertFalse(role_cuda.eligible("unknown",spec))
