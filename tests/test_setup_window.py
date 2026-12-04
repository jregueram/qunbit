import hashlib
import unittest
from unittest.mock import patch
from uuid import uuid4

from engines.quantum import setup_window as setup


class SetupWindowTest(unittest.TestCase):
    def test_scopes_and_provider_mapping(self):
        digest = hashlib.sha256(b"test-token").hexdigest()
        iqm = setup.settings("iqm", [" test-token ", "garnet"], True)
        self.assertEqual(list(iqm.values()), ["test-token", digest, "garnet"])
        quafu = setup.settings("quafu", ["test-token"], True)
        self.assertEqual(list(quafu.values()), ["test-token", digest])
        org = str(uuid4())
        oq = setup.settings("openquantum", [org, "client", "secret"], True)
        self.assertEqual(list(oq.values()), [org, org, org, "client", "secret"])
        for provider, fields, accepted in (
            ("openquantum", [org, "client", "secret"], False),
            ("openquantum", ["invalid", "client", "secret"], True),
            ("iqm", ["token", "simulator"], True),
            ("quafu", [" "], True),
        ):
            with self.subTest(provider=provider), self.assertRaises(ValueError):
                setup.settings(provider, fields, accepted)

    def test_launch_with_incomplete_worker_report(self):
        try:
            window = setup.tk.Tk()
        except setup.tk.TclError as exc:
            self.skipTest(str(exc))
        self.addCleanup(window.destroy)
        window.withdraw()
        with patch.object(setup.Path, "read_text", return_value='{"providers": []}'):
            tabs = setup.build(window)
        self.assertEqual(
            [tabs.tab(i, "text") for i in tabs.tabs()],
            [profile[0] for profile in setup.PROFILES.values()],
        )
