from contextlib import closing
from pathlib import Path
import tempfile
import sqlite3
import unittest
from unittest.mock import patch
from zipfile import ZipFile
from scripts.private_recovery_copy import snapshot


class PrivateRecovery(unittest.TestCase):
    def test_committed_wal_and_encrypted_credential_are_recoverable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            tokens = root / "profile/Qunbit"
            tokens.mkdir(parents=True)
            (tokens / "sample.dpapi").write_bytes(b"fixture-encrypted")
            archive = root / "private.zip"
            with closing(sqlite3.connect(data / "wallet.sqlite3")) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("CREATE TABLE fills(id INTEGER PRIMARY KEY)")
                db.execute("INSERT INTO fills VALUES (7)")
                db.commit()
                with patch.dict("os.environ", {"LOCALAPPDATA": str(tokens.parent)}):
                    self.assertEqual(snapshot(root, archive), 2)
            with ZipFile(archive) as files:
                self.assertEqual(files.read("windows-credentials/sample.dpapi"), b"fixture-encrypted")
                target = root / "restored.sqlite3"
                target.write_bytes(files.read("data/wallet.sqlite3"))
            with closing(sqlite3.connect(target)) as db:
                self.assertEqual(db.execute("SELECT id FROM fills").fetchall(), [(7,)])
