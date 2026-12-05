import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import app as rustin_app
from core import api_key_store
from core import models as md
from db.database import init_sqlite_db


class TestFastSetup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "test.db")
        init_sqlite_db(self.db_path)
        self._orig_db = api_key_store.DB_PATH
        api_key_store.DB_PATH = self.db_path
        api_key_store.clear_key_cache()
        md._SESSION_LLM_CACHE.clear()

    def tearDown(self):
        api_key_store.DB_PATH = self._orig_db
        api_key_store.clear_key_cache()
        md._SESSION_LLM_CACHE.clear()
        self.tmp.cleanup()

    def test_build_session_llms_is_lazy_and_cached(self):
        settings = {
            "llm_provider": "Gemini",
            "gemini_api_key": "fake_k1",
            "gemini_api_key_2": "fake_k2",
            "gemini_model": "gemini-2.5-flash",
        }
        t0 = time.perf_counter()
        b1 = md.build_session_llms(settings)
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 0.5)

        b2 = md.build_session_llms(settings)
        self.assertIs(b1, b2)

    def test_shared_base_models_across_roles(self):
        calls = [0]
        mock_model = MagicMock()
        mock_model.bind_tools.return_value = MagicMock()
        mock_model.bind.return_value = MagicMock()
        mock_model.with_structured_output.return_value = MagicMock()

        def counting_factory():
            calls[0] += 1
            return [mock_model]

        bundle = md.SessionLLMs(provider="Groq", model_name="m", _base_factory=counting_factory)
        self.assertEqual(calls[0], 0)

        _ = bundle.base_llm
        _ = bundle.orchestrator_llm
        _ = bundle.orchestrator_project_llm
        _ = bundle.planner_llm
        _ = bundle.thinking_llm
        _ = bundle.coder_thinking_llm
        _ = bundle.coding_llm
        _ = bundle.research_llm
        _ = bundle.welcome_message_llm
        _ = bundle.memory_update_llm
        _ = bundle.title_generator_llm

        self.assertEqual(calls[0], 1)

    def test_api_key_store_skips_reencrypt_when_unchanged(self):
        real_encrypt = api_key_store.encrypt_api_key
        enc_calls = [0]

        def wrapped_encrypt(plaintext):
            enc_calls[0] += 1
            return real_encrypt(plaintext)

        with patch("core.api_key_store.encrypt_api_key", side_effect=wrapped_encrypt):
            api_key_store.save_api_keys("u1", "gemini", ["k1", "k2"])
            self.assertEqual(enc_calls[0], 2)

            api_key_store.save_api_keys("u1", "gemini", ["k1", "k2"])
            self.assertEqual(enc_calls[0], 2)

            api_key_store.save_api_keys("u1", "gemini", ["k1", "k3"])
            self.assertEqual(enc_calls[0], 4)

    def test_validate_provider_http_all_providers(self):
        ok_gemini = MagicMock(status_code=200)
        ok_gemini.json.return_value = {"models": [{"name": "models/gemini-2.5-flash"}]}
        with patch("requests.get", return_value=ok_gemini):
            ok, _, models = rustin_app._validate_provider_http("Gemini", "key1")
            self.assertTrue(ok)
            self.assertEqual(models, ["gemini-2.5-flash"])

        ok_or = MagicMock(status_code=200)
        with patch("requests.get", return_value=ok_or):
            ok, _, _ = rustin_app._validate_provider_http("OpenRouter", "key1")
            self.assertTrue(ok)

        ok_groq = MagicMock(status_code=200)
        ok_groq.json.return_value = {"data": [{"id": "llama-3.3-70b-versatile"}]}
        with patch("requests.get", return_value=ok_groq):
            ok, _, models = rustin_app._validate_provider_http("Groq", "key1")
            self.assertTrue(ok)
            self.assertEqual(models, ["llama-3.3-70b-versatile"])

        ok_ollama = MagicMock(status_code=200)
        ok_ollama.json.return_value = {"models": [{"name": "llama3.2:1b"}]}
        with patch("requests.get", return_value=ok_ollama):
            ok, _, models = rustin_app._validate_provider_http("Ollama (Local)", "", "http://127.0.0.1:11434")
            self.assertTrue(ok)
            self.assertEqual(models, ["llama3.2:1b"])

        bad_resp = MagicMock(status_code=401, text="Unauthorized")
        with patch("requests.get", return_value=bad_resp):
            for prov in ("Gemini", "OpenRouter", "Groq", "Ollama (Local)"):
                ok, msg, _ = rustin_app._validate_provider_http(prov, "bad", "http://127.0.0.1:11434")
                self.assertFalse(ok)
                self.assertIn("Unauthorized", msg)


if __name__ == "__main__":
    unittest.main()
