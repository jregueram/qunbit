"""Verify that live committee receipts can ground the existing owner conversation."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from engines.inference import central_engine as central


class AdvisoryChatTests(TestCase):
    def test_named_agent_uses_its_real_model_and_source_cycle(self):
        with TemporaryDirectory() as directory:
            receipt=dict(role=32, cycle="77", actual_model="modelo-con-evidencia",
                         source_at="2026-12-06T04:20:00Z", source_status="funcional",
                         summary="El aprendizaje usa una etiqueta ya vencida.")
            with patch("agents.role_advisory.context",return_value=[dict(receipt,role=1),receipt]) as context, \
                    patch.object(central,"ask",return_value={"model":"modelo-de-la-respuesta","text":"Respuesta"}) as ask, \
                    patch.object(central.vector_memory,"remember"):
                result=central.respond(Path(directory),"dueño","¿Qué dice el agente 32?")
            context.assert_called_once_with(Path(directory),limit=40)
            messages=ask.call_args.args[0]
            combined=" ".join(item["content"] for item in messages)
            self.assertIn("Aprendizaje continuo",combined)
            self.assertIn("modelo-con-evidencia",combined)
            self.assertIn('"ciclo":"77"',combined)
            self.assertNotIn("Análisis técnico",combined)
            self.assertEqual(result["model"],"modelo-de-la-respuesta")

    def test_greeting_uses_no_committee_work(self):
        with patch("agents.role_advisory.context") as read:
            self.assertEqual(central.agent_notes(Path("."),"Buenos días","general"),[])
        read.assert_not_called()

    def test_missing_inputs_remain_visible_but_never_invent_an_opinion(self):
        with patch("agents.role_advisory.context",return_value=[]) as read:
            self.assertEqual(central.agent_notes(Path("."),"¿Qué dice el equipo de riesgos?","finance"),[])
        read.assert_called_once()
