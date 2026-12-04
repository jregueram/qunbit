import tempfile,unittest
from pathlib import Path
from backend import qwen_conversation as chat
from backend.identity import Denied

class SharedChat(unittest.TestCase):
    def test_device_sync_retries_and_owner_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)
            question="mensaje-privado-de-prueba"
            self.assertTrue(chat.ingest(directory,"Ana",question,"tablet1",answer="Hola"))
            self.assertFalse(chat.ingest(directory,"Ana",question,"tablet1",answer="Hola"))
            with self.assertRaises(Denied):
                chat.ingest(directory,"Ana",question,"tablet1",answer="Cambio")
            self.assertEqual(chat.recent(directory,"Luis"),[])
            chat.ingest(directory,"Ana","Desde el HP","hp1")
            revision=chat.revision(directory,"Ana")
            self.assertEqual(chat.revision(directory,"Luis"),0)
            chat.finish(directory,"Ana","hp1","Respuesta del HP")
            self.assertGreater(chat.revision(directory,"Ana"),revision)
            turns=chat.recent(directory,"Ana")
            self.assertEqual([x["source"] for x in turns],["android","android","hp","hp"])
            self.assertEqual(turns[-1]["text"],"Respuesta del HP")
            self.assertNotIn(question.encode(),(directory/"qwen-chat.sqlite3").read_bytes())
