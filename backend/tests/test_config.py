"""Tests for TDD-02: QueryParserConfig + Settings integration + fail-closed validation."""
from __future__ import annotations

import importlib as _importlib
import os as _os
import unittest
from unittest import mock


class TestQueryParserConfigDefaults(unittest.TestCase):
    """Verify default values of QueryParserConfig match spec §4.5."""

    @mock.patch.dict(_os.environ, {}, clear=True)
    def test_documented_defaults(self) -> None:
        """When no env vars are set, every field should use its documented default."""
        _importlib.reload(_importlib.import_module("app.config"))
        from app.config import QueryParserConfig as QPC  # noqa: N811  fresh class

        config = QPC()
        # Booleans
        self.assertFalse(config.enabled)
        # Fallback-eligible strings (default to empty)
        self.assertEqual(config.base_url, "")
        self.assertEqual(config.api_key, "")
        self.assertEqual(config.model, "")
        # Numeric configs
        self.assertEqual(config.temperature, 0.0)
        self.assertEqual(config.timeout_seconds, 5.0)
        self.assertEqual(config.hard_filter_threshold, 0.7)
        self.assertEqual(config.multi_query_threshold, 0.5)
        self.assertEqual(config.paraphrase_n, 3)
        self.assertEqual(config.sub_question_max_n, 4)
        self.assertEqual(config.boost_weight_note_type, 0.30)
        self.assertEqual(config.boost_weight_tags, 0.40)
        self.assertEqual(config.boost_weight_date, 0.20)
        self.assertEqual(config.per_query_top_k, 50)
        self.assertEqual(config.cache_capacity, 256)
        self.assertEqual(config.cache_ttl_seconds, 3600)
        # Strings with direct defaults
        self.assertEqual(config.prompt_version, "2026-05-03-v1")

    def test_field_types(self) -> None:
        """Fields should have the correct Python types."""
        from app.config import QueryParserConfig

        config = QueryParserConfig(
            enabled=False, base_url="", api_key="", model="",
        )
        self.assertIsInstance(config.enabled, bool)
        self.assertIsInstance(config.base_url, str)
        self.assertIsInstance(config.api_key, str)
        self.assertIsInstance(config.model, str)
        self.assertIsInstance(config.temperature, float)
        self.assertIsInstance(config.timeout_seconds, float)
        self.assertIsInstance(config.prompt_version, str)
        self.assertIsInstance(config.hard_filter_threshold, float)
        self.assertIsInstance(config.multi_query_threshold, float)
        self.assertIsInstance(config.paraphrase_n, int)
        self.assertIsInstance(config.sub_question_max_n, int)
        self.assertIsInstance(config.boost_weight_note_type, float)
        self.assertIsInstance(config.boost_weight_tags, float)
        self.assertIsInstance(config.boost_weight_date, float)
        self.assertIsInstance(config.per_query_top_k, int)
        self.assertIsInstance(config.cache_capacity, int)
        self.assertIsInstance(config.cache_ttl_seconds, int)

    def test_frozen(self) -> None:
        """QueryParserConfig should be immutable."""
        from app.config import QueryParserConfig

        config = QueryParserConfig(
            enabled=False, base_url="", api_key="", model="",
        )
        with self.assertRaises(AttributeError):
            config.enabled = True  # type: ignore[misc]


