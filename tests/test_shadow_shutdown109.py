"""Only complete a normal shutdown after accepted shadow observations reach SQLite."""
import sqlite3
import threading
from contextlib import closing
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from learning.native_shadow import Observer


class ShadowShutdownTests(TestCase):
    def test_stop_drains_queued_events_to_their_original_epoch(self):
        started, release, stop = threading.Event(), threading.Event(), threading.Event()

        def persist(db, directory, epoch, cycle, *unused):
            started.set()
            if not release.wait(5):
                raise RuntimeError("fixture timed out")
            db.execute("INSERT INTO validation VALUES(?,?,?)", (epoch, cycle, "{}"))

        with TemporaryDirectory() as temp, patch("learning.native_shadow.record", persist):
            directory = Path(temp)
            observer = Observer(directory, "old-paper-epoch", stop)
            try:
                observer.submit(1)
                self.assertTrue(started.wait(5))
                observer.submit(2)
                stop.set()
            finally:
                release.set()
                observer.close()
            observer.submit(3)
            self.assertFalse(observer.thread.is_alive())
            self.assertEqual(observer.dropped, 1)
            with closing(sqlite3.connect(directory / "native-shadow.sqlite3")) as db:
                records = db.execute("SELECT * FROM validation ORDER BY rowid").fetchall()
            self.assertEqual([row[:2] for row in records], [("old-paper-epoch", 1), ("old-paper-epoch", 2)])
