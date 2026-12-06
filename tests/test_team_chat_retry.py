"""Reintentos del chat HTTP sobre el almacén cifrado de turnos."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend import qwen_conversation, qwen_panel
from backend.identity import Denied


class ChatRetryTests(unittest.TestCase):
    def test_retry_during_inference_reuses_only_the_same_owner_and_question(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(qwen_panel, "_busy", False), patch.object(
            qwen_panel, "telemetry", return_value={}
        ), patch.object(qwen_panel, "Thread") as thread, patch.object(
            qwen_conversation, "seal", side_effect=lambda text: text.encode()
        ), patch.object(qwen_conversation, "unseal", side_effect=lambda value: value.decode()):
            directory = Path(tmp)
            def send(owner, text, key):
                return qwen_panel.ask(directory, owner, text, key)
            original = send("ana", "Pregunta", "misma")
            self.assertEqual(original, {"accepted": True, "id": "misma"})
            self.assertEqual(send("ana", "Pregunta", "misma"), original)
            for owner, text, key in (("ana", "Distinta", "misma"),
                                     ("otro", "Pregunta", "misma"),
                                     ("ana", "Otra", "nueva")):
                with self.assertRaises(Denied) as raised:
                    send(owner, text, key)
                self.assertEqual(raised.exception.status, 409)
            qwen_conversation.finish(directory, "ana", "misma", "Respuesta", model="modelo-real")
            qwen_panel._busy = False
            self.assertEqual(send("ana", "Pregunta", "misma"), original)
            self.assertEqual(thread.call_count, 1)
            self.assertEqual([t["role"] for t in qwen_conversation.recent(directory, "ana")],
                             ["user", "assistant"])
            self.assertEqual(qwen_conversation.recent(directory, "otro"), [])