class TestQueryParserConfigEnvVars(unittest.TestCase):
    """Test env var parsing via module reload with patched environment.

    Note: only env configurations that produce a *valid* QueryParserConfig
    (enabled=false, or all three of base_url/api_key/model populated) can
    use the reload approach.  Fail-closed scenarios are tested in
    ``TestQueryParserConfigFailClosed`` via direct construction.
    """

    # ------------------------------------------------------------------
    # Helper  (importlib.reload — usable only when the patched env is valid)
    # ------------------------------------------------------------------
    @staticmethod
    def _fresh_qpc():
        """Reload *app.config* and return the freshly-created ``QueryParserConfig``.

        Must be called **inside** a ``@mock.patch.dict(os.environ, …)`` context
        so that module-level ``os.getenv()`` calls pick up the patched env.
        """
        _importlib.reload(_importlib.import_module("app.config"))
        from app.config import QueryParserConfig  # noqa: N811

        return QueryParserConfig

    # ------------------------------------------------------------------
    # Direct env-var parsing
    # ------------------------------------------------------------------
    @mock.patch.dict(_os.environ, {
        "KS_QUERY_PARSER_ENABLED": "true",
        "KS_QUERY_PARSER_BASE_URL": "https://direct.test",
        "KS_QUERY_PARSER_API_KEY": "direct-key",
        "KS_QUERY_PARSER_MODEL": "direct-model",
        "KS_QUERY_PARSER_TEMPERATURE": "0.7",
        "KS_QUERY_PARSER_TIMEOUT_SECONDS": "10.0",
        "KS_QUERY_PARSER_PROMPT_VERSION": "custom-v1",
        "KS_QUERY_PARSER_HARD_FILTER_THRESHOLD": "0.8",
        "KS_QUERY_PARSER_MULTI_QUERY_THRESHOLD": "0.6",
        "KS_QUERY_PARSER_PARAPHRASE_N": "5",
        "KS_QUERY_PARSER_SUB_QUESTION_MAX_N": "6",
        "KS_QUERY_PARSER_BOOST_WEIGHT_NOTE_TYPE": "0.25",
        "KS_QUERY_PARSER_BOOST_WEIGHT_TAGS": "0.35",
        "KS_QUERY_PARSER_BOOST_WEIGHT_DATE": "0.15",
        "KS_QUERY_PARSER_PER_QUERY_TOP_K": "100",
        "KS_QUERY_PARSER_CACHE_CAPACITY": "512",
        "KS_QUERY_PARSER_CACHE_TTL_SECONDS": "7200",
    }, clear=True)
    def test_direct_env_vars(self) -> None:
        """Every ``KS_QUERY_PARSER_*`` env var is reflected in the config."""
        QPC = self._fresh_qpc()
        config = QPC()
        self.assertTrue(config.enabled)
        self.assertEqual(config.base_url, "https://direct.test")
        self.assertEqual(config.api_key, "direct-key")
        self.assertEqual(config.model, "direct-model")
        self.assertEqual(config.temperature, 0.7)
        self.assertEqual(config.timeout_seconds, 10.0)
        self.assertEqual(config.prompt_version, "custom-v1")
        self.assertEqual(config.hard_filter_threshold, 0.8)
        self.assertEqual(config.multi_query_threshold, 0.6)
        self.assertEqual(config.paraphrase_n, 5)
        self.assertEqual(config.sub_question_max_n, 6)
        self.assertEqual(config.boost_weight_note_type, 0.25)
        self.assertEqual(config.boost_weight_tags, 0.35)
        self.assertEqual(config.boost_weight_date, 0.15)
        self.assertEqual(config.per_query_top_k, 100)
        self.assertEqual(config.cache_capacity, 512)
        self.assertEqual(config.cache_ttl_seconds, 7200)

    # ------------------------------------------------------------------
    # Fallback chain
    # ------------------------------------------------------------------
    @mock.patch.dict(_os.environ, {
        "KS_CLOUD_BASE_URL": "https://cloud.test",
        "KS_CLOUD_API_KEY": "cloud-key",
        "KS_CLOUD_CHAT_MODEL": "cloud-model",
        "KS_QUERY_PARSER_ENABLED": "false",  # avoid fail-closed
    }, clear=True)
    def test_fallback_chain(self) -> None:
        """``KS_CLOUD_*`` vars are used when the corresponding ``KS_QUERY_PARSER_*``
        var is absent."""
        QPC = self._fresh_qpc()
        config = QPC()
        self.assertEqual(config.base_url, "https://cloud.test")
        self.assertEqual(config.api_key, "cloud-key")
        self.assertEqual(config.model, "cloud-model")

    @mock.patch.dict(_os.environ, {
        "KS_QUERY_PARSER_ENABLED": "true",
        "KS_CLOUD_BASE_URL": "https://cloud.test",
        "KS_CLOUD_API_KEY": "cloud-key",
        "KS_CLOUD_CHAT_MODEL": "cloud-model",
    }, clear=True)
    def test_enabled_succeeds_with_cloud_fallback(self) -> None:
        """``enabled=true`` passes validation when fallback fills all three."""
        QPC = self._fresh_qpc()
        config = QPC()
        self.assertTrue(config.enabled)
        self.assertEqual(config.base_url, "https://cloud.test")

    # ------------------------------------------------------------------
    # Disabled (safe) config
    # ------------------------------------------------------------------
    @mock.patch.dict(_os.environ, {
        "KS_QUERY_PARSER_ENABLED": "false",
    }, clear=True)
    def test_disabled_with_empty_env(self) -> None:
        """``enabled=false`` + nothing set → no error, fields are empty string."""
        QPC = self._fresh_qpc()
        config = QPC()
        self.assertFalse(config.enabled)
        self.assertEqual(config.base_url, "")
        self.assertEqual(config.api_key, "")
        self.assertEqual(config.model, "")

    # ------------------------------------------------------------------
    # Temperature / timeout do NOT fallback
    # ------------------------------------------------------------------
    @mock.patch.dict(_os.environ, {
        "KS_QUERY_PARSER_ENABLED": "false",
        "KS_CLOUD_BASE_URL": "https://cloud.test",
        "KS_CLOUD_API_KEY": "cloud-key",
        "KS_CLOUD_CHAT_MODEL": "cloud-model",
        # Intentionally NOT setting KS_QUERY_PARSER_TEMPERATURE or
        # KS_QUERY_PARSER_TIMEOUT_SECONDS
    }, clear=True)
    def test_temperature_timeout_no_fallback(self) -> None:
        """Temperature and timeout use hard-coded defaults, NOT cloud fallback."""
        QPC = self._fresh_qpc()
        config = QPC()
        self.assertEqual(config.temperature, 0.0)
        self.assertEqual(config.timeout_seconds, 5.0)


