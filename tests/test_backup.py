from pathlib import Path
import secrets
import tempfile
import unittest
from backend.ledger import Ledger
from backend.authority import authority

try:
    from memory.vault import backup, restore
    from cryptography.exceptions import InvalidTag
except ImportError:
    backup = None


@unittest.skipIf(backup is None, "Instale el perfil opcional backup")
class VaultTests(unittest.TestCase):
    def test_v2_preserves_capital_and_identity_revokes_sessions_and_halts(self):
        from agents.registry import Registry
        from backend.identity import Accounts, Denied, Settings
        from paper_trading.v2_engine import Engine

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "original"
            source.mkdir()
            settings = Settings("http://127.0.0.1:8765")
            pc = Accounts(source / "identity.sqlite3", settings)
            password = secrets.token_urlsafe(24)
            _, session = pc.email_register("owner@example.com", password)
            engine = Engine(source, Registry(source / "agents.sqlite3"))
            before = engine.state()["balances"]
            archive = root / "qunbit.vault"
            backup(source, archive, password)
            dest = root / "restored"
            restore(archive, dest, password)
            recovered = Engine(dest, Registry(dest / "agents.sqlite3")).state()
            self.assertEqual(before, recovered["balances"])
            self.assertTrue(recovered["halted"])
            identity = Accounts(dest / "identity.sqlite3", settings)
            with self.assertRaises(Denied):
                identity.who(session)
            _, new_session = identity.login("owner@example.com", password)
            self.assertEqual(identity.who(new_session)["email"], "owner@example.com")

    def test_micro_profile_and_forward_snapshot(self):
        from paper_trading.forward import Forward

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            password = secrets.token_urlsafe(32)
            ledger = Ledger(root / "micro" / "ledger.sqlite3", profile="micro")
            backup(root / "micro", root / "micro.vault", password)
            restore(root / "micro.vault", root / "new_micro", password)
            restored = Ledger(root / "new_micro" / "ledger.sqlite3", profile="micro")
            self.assertEqual(restored.state()["cash_chf"], ledger.state()["cash_chf"])
            stream = Forward(root / "observations" / "references.sqlite3")
            backup(root / "observations", root / "forward.vault", password)
            restore(root / "forward.vault", root / "new_observations", password)
            self.assertEqual(
                Forward(root / "new_observations" / "references.sqlite3").status(),
                stream.status(),
            )

    def test_fail_closed_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "source"
            ledger = Ledger(data / "ledger.sqlite3")
            ledger.demo("check")
            before = ledger.state()
            archive = root / "copy.vault"
            password = secrets.token_urlsafe(32)
            with authority(data), self.assertRaises(RuntimeError):
                backup(data, archive, password)
            backup(data, archive, password)
            with self.assertRaises(InvalidTag):
                restore(archive, root / "bad", password + "bad")
            self.assertFalse((root / "bad").exists())
            dest = root / "restored"
            restore(archive, dest, password)
            state = Ledger(dest / "ledger.sqlite3").state()
            for field in ("cash_chf", "equity_chf", "positions", "orders"):
                self.assertEqual(state[field], before[field])
            self.assertTrue(state["halted"] and state["reconciliation_required"])
            with self.assertRaises(FileExistsError):
                restore(archive, dest, password)
            damaged = bytearray(archive.read_bytes())
            damaged[-1] ^= 1
            archive.write_bytes(damaged)
            with self.assertRaises(InvalidTag):
                restore(archive, root / "bad", password)
