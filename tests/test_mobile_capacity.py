from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from backend import mobile_capacity as cap
from backend.identity import Denied
from backend.qwen_peer import compute_share, request


def wire():
    return dict(protocol=1,cpu_class="extended",runtime_id=cap.RUNTIME,model_id=cap.MODEL,
                model_sha256=cap.DIGEST,context_tokens=2048,max_output_tokens=8,
                safety_tokens=64,counting_mode="gguf-exact")


class MobileCapacity(unittest.TestCase):
    def test_fixed_runtime_ceiling_and_bounded_output(self):
        normalized=cap.normalize(wire())
        self.assertEqual((normalized["input_token_budget"],normalized["max_prompt_bytes"]),(1976,1816))
        for mode in ("gguf-exact","utf8-upper-bound"):
            self.assertEqual(cap.normalize(dict(wire(),counting_mode=mode))["input_token_budget"],1976)
        for changes in (dict(context_tokens=4096),dict(context_tokens=True),dict(model_sha256="0"*64),
                        dict(max_output_tokens=256),dict(safety_tokens=0),dict(private_owner="other"),
                        dict(counting_mode=["gguf-exact"])):
            with self.subTest(changes=changes),self.assertRaises(Denied):
                cap.normalize(dict(wire(),**changes))

    def test_ios_requires_same_model_context_and_native_sample(self):
        ios=dict(wire(),runtime_id=cap.IOS_RUNTIME,
                 telemetry=dict(sample_input_tokens=44,sample_elapsed_ms=2100,sample_at=1800000000))
        self.assertEqual(cap.normalize(ios)["input_token_budget"],1976)
        for changes in (dict(telemetry={}),dict(counting_mode="utf8-upper-bound"),
                        dict(runtime_id="unknown-ios"),dict(model_sha256="0"*64),
                        dict(context_tokens=4096)):
            with self.subTest(changes=changes),self.assertRaises(Denied):
                cap.normalize(dict(ios,**changes))

    def test_legacy_and_unconfirmed_models_are_numerical_only(self):
        zero={k:v for k,v in cap.basic().items() if k in cap.FIELDS}
        self.assertEqual(cap.normalize(zero),cap.normalize(None))
        self.assertEqual(cap.normalize(zero)["input_token_budget"],0)
        with self.assertRaises(Denied):
            cap.normalize(dict(zero,model_id=cap.MODEL))

    def test_expiry_removes_model_and_account_keys_are_separate(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)
            for owner,budget in (("owner-a",wire()),("owner-b",{k:v for k,v in cap.basic().items() if k in cap.FIELDS})):
                self.assertEqual(request(p,owner,dict(action="peer_task",device_id="same",capacity=budget),100),{"task":None})
            def profile(owner,now):
                info=compute_share(p,owner,now)
                return next(d["capacity"] for d in info["devices"] if d["device"]=="same")
            self.assertEqual(profile("owner-a",110)["context_tokens"],2048)
            self.assertEqual(profile("owner-b",110)["context_tokens"],0)
            self.assertFalse(profile("owner-a",100+cap.TTL+1)["fresh"])
            self.assertEqual(profile("owner-a",100+cap.TTL+1)["input_token_budget"],0)
