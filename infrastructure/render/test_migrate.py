import secrets
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from cryptography.exceptions import InvalidTag

from agents.registry import Registry
from backend.identity import Accounts, Denied, Settings
from infrastructure.render.migrate import import_portfolio
from memory.vault import backup
from paper_trading.v2_engine import Engine
from tests.test_v2_engine import Advisor, Frames


class MigrationTest(unittest.TestCase):
    def test_import_of_used_portfolio_and_recovery(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            source.mkdir()
            settings = Settings("http://127.0.0.1:8765")
            login = secrets.token_urlsafe(24)
            passphrase = secrets.token_urlsafe(24)
            accounts = Accounts(source / "identity.sqlite3", settings)
            _, session = accounts.email_register("test@example.com", login)
            registry = Registry(source / "agents.sqlite3")
            feed = Frames()
            advisor = Advisor()
            engine = Engine(source, advisor, feed=feed, clock=lambda: feed.now)
            for side in ("buy", "sell", "sell"):
                advisor.intent = side
                feed.now += 16
                state = engine.step()
                registry.cycle(state, cycle_id=str(state["cycle"]))
            self.assertEqual({row["side"] for row in engine.orders()}, {"buy", "sell"})
            archive = root / "cutover.vault"
            backup(source, archive, passphrase)
            destination = root / "disk" / "portfolio"
            with self.assertRaises(InvalidTag):
                import_portfolio(archive, destination, passphrase + "invalid")
            self.assertFalse(destination.exists())
            self.assertTrue(import_portfolio(archive, destination, passphrase))
            migrated_registry = Registry(destination / "agents.sqlite3")
            migrated = Engine(destination, migrated_registry)
            self.assertTrue(migrated.state()["halted"])
            self.assertEqual(migrated.state()["balances"], engine.state()["balances"])
            self.assertEqual(migrated.orders(), engine.orders())
            self.assertEqual(migrated_registry.list(), registry.list())
            owner = Accounts(destination / "identity.sqlite3", settings)
            with self.assertRaises(Denied):
                owner.who(session)
            _, new_session = owner.login("test@example.com", login)
            self.assertEqual(owner.who(new_session)["email"], "test@example.com")
            with self.assertRaises(FileExistsError):
                import_portfolio(archive, destination, passphrase)
            with closing(sqlite3.connect(source / "paper_v2.sqlite3")) as db, db:
                db.execute("UPDATE wallet SET units=units+1 WHERE asset='CHF'")
            corrupt = root / "inconsistent.vault"
            backup(source, corrupt, passphrase)
            bad = root / "disk" / "bad"
            with self.assertRaisesRegex(RuntimeError, "Descuadre"):
                import_portfolio(corrupt, bad, passphrase)
            self.assertFalse(bad.exists())


if __name__ == "__main__":
    unittest.main()
