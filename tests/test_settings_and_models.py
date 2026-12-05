import contextvars
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import api_key_store
from core import models as md
from db.database import init_sqlite_db


class TestSettingsAndModels(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "test.db")
        init_sqlite_db(self.db_path)
        self._orig_db = api_key_store.DB_PATH
        api_key_store.DB_PATH = self.db_path

    def tearDown(self):
        api_key_store.DB_PATH = self._orig_db
        self.tmp.cleanup()

    def test_persist_and_load_settings_roundtrip(self):
        settings_in = {
            "llm_provider": "Groq",
            "groq_api_key": "gsk_test_12345",
            "groq_model": "llama-3.3-70b-versatile",
            "terminal_access": False,
        }
        api_key_store.save_settings_dict("user_1", settings_in)
        loaded = api_key_store.load_all_saved_settings("user_1")
        self.assertEqual(loaded.get("llm_provider"), "Groq")
        self.assertEqual(loaded.get("groq_api_key"), "gsk_test_12345")
        self.assertEqual(loaded.get("groq_model"), "llama-3.3-70b-versatile")
        self.assertEqual(loaded.get("terminal_access"), False)

    def test_groq_session_llms_do_not_use_ollama_for_title_generator(self):
        bundle = md.build_session_llms({
            "llm_provider": "Groq",
            "groq_api_key": "gsk_test_12345",
            "groq_model": "llama-3.1-8b-instant",
        })
        self.assertIsNotNone(bundle.title_generator_llm)
        self.assertNotIn("Ollama", type(bundle.title_generator_llm).__name__)
        self.assertIsNotNone(bundle.planner_llm)
        self.assertIsNotNone(bundle.coding_llm)
        self.assertIsNotNone(bundle.research_llm)

    def test_per_session_llm_isolation_via_contextvars(self):
        b_groq = md.build_session_llms({
            "llm_provider": "Groq",
            "groq_api_key": "gsk_key_a",
            "groq_model": "llama-3.1-8b-instant",
        })
        b_or = md.build_session_llms({
            "llm_provider": "OpenRouter",
            "openrouter_api_key": "or_key_b",
            "openrouter_model_name": "anthropic/claude-3.5-sonnet",
        })

        ctx1 = contextvars.copy_context()
        ctx2 = contextvars.copy_context()

        ctx1.run(md.set_active_llms, b_groq)
        ctx2.run(md.set_active_llms, b_or)

        self.assertIs(ctx1.run(md.get_active_llms), b_groq)
        self.assertIs(ctx2.run(md.get_active_llms), b_or)

    def test_build_session_llms_cache_hit_and_invalidation(self):
        md._SESSION_LLM_CACHE.clear()
        s1 = {
            "llm_provider": "Groq",
            "groq_api_key": "gsk_cache_a",
            "groq_model": "llama-3.1-8b-instant",
        }
        b1 = md.build_session_llms(s1)
        b2 = md.build_session_llms(dict(s1))
        self.assertIs(b1, b2)

        b3 = md.build_session_llms({**s1, "groq_model": "llama-3.3-70b-versatile"})
        self.assertIsNot(b1, b3)

    def test_save_api_keys_skips_redundant_pbkdf2_reencryption(self):
        api_key_store._SAVED_KEYS_CACHE.clear()
        with patch("core.api_key_store.encrypt_api_key", wraps=api_key_store.encrypt_api_key) as mock_enc:
            api_key_store.save_api_keys("cache_user", "groq", ["gsk_same_key"])
            self.assertEqual(mock_enc.call_count, 1)

            api_key_store.save_api_keys("cache_user", "groq", ["gsk_same_key"])
            self.assertEqual(mock_enc.call_count, 1)

            api_key_store.save_api_keys("cache_user", "groq", ["gsk_new_key"])
            self.assertEqual(mock_enc.call_count, 2)


if __name__ == "__main__":
    unittest.main()
