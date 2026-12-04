import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from scripts.reconcile_restored_wallet import reconcile


class ReconcileTests(unittest.TestCase):
    def test_fee_and_units_checked_separately(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "restored.db"
            with closing(sqlite3.connect(path)) as db:
                db.executescript("""
                    CREATE TABLE wallet(asset,units);
                    CREATE TABLE funding(asset,units);
                    CREATE TABLE fills(asset,side,units,gross,fee);
                    CREATE TABLE market_fills(wallet_asset,side,units,gross,fee);
                    INSERT INTO funding VALUES('CHF',10000);
                    INSERT INTO fills VALUES('ETH','buy',50,1000,3);
                    INSERT INTO market_fills VALUES('ETH','sell',20,420,1);
                    INSERT INTO wallet VALUES('CHF',9416),('ETH',30);
                """)
                self.assertEqual(reconcile(path), ({"fills":1, "market_fills":1}, 2))
                db.execute("UPDATE wallet SET units=31 WHERE asset='ETH'")
                db.commit()
                with self.assertRaises(ValueError):
                    reconcile(path)
                db.execute("UPDATE wallet SET units=30 WHERE asset='ETH'")
                db.execute("UPDATE fills SET fee=0")
                db.commit()
                with self.assertRaises(ValueError):
                    reconcile(path)
