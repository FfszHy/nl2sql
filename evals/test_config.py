import os
import unittest
from pathlib import Path
from unittest.mock import patch

from dotenv import dotenv_values
from pydantic import ValidationError

from app.core.config import MigrationSettings, Settings


BASE = {
    "metadata_dsn": "postgresql://unused", "business_dsn": "postgresql://unused", "checkpoint_dsn": "postgresql://unused",
    "oidc_issuer": "https://sso.example.test", "oidc_jwks_url": "https://sso.example.test/jwks",
    "oidc_audience": "analytics", "data_key": "fixture",
}


class ProviderSettingsTests(unittest.TestCase):
    def test_setup_template_lists_required_settings_with_empty_values(self):
        path = Path(__file__).resolve().parents[1] / ".env.example"
        self.assertTrue(path.is_file())
        template = dotenv_values(path, interpolate=False)
        prefix = Settings.model_config["env_prefix"]
        required = {prefix + field.upper() for field, info in Settings.model_fields.items() if info.is_required()}
        self.assertLessEqual(required, template.keys())
        self.assertTrue(all(value == "" for value in template.values()))

    def test_database_migration_settings_do_not_require_model_or_identity_provider(self):
        environment = {
            "EDA_METADATA_DSN": "postgresql://metadata@example.test/catalog",
            "EDA_CHECKPOINT_DSN": "postgresql://checkpoint@example.test/state",
            "EDA_CHECKPOINT_MIGRATION_DSN": "postgresql://owner@example.test/state",
        }
        with patch.dict(os.environ, environment, clear=True):
            config = MigrationSettings(_env_file=None)
        self.assertEqual(config.checkpoint_dsn.get_secret_value(), environment["EDA_CHECKPOINT_DSN"])
        self.assertEqual(config.checkpoint_migration_dsn.get_secret_value(), environment["EDA_CHECKPOINT_MIGRATION_DSN"])
        self.assertIsNone(config.migration_dsn)

    def test_chat_provider_is_required_without_vendor_defaults(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(ValidationError) as error:
            Settings(_env_file=None, **BASE)
        self.assertEqual({item["loc"] for item in error.exception.errors()}, {
            ("chat_base_url",), ("chat_model",), ("chat_api_key",),
        })

    def test_chat_provider_can_run_with_lexical_search_only(self):
        environment = {
            "EDA_CHAT_BASE_URL": "https://chat.ecnu.edu.cn/open/api/v1/", "EDA_CHAT_MODEL": "ecnu-max",
            "EDA_CHAT_API_KEY": "fixture-chat", "EDA_EMBEDDING_API_KEY": "", "EDA_EMBEDDING_MODEL": "",
        }
        with patch.dict(os.environ, environment, clear=True):
            settings = Settings(_env_file=None, **BASE)
        self.assertEqual(settings.chat_base_url, "https://chat.ecnu.edu.cn/open/api/v1")
        self.assertEqual(settings.chat_model, "ecnu-max")
        self.assertIsNone(settings.chat_max_tokens)
        self.assertIsNone(settings.chat_temperature)
        self.assertEqual(settings.chat_read_timeout_seconds, 35)
        self.assertFalse(settings.has_embeddings)

    def test_embedding_configuration_is_independent_and_requires_a_complete_triplet(self):
        chat = {"chat_base_url": "https://chat.example.test/v1", "chat_model": "chat-model", "chat_api_key": "chat-fixture"}
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValidationError, "Configure EDA_EMBEDDING_BASE_URL"):
                Settings(_env_file=None, **BASE, **chat, embedding_base_url="https://vectors.example.test/v1")
            settings = Settings(
                _env_file=None, **BASE, **chat, embedding_base_url="https://vectors.example.test/v1",
                embedding_model="vectors-model", embedding_api_key="vectors-fixture", embedding_batch_size=4,
            )
        self.assertTrue(settings.has_embeddings)
        self.assertEqual(settings.embedding_batch_size, 4)
        self.assertFalse(settings.embedding_request_dimensions)

    def test_thinking_and_effort_are_configured_independently_of_provider_name(self):
        environment = {
            "EDA_CHAT_BASE_URL": "https://model.example.test/v1", "EDA_CHAT_MODEL": "reasoning-fixture",
            "EDA_CHAT_API_KEY": "fixture", "EDA_CHAT_THINKING": "enabled", "EDA_CHAT_REASONING_EFFORT": "high",
            "EDA_CHAT_READ_TIMEOUT_SECONDS": "90",
        }
        with patch.dict(os.environ, environment, clear=True):
            settings = Settings(_env_file=None, **BASE)
            self.assertEqual((settings.chat_thinking, settings.chat_reasoning_effort), ("enabled", "high"))
            self.assertEqual(settings.chat_read_timeout_seconds, 90)
            with self.assertRaisesRegex(ValidationError, "Remove EDA_CHAT_REASONING_EFFORT"):
                Settings(_env_file=None, **BASE, chat_thinking="disabled")
