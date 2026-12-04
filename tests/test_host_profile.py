import sys
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch
from backend import server


class HostProfile(unittest.TestCase):
    def test_command_line_default_and_legacy_rollback(self):
        for args,expected in (([],True),(["--autonomous-paper"],True),(["--legacy-paper"],False)):
            profile=[]
            @contextmanager
            def runtime(*_,autonomous_paper):
                profile.append(autonomous_paper)
                yield object(), SimpleNamespace(settings=SimpleNamespace(origin="fixture"))
            with patch.object(server,"runtime",runtime), patch.object(server,"serve"), patch.object(sys,"argv",["qunbit",*args]),patch("builtins.print"):
                server.main()
            self.assertEqual(profile,[expected])
