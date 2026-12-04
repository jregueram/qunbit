import json
import tempfile
import unittest
from pathlib import Path
import sqlite3

from scripts.exit_depth_audit import SCALE, audit, read


def event(at, side, quantity, gross, fee, depth, *, origin="automatic", source="market"):
    receipt = json.dumps({"book": {"bid_size": depth}, "native_book": {"bid_size": "100"}})
    return dict(seq=at, at=at, source=source, asset="position", side=side,
                units=quantity*SCALE, gross=gross, fee=fee, origin=origin,
                market_key="plaza:par", receipt=receipt)


class DepthAudit(unittest.TestCase):
    def test_fifo_partial_lots_carry_entry_and_exit_fees_across_frozen_cutoffs(self):
        rows = [event(1, "buy", 2, 200, 0, "100", source="contribution"),
                event(2, "buy", 4, 400, 4, "5"),
                event(3, "buy", 3, 300, 6, "100"),
                event(4, "sell", 3, 330, 3, "100"),
                event(5, "sell", 6, 540, 6, "100"),
                event(6, "buy", 1, 100, 1, "0.1")]
        out = audit(rows, cut=4, end=5)
        self.assertEqual(out["automatic_buys"], 2)
        self.assertEqual(out["sales_matched_to_sample"], {"by_cut": 1, "after_cut": 1})
        over = out["classifications"]["position"]["exceeded"]
        allowed = out["classifications"]["position"]["within"]
        self.assertEqual(over["by_cut"]["realized_net_chf"], .08)  # 109 cents net less 101
        self.assertEqual(over["by_cut"]["matched_basis_pct"], 25)
        self.assertEqual(over["after_cut"]["realized_net_chf"], -.36)
        self.assertEqual(allowed["after_cut"]["realized_net_chf"], -.39)
        self.assertIsNone(allowed["by_cut"]["weighted_net_bps"])
        self.assertEqual(out["classifications"]["alone"]["within"]["by_cut"]["lots"], 2)

    def test_absence_depth_and_coverage_and_no_opening_basis(self):
        row = event(1, "buy", 1, 100, 1, None)
        r = audit([row], cut=1, end=2)
        self.assertEqual(r["classifications"]["position"]["unknown"]["by_cut"]["lots"], 1)
        self.assertIsNone(r["classifications"]["position"]["unknown"]["by_cut"]["weighted_net_bps"])
        with self.assertRaisesRegex(ValueError, "Inventario"):
            audit([event(1, "sell", 1, 100, 1, "100")], cut=1, end=1)

    def test_database_open_is_read_only_and_missing_path_is_not_created(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "missing.sqlite3"
            with self.assertRaises(sqlite3.OperationalError):
                read(path, 1, 2)
            self.assertFalse(path.exists())
