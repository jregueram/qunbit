import struct
import unittest
from pathlib import Path


class AndroidQwenCompatibility(unittest.TestCase):
    def test_jni_capability_probe_has_the_correct_elf_for_each_client_abi(self):
        android=Path(__file__).resolve().parents[1]/"android"/"native"
        for abi,(machine,bits) in {"arm64-v8a":(183,2),"armeabi-v7a":(40,1),
                                   "x86":(3,1),"x86_64":(62,2)}.items():
            with self.subTest(abi=abi):
                elf=(android/abi/"libqunbit-capability.so").read_bytes()
                self.assertEqual(elf[:6],b"\x7fELF"+bytes([bits,1]))
                self.assertEqual(struct.unpack_from("<HH",elf,16),(3,machine))
                self.assertIn(b"Java_ch_investai_terminal_DeviceQwen_supportsLocalBackend",elf)