class TestQueryParserConfigFailClosed(unittest.TestCase):
    """Test fail-closed validation via direct construction.

    We cannot use ``importlib.reload`` for these because the ``Settings``
    class would try to instantiate a ``QueryParserConfig()`` as its field
    default and crash.
    """

    def test_fail_closed_missing_base_url(self) -> None:
        """``enabled=true`` + missing ``base_url`` → ``RuntimeError``."""
        from app.config import QueryParserConfig

        with self.assertRaises(RuntimeError):
            QueryParserConfig(enabled=True, base_url="", api_key="key", model="model")

    def test_fail_closed_missing_api_key(self) -> None:
        """``enabled=true`` + missing ``api_key`` → ``RuntimeError``."""
        from app.config import QueryParserConfig

        with self.assertRaises(RuntimeError):
            QueryParserConfig(
                enabled=True, base_url="https://url", api_key="", model="model"
            )

    def test_fail_closed_missing_model(self) -> None:
        """``enabled=true`` + missing ``model`` → ``RuntimeError``."""
        from app.config import QueryParserConfig

        with self.assertRaises(RuntimeError):
            QueryParserConfig(
                enabled=True, base_url="https://url", api_key="key", model=""
            )

    def test_enabled_with_all_fields_present(self) -> None:
        """``enabled=true`` + all three fields present → no error."""
        from app.config import QueryParserConfig

        config = QueryParserConfig(
            enabled=True, base_url="https://url", api_key="key", model="model"
        )
        self.assertTrue(config.enabled)

    def test_disabled_with_incomplete_config(self) -> None:
        """``enabled=false`` + incomplete config → no error."""
        from app.config import QueryParserConfig

        config = QueryParserConfig(enabled=False, base_url="", api_key="", model="")
        self.assertFalse(config.enabled)


class TestSettingsIntegration(unittest.TestCase):
    """Verify ``Settings`` dataclass includes the ``query_parser`` field."""

    def test_settings_has_query_parser(self) -> None:
        """The ``Settings`` dataclass defines a ``query_parser`` field."""
        from app.config import Settings

        self.assertIn("query_parser", Settings.__dataclass_fields__)

    def test_settings_query_parser_type(self) -> None:
        """``Settings().query_parser`` is a ``QueryParserConfig`` instance."""
        from app.config import QueryParserConfig, Settings

        settings = Settings()
        self.assertIsInstance(settings.query_parser, QueryParserConfig)

    def test_get_settings_has_query_parser(self) -> None:
        """``get_settings()`` returns settings that include query parser config."""
        from app.config import QueryParserConfig, get_settings

        settings = get_settings()
        self.assertIn("query_parser", settings.__dataclass_fields__)
        self.assertIsInstance(settings.query_parser, QueryParserConfig)
