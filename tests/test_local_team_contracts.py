"""Offline regressions for the HP team routes and provenance."""
import json
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from engines.inference import ai_team, central_engine, collaboration, ollama_local, openclaw_bridge, vector_memory


class LocalTeamContracts(unittest.TestCase):
    def test_only_a_short_report_changes_reasoning_settings(self):
        def respond(endpoint, payload, *, timeout=600):
            self.assertGreater(timeout,0)
            return {"model": payload["model"], "message": {"content": "ok"}}

        with patch.object(ollama_local, "compute_slot", lambda **kw: nullcontext()), patch.object(
            ollama_local, "request", side_effect=respond
        ) as provider:
            for task, concise, expected in (
                ("analysis", True, False), ("analysis", False, None),
                ("finance", True, "low"), ("verification", True, None)
            ):
                result = ai_team.ask([{"role": "user", "content": "prueba"}], task, concise=concise)
                self.assertFalse(result["fallback"])
                self.assertEqual(provider.call_args.args[1].get("think"), expected)

    def test_general_team_tracks_actual_contributors_and_director(self):
        def answer(messages, *, task, concise):
            self.assertTrue(concise)
            requested = ai_team.MODELS[ai_team.SPECIALISTS[task]]
            actual = ai_team.MODELS["assistant"] if task == "verification" else requested
            return dict(text="11", model=actual, requested_model=requested, fallback=actual != requested)

        with patch.object(collaboration, "ask", side_effect=answer) as ask:
            result = collaboration.collaborate("Siete mas cuatro", task="general")
        self.assertEqual([call.kwargs["task"] for call in ask.call_args_list], ["general","verification","finance"])
        self.assertEqual(result["model"], ai_team.MODELS["director"])
        self.assertTrue(result["contributors"][1]["fallback"])
        self.assertEqual(result["contributors"][1]["model"], ai_team.MODELS["assistant"])

    def test_embedding_vectors_must_belong_to_the_declared_space(self):
        model = ollama_local.MODELS["embedding"]
        vectors = [[0.] * 768]
        with patch.object(ollama_local, "compute_slot", nullcontext), patch.object(
            ollama_local, "request"
        ) as provider:
            provider.return_value = {"model": model, "embeddings": vectors}
            self.assertEqual(ollama_local.embed("muestra", model), vectors[0])
            for invalid in ({"model": "wrong", "embeddings": vectors},
                            {"model": model, "embeddings": [[0.]]},
                            {"model": model, "embeddings": [[float("nan")] * 768]}):
                provider.return_value = invalid
                with self.assertRaises(RuntimeError):
                    ollama_local.embed("muestra", model)

    def test_shared_busy_slot_ends_attempt_without_loading_fallbacks(self):
        with patch.object(ai_team, "chat", side_effect=ai_team.ComputeBusy()) as provider:
            with self.assertRaises(ai_team.ComputeBusy):
                ai_team.ask([{"role": "user", "content": "prueba"}], task="analysis")
            self.assertEqual(provider.call_count, 1)

    def test_chat_memory_reuses_question_vector_within_one_request(self):
        with TemporaryDirectory() as tmp, patch.object(
            central_engine, "ask", return_value={"model":"test", "text":"ok"}
        ) as model, patch.object(vector_memory, "embed", return_value=[1., 0.]) as embed, patch.object(
            vector_memory, "seal", side_effect=lambda x: json.dumps(x).encode()
        ), patch.object(vector_memory, "unseal", side_effect=json.loads):
            directory = Path(tmp)
            central_engine.respond(directory, "owner-a", "primer texto")
            central_engine.respond(directory, "owner-a", "segundo texto")
            self.assertEqual(embed.call_count, 2)
            self.assertIn("primer texto", str(model.call_args.args[0]))
            central_engine.respond(directory, "owner-b", "tercer texto")
            self.assertEqual(embed.call_count, 3)
            self.assertNotIn("primer texto", str(model.call_args.args[0]))

    def test_capabilities_uses_scoped_registry_and_caches_public_fields(self):
        inputs = [
            [{"id": "main", "model": "ollama/gpt-oss:20b", "private": "private-field"}],
            {"skills": [{"name": "healthcheck", "eligible": True}, {"name": "missing", "eligible": False}]},
            {"plugins": [{"id": "workboard", "status": "loaded"}, {"id": "inactive", "status": "disabled"}]},
        ]
        with patch.object(openclaw_bridge, "_inventory_at", None), patch.object(
            openclaw_bridge, "_inventory_report", None
        ), patch.object(openclaw_bridge.shutil, "which", return_value="openclaw.cmd"), patch.object(
            openclaw_bridge, "_registry", side_effect=inputs
        ) as listing:
            result = openclaw_bridge.run_task("capabilities")
            self.assertIsNone(result["model"])
            for name in ("main", "gpt-oss:20b", "workboard", "healthcheck"):
                self.assertIn(name, result["text"])
            for value in ("private-field", "missing", "inactive"):
                self.assertNotIn(value, result["text"])
            self.assertEqual(openclaw_bridge.run_task("capabilities"), result)
            self.assertEqual(listing.call_count, 3)
            self.assertEqual(listing.call_args_list[1].args, ("openclaw.cmd","skills","list","--agent","main"))

    def test_openclaw_requires_observed_model_provider_and_text(self):
        envelope = dict(ok=True, status="ok", provider="ollama", model="gemma4:e2b", final="bien")
        with patch.object(openclaw_bridge, "compute_slot", nullcontext), patch.object(
            openclaw_bridge.shutil, "which", return_value="openclaw.cmd"
        ), patch.object(openclaw_bridge.subprocess, "run") as execute:
            execute.return_value = Mock(stdout=json.dumps(envelope))
            self.assertEqual(openclaw_bridge.run_task("status")["model"], envelope["model"])
            execute.return_value = Mock(stdout=json.dumps({"ok": False, "payloads": [envelope]}, indent=2))
            with self.assertRaises(RuntimeError):
                openclaw_bridge.run_task("status")
            for field in ("model", "provider", "final"):
                execute.return_value = Mock(stdout=json.dumps({**envelope, field: ""}))
                with self.assertRaises(RuntimeError):
                    openclaw_bridge.run_task("status")
