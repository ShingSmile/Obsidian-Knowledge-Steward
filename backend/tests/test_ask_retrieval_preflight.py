from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.benchmark.ask_retrieval_preflight import (
    _assert_vector_index_populated,
    check_rerank_provider_preflight,
    preflight_query_parser,
    QueryParserPreflightError,
    run_local_retrieval_preflight,
)
from app.config import QueryParserConfig, Settings, get_settings
from app.indexing.ingest import ingest_vault
from app.retrieval.embeddings import EmbeddingBatchResult


class AskRetrievalPreflightTests(unittest.TestCase):
    def test_run_local_retrieval_preflight_reports_provider_not_configured(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            db_path = temp_root / "knowledge_steward.sqlite3"
            settings = replace(
                get_settings(),
                index_db_path=db_path,
                cloud_base_url="",
                cloud_embedding_model="",
                local_base_url="",
                local_embedding_model="",
            )

            result = run_local_retrieval_preflight(settings=settings)

        self.assertEqual(result.status, "provider_not_configured")
        self.assertIsNone(result.provider_name)
        self.assertIsNone(result.model_name)
        self.assertIn("KS_LOCAL_BASE_URL", result.message)
        self.assertIn("KS_LOCAL_EMBEDDING_MODEL", result.message)

    def test_run_local_retrieval_preflight_reports_provider_probe_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime_settings, db_path = _build_fixture_database(Path(temp_dir))

            with patch(
                "app.benchmark.ask_retrieval_preflight.embed_texts",
                return_value=EmbeddingBatchResult(
                    embeddings=[],
                    provider_key="local",
                    provider_name=runtime_settings.local_provider_name,
                    model_name=runtime_settings.local_embedding_model,
                    disabled=True,
                    disabled_reason="all_embedding_providers_failed",
                ),
            ):
                result = run_local_retrieval_preflight(
                    settings=runtime_settings,
                    db_path=db_path,
                )

        self.assertEqual(result.status, "provider_unreachable_or_model_unavailable")
        self.assertEqual(result.provider_key, "local")
        self.assertEqual(result.provider_name, runtime_settings.local_provider_name)
        self.assertEqual(result.model_name, runtime_settings.local_embedding_model)
        self.assertIn(
            f"{runtime_settings.local_provider_name}/{runtime_settings.local_embedding_model}",
            result.message,
        )

    def test_run_local_retrieval_preflight_reports_partial_vector_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime_settings, db_path = _build_fixture_database(Path(temp_dir))
            _insert_local_embeddings(db_path=db_path, limit=1)

            with patch(
                "app.benchmark.ask_retrieval_preflight.embed_texts",
                return_value=EmbeddingBatchResult(
                    embeddings=[[1.0, 0.0]],
                    provider_key="local",
                    provider_name=runtime_settings.local_provider_name,
                    model_name=runtime_settings.local_embedding_model,
                ),
            ):
                result = run_local_retrieval_preflight(
                    settings=runtime_settings,
                )

        self.assertEqual(result.status, "vector_index_not_ready")
        self.assertEqual(result.provider_key, "local")
        self.assertEqual(result.provider_name, runtime_settings.local_provider_name)
        self.assertEqual(result.model_name, runtime_settings.local_embedding_model)
        self.assertIn(
            f"{runtime_settings.local_provider_name}/{runtime_settings.local_embedding_model}",
            result.message,
        )
        self.assertIn("Run ingest", result.message)

    def test_run_local_retrieval_preflight_reports_ok_with_full_vector_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime_settings, db_path = _build_fixture_database(Path(temp_dir))
            _insert_local_embeddings(db_path=db_path)

            with patch(
                "app.benchmark.ask_retrieval_preflight.embed_texts",
                return_value=EmbeddingBatchResult(
                    embeddings=[[1.0, 0.0]],
                    provider_key="local",
                    provider_name=runtime_settings.local_provider_name,
                    model_name=runtime_settings.local_embedding_model,
                ),
            ):
                result = run_local_retrieval_preflight(
                    settings=runtime_settings,
                    db_path=db_path,
                )

        self.assertEqual(result.status, "ok")
        self.assertEqual(result.provider_key, "local")
        self.assertEqual(result.provider_name, runtime_settings.local_provider_name)
        self.assertEqual(result.model_name, runtime_settings.local_embedding_model)
        self.assertIn(
            f"{runtime_settings.local_provider_name}/{runtime_settings.local_embedding_model}",
            result.message,
        )


def _build_fixture_database(temp_root: Path) -> tuple[Settings, Path]:
    vault_path = temp_root / "vault"
    vault_path.mkdir()
    db_path = temp_root / "knowledge_steward.sqlite3"
    (vault_path / "Alpha.md").write_text(
        "# Alpha\n\nbody\n\n## Detail\n\nmore detail\n",
        encoding="utf-8",
    )
    runtime_settings = replace(
        get_settings(),
        sample_vault_dir=vault_path,
        index_db_path=db_path,
        cloud_base_url="",
        cloud_embedding_model="",
        local_base_url="http://127.0.0.1:11434",
        local_embedding_model="nomic-embed-text",
    )
    ingest_settings = replace(
        runtime_settings,
        local_base_url="",
        local_embedding_model="",
    )
    ingest_vault(
        vault_path=vault_path,
        db_path=db_path,
        settings=ingest_settings,
    )
    return runtime_settings, db_path


def _insert_local_embeddings(*, db_path: Path, limit: int | None = None) -> None:
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            """
            SELECT chunk_id, note_id, content_hash
            FROM chunk
            ORDER BY ordinal ASC;
            """
        ).fetchall()
        selected_rows = rows if limit is None else rows[:limit]
        for row in selected_rows:
            connection.execute(
                """
                INSERT INTO chunk_embedding (
                    chunk_id,
                    note_id,
                    provider_key,
                    provider_name,
                    model_name,
                    embedding_dim,
                    vector_norm,
                    embedding_json,
                    content_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    row["chunk_id"],
                    row["note_id"],
                    "local",
                    "ollama",
                    "nomic-embed-text",
                    2,
                    1.0,
                    "[1.0, 0.0]",
                    row["content_hash"],
                ),
            )
        connection.commit()
    finally:
        connection.close()


class QueryParserPreflightTests(unittest.TestCase):
    def test_preflight_query_parser_raises_when_config_incomplete(self) -> None:
        settings = replace(
            get_settings(),
            query_parser=replace(  # type: ignore[misc]
                get_settings().query_parser,
                base_url="",
                api_key="",
                model="",
            ),
        )

        with self.assertRaises(QueryParserPreflightError) as ctx:
            preflight_query_parser(settings)

        self.assertIn("base_url, api_key, or model", str(ctx.exception))

    def test_preflight_query_parser_raises_when_provider_probe_fails(self) -> None:
        settings = replace(
            get_settings(),
            query_parser=QueryParserConfig(
                base_url="https://api.example.com",
                api_key="test-key",
                model="test-model",
            ),
        )

        with patch(
            "app.benchmark.ask_retrieval_preflight.OpenAICompatibleQueryParserProvider",
        ) as mocked_provider_cls:
            mocked_provider = Mock()
            mocked_provider.probe.return_value = False
            mocked_provider_cls.return_value = mocked_provider

            with self.assertRaises(QueryParserPreflightError) as ctx:
                preflight_query_parser(settings)

        self.assertIn("probe returned False", str(ctx.exception))
        mocked_provider_cls.assert_called_once()
        _, provider_kwargs = mocked_provider_cls.call_args
        self.assertEqual(provider_kwargs["base_url"], "https://api.example.com")
        self.assertEqual(provider_kwargs["api_key"], "test-key")
        self.assertEqual(provider_kwargs["model"], "test-model")

    def test_preflight_query_parser_passes_when_probe_succeeds(self) -> None:
        settings = replace(
            get_settings(),
            query_parser=QueryParserConfig(
                base_url="https://api.example.com",
                api_key="test-key",
                model="test-model",
            ),
        )

        with patch(
            "app.benchmark.ask_retrieval_preflight.OpenAICompatibleQueryParserProvider",
        ) as mocked_provider_cls:
            mocked_provider = Mock()
            mocked_provider.probe.return_value = True
            mocked_provider_cls.return_value = mocked_provider

            # Should not raise
            preflight_query_parser(settings)
            mocked_provider.probe.assert_called_once_with()

class AskRetrievalPreflightVectorIndexTests(unittest.TestCase):
    """TDD-09: _assert_vector_index_populated for v1 (chunk_embedding) and v2 (chunk_embedding_v2)."""

    def test_vector_index_populated_v1_ok_when_chunk_embedding_has_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime_settings, db_path = _build_fixture_database(Path(temp_dir))
            _insert_local_embeddings(db_path=db_path)
            connection = sqlite3.connect(db_path)

            try:
                result = _assert_vector_index_populated(
                    connection=connection, chunking_strategy="v1_heading"
                )
            finally:
                connection.close()

        self.assertEqual(result.status, "ok")
        self.assertIsNone(result.provider_key)

    def test_vector_index_populated_v1_fails_when_chunk_embedding_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime_settings, db_path = _build_fixture_database(Path(temp_dir))
            connection = sqlite3.connect(db_path)

            try:
                result = _assert_vector_index_populated(
                    connection=connection, chunking_strategy="v1_heading"
                )
            finally:
                connection.close()

        self.assertEqual(result.status, "vector_index_not_populated")
        self.assertIn("chunk_embedding", result.message)
        self.assertIn("rebuild", result.message.lower())
        self.assertIn("--rebuild", result.message)

    def test_vector_index_populated_v2_ok_when_chunk_embedding_v2_has_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "knowledge_steward.sqlite3"
            connection = sqlite3.connect(db_path)
            connection.execute("PRAGMA journal_mode=WAL;")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS chunk_v2 (
                    chunk_id TEXT PRIMARY KEY,
                    section_id TEXT,
                    note_id TEXT,
                    heading_path TEXT,
                    chunk_ordinal INTEGER
                );
                CREATE TABLE IF NOT EXISTS chunk_embedding_v2 (
                    chunk_id TEXT PRIMARY KEY,
                    note_id TEXT,
                    provider_key TEXT,
                    provider_name TEXT,
                    model_name TEXT,
                    embedding_dim INTEGER,
                    vector_norm REAL,
                    embedding_json TEXT
                );
            """)
            connection.execute(
                "INSERT INTO chunk_v2 (chunk_id, section_id, note_id, heading_path, chunk_ordinal) "
                "VALUES (?, ?, ?, ?, ?)",
                ("v2-chunk-1", "section-1", "note-1", "Heading", 1),
            )
            connection.execute(
                "INSERT INTO chunk_embedding_v2 (chunk_id, note_id, provider_key, provider_name, "
                "model_name, embedding_dim, vector_norm, embedding_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("v2-chunk-1", "note-1", "local", "ollama", "nomic-embed-text", 2, 1.0, "[1.0, 0.0]"),
            )
            connection.commit()

            try:
                result = _assert_vector_index_populated(
                    connection=connection, chunking_strategy="v2_section_chunk"
                )
            finally:
                connection.close()

        self.assertEqual(result.status, "ok")

    def test_vector_index_populated_v2_fails_when_chunk_embedding_v2_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "knowledge_steward.sqlite3"
            connection = sqlite3.connect(db_path)
            connection.execute("PRAGMA journal_mode=WAL;")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS chunk_embedding_v2 (
                    chunk_id TEXT PRIMARY KEY,
                    note_id TEXT,
                    provider_key TEXT,
                    provider_name TEXT,
                    model_name TEXT,
                    embedding_dim INTEGER,
                    vector_norm REAL,
                    embedding_json TEXT
                );
            """)
            connection.commit()

            try:
                result = _assert_vector_index_populated(
                    connection=connection, chunking_strategy="v2_section_chunk"
                )
            finally:
                connection.close()

        self.assertEqual(result.status, "vector_index_not_populated")
        self.assertIn("chunk_embedding_v2", result.message)
        self.assertIn("rebuild", result.message.lower())
        self.assertIn("--rebuild", result.message)

    def test_vector_index_populated_invalid_strategy_errors(self) -> None:
        connection = Mock()
        with self.assertRaises(ValueError):
            _assert_vector_index_populated(
                connection=connection, chunking_strategy="invalid_strategy"
            )


class AskRetrievalPreflightRerankProbeTests(unittest.TestCase):
    """TDD-09: rerank provider probe preflight."""

    def test_rerank_probe_passes_when_provider_probe_returns_true(self) -> None:
        with patch(
            "app.benchmark.ask_retrieval_preflight.HuggingFaceRerankProvider",
        ) as mock_provider_cls:
            mock_provider = Mock()
            mock_provider.probe.return_value = True
            mock_provider_cls.return_value = mock_provider

            result = check_rerank_provider_preflight()

        self.assertEqual(result.status, "ok")
        self.assertIn("rerank", result.message.lower())
        mock_provider.probe.assert_called_once()

    def test_rerank_probe_fails_when_provider_probe_returns_false(self) -> None:
        with patch(
            "app.benchmark.ask_retrieval_preflight.HuggingFaceRerankProvider",
        ) as mock_provider_cls:
            mock_provider = Mock()
            mock_provider.probe.return_value = False
            mock_provider_cls.return_value = mock_provider

            result = check_rerank_provider_preflight()

        self.assertEqual(result.status, "rerank_provider_unavailable")
        self.assertIn("FlagEmbedding", result.message)
        mock_provider.probe.assert_called_once()


if __name__ == "__main__":
    unittest.main()
