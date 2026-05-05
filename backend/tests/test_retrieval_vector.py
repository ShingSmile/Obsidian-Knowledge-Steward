from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch, sentinel

from app.config import get_settings
from app.indexing.ingest import ingest_vault
from app.retrieval.embeddings import EmbeddingBatchResult, EmbeddingProviderTarget
from app.retrieval.query_parser import HardFilters, DateFilter, TagFilter
from app.retrieval.sqlite_vector import search_chunk_vectors, search_chunk_vectors_in_db


class SqliteVectorRetrievalTests(unittest.TestCase):
    def test_search_chunk_vectors_forwards_explicit_provider_targets(self) -> None:
        connection = Mock()
        connection.execute.return_value.fetchone.return_value = [0]
        settings = get_settings()
        target = EmbeddingProviderTarget(
            provider_key="local",
            provider_name="ollama",
            base_url="http://127.0.0.1:11434",
            model_name="nomic-embed-text",
        )

        with patch(
            "app.retrieval.sqlite_vector.embed_texts",
            return_value=EmbeddingBatchResult(
                embeddings=[[1.0, 0.0]],
                provider_key="local",
                provider_name="ollama",
                model_name="nomic-embed-text",
            ),
        ) as mocked_embed:
            with patch(
                "app.retrieval.sqlite_vector._count_matching_embeddings",
                return_value=1,
            ):
                with patch(
                    "app.retrieval.sqlite_vector._query_vector_candidates",
                    return_value=[],
                ):
                    response = search_chunk_vectors(
                        connection=connection,
                        query="alpha question",
                        settings=settings,
                        provider_targets=[target],
                    )

        self.assertFalse(response.disabled)
        self.assertEqual(response.candidates, [])
        self.assertEqual(mocked_embed.call_args.kwargs["provider_targets"], [target])
        self.assertIsNone(mocked_embed.call_args.kwargs["provider_preference"])

    def test_search_chunk_vectors_returns_standard_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            vault_path.mkdir()
            db_path = temp_root / "knowledge_steward.sqlite3"
            settings = replace(
                get_settings(),
                cloud_base_url="https://example.com",
                cloud_embedding_model="text-embedding-test",
                local_embedding_model="",
            )

            alpha_path = vault_path / "Alpha.md"
            beta_path = vault_path / "Beta.md"
            alpha_path.write_text("# Alpha\n\nalpha vector topic\n", encoding="utf-8")
            beta_path.write_text("# Beta\n\nbeta vector topic\n", encoding="utf-8")

            with patch(
                "app.indexing.ingest.embed_texts",
                side_effect=lambda texts, **_: EmbeddingBatchResult(
                    embeddings=[
                        [1.0, 0.0] if "alpha" in text else [0.0, 1.0]
                        for text in texts
                    ],
                    provider_key="cloud",
                    provider_name=settings.cloud_provider_name,
                    model_name=settings.cloud_embedding_model,
                ),
            ):
                ingest_vault(vault_path=vault_path, db_path=db_path, settings=settings)

            with patch(
                "app.retrieval.sqlite_vector.embed_texts",
                return_value=EmbeddingBatchResult(
                    embeddings=[[1.0, 0.0]],
                    provider_key="cloud",
                    provider_name=settings.cloud_provider_name,
                    model_name=settings.cloud_embedding_model,
                ),
            ):
                response = search_chunk_vectors_in_db(
                    db_path,
                    "alpha question",
                    settings=settings,
                    limit=2,
                )

            self.assertFalse(response.disabled)
            self.assertFalse(response.fallback_used)
            self.assertEqual(response.provider_name, settings.cloud_provider_name)
            self.assertEqual(response.model_name, settings.cloud_embedding_model)
            self.assertGreaterEqual(len(response.candidates), 1)
            self.assertEqual(response.candidates[0].retrieval_source, "sqlite_vector")
            self.assertEqual(Path(response.candidates[0].path).name, "Alpha.md")
            self.assertGreater(response.candidates[0].score, 0)
            self.assertTrue(response.candidates[0].snippet)

    def test_search_chunk_vectors_disables_when_provider_is_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            vault_path.mkdir()
            db_path = temp_root / "knowledge_steward.sqlite3"

            (vault_path / "Alpha.md").write_text("# Alpha\n\nalpha vector topic\n", encoding="utf-8")
            ingest_vault(vault_path=vault_path, db_path=db_path)
            settings = replace(
                get_settings(),
                cloud_base_url="",
                cloud_embedding_model="",
                local_embedding_model="",
            )

            response = search_chunk_vectors_in_db(
                db_path,
                "alpha question",
                settings=settings,
                limit=2,
            )

            self.assertTrue(response.disabled)
            self.assertEqual(response.disabled_reason, "no_available_embedding_provider")
            self.assertEqual(response.candidates, [])

    def test_search_chunk_vectors_disables_when_vector_index_is_not_ready(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            vault_path.mkdir()
            db_path = temp_root / "knowledge_steward.sqlite3"

            (vault_path / "Alpha.md").write_text("# Alpha\n\nalpha vector topic\n", encoding="utf-8")
            ingest_vault(vault_path=vault_path, db_path=db_path)
            settings = replace(
                get_settings(),
                cloud_base_url="https://example.com",
                cloud_embedding_model="text-embedding-test",
                local_embedding_model="",
            )

            with patch(
                "app.retrieval.sqlite_vector.embed_texts",
                return_value=EmbeddingBatchResult(
                    embeddings=[[1.0, 0.0]],
                    provider_key="cloud",
                    provider_name=settings.cloud_provider_name,
                    model_name=settings.cloud_embedding_model,
                ),
            ):
                response = search_chunk_vectors_in_db(
                    db_path,
                    "alpha question",
                    settings=settings,
                    limit=2,
                )

            self.assertTrue(response.disabled)
            self.assertEqual(response.disabled_reason, "vector_index_not_ready")
            self.assertEqual(response.candidates, [])


class SqliteVectorRetrievalHardFilterTests(unittest.TestCase):
    """Tests for the hard_filters parameter on v1 vector retrieval."""

    def _make_settings(self, temp_root: Path) -> object:
        """Helper: create settings with cloud embedding configured."""
        return replace(
            get_settings(),
            cloud_base_url="https://example.com",
            cloud_embedding_model="text-embedding-test",
            local_embedding_model="",
        )

    def test_hard_filters_none_sql_identical_to_no_hard_filters(self) -> None:
        """Verify that hard_filters=None returns exactly the same results as not passing hard_filters."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            vault_path.mkdir()
            db_path = temp_root / "knowledge_steward.sqlite3"
            settings = self._make_settings(temp_root)

            (vault_path / "Alpha.md").write_text("# Alpha\n\nalpha vector topic\n", encoding="utf-8")
            (vault_path / "Beta.md").write_text("# Beta\n\nbeta vector topic\n", encoding="utf-8")

            def _embed(texts, **kw):
                return EmbeddingBatchResult(
                    embeddings=[[1.0, 0.0]] * len(texts),
                    provider_key="cloud",
                    provider_name=settings.cloud_provider_name,
                    model_name=settings.cloud_embedding_model,
                )
            with patch(
                "app.indexing.ingest.embed_texts",
                side_effect=_embed,
            ):
                ingest_vault(vault_path=vault_path, db_path=db_path, settings=settings)

            with patch(
                "app.retrieval.sqlite_vector.embed_texts",
                return_value=EmbeddingBatchResult(
                    embeddings=[[1.0, 0.0]],
                    provider_key="cloud",
                    provider_name=settings.cloud_provider_name,
                    model_name=settings.cloud_embedding_model,
                ),
            ):
                response_without = search_chunk_vectors_in_db(
                    db_path,
                    "alpha question",
                    settings=settings,
                    limit=5,
                )
                response_with_none = search_chunk_vectors_in_db(
                    db_path,
                    "alpha question",
                    settings=settings,
                    limit=5,
                    hard_filters=None,
                )

            self.assertEqual(len(response_without.candidates), len(response_with_none.candidates))

    def test_hard_filter_date_returns_correct_subset(self) -> None:
        """Verify that date hard filter returns only daily notes within the date range."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            (vault_path / "Daily").mkdir(parents=True)
            db_path = temp_root / "knowledge_steward.sqlite3"
            settings = self._make_settings(temp_root)

            daily_content = (
                "# 一、工作任务\n\n- [ ] Task\n\n# 四、今日总结\n\nSummary.\n"
            )
            (vault_path / "Daily" / "2026-03-14.md").write_text(
                "# 2026-03-14\n\n" + daily_content,
                encoding="utf-8",
            )
            (vault_path / "Daily" / "2026-04-01.md").write_text(
                "# 2026-04-01\n\n" + daily_content,
                encoding="utf-8",
            )
            (vault_path / "Daily" / "2026-05-01.md").write_text(
                "# 2026-05-01\n\n" + daily_content,
                encoding="utf-8",
            )

            def _embed(texts, **kw):
                return EmbeddingBatchResult(
                    embeddings=[[1.0, 0.0]] * len(texts),
                    provider_key="cloud",
                    provider_name=settings.cloud_provider_name,
                    model_name=settings.cloud_embedding_model,
                )
            with patch(
                "app.indexing.ingest.embed_texts",
                side_effect=_embed,
            ):
                ingest_vault(vault_path=vault_path, db_path=db_path, settings=settings)

            with patch(
                "app.retrieval.sqlite_vector.embed_texts",
                return_value=EmbeddingBatchResult(
                    embeddings=[[1.0, 0.0]],
                    provider_key="cloud",
                    provider_name=settings.cloud_provider_name,
                    model_name=settings.cloud_embedding_model,
                ),
            ):
                hard_filters = HardFilters(
                    date=DateFilter(**{"from": "2026-04-01"}),
                )
                response = search_chunk_vectors_in_db(
                    db_path,
                    "some question",
                    settings=settings,
                    limit=10,
                    hard_filters=hard_filters,
                )

            self.assertFalse(response.disabled)
            self.assertFalse(response.fallback_used)
            self.assertGreaterEqual(len(response.candidates), 1)
            for candidate in response.candidates:
                self.assertIsNotNone(candidate.daily_note_date)
                self.assertGreaterEqual(candidate.daily_note_date, "2026-04-01")

    def test_hard_filter_note_type_returns_correct_subset(self) -> None:
        """Verify that note_type hard filter returns only notes of that type."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            (vault_path / "Daily").mkdir(parents=True)
            (vault_path / "Notes").mkdir(parents=True)
            db_path = temp_root / "knowledge_steward.sqlite3"
            settings = self._make_settings(temp_root)

            daily_content = (
                "# 一、工作任务\n\n- [ ] Task\n\n# 四、今日总结\n\nSummary.\n"
            )
            (vault_path / "Daily" / "2026-03-14.md").write_text(
                "# 2026-03-14\n\n" + daily_content,
                encoding="utf-8",
            )
            (vault_path / "Notes" / "Generic.md").write_text(
                "# Generic\n\nGeneric note content.\n",
                encoding="utf-8",
            )

            def _embed(texts, **kw):
                return EmbeddingBatchResult(
                    embeddings=[[1.0, 0.0]] * len(texts),
                    provider_key="cloud",
                    provider_name=settings.cloud_provider_name,
                    model_name=settings.cloud_embedding_model,
                )
            with patch(
                "app.indexing.ingest.embed_texts",
                side_effect=_embed,
            ):
                ingest_vault(vault_path=vault_path, db_path=db_path, settings=settings)

            with patch(
                "app.retrieval.sqlite_vector.embed_texts",
                return_value=EmbeddingBatchResult(
                    embeddings=[[1.0, 0.0]],
                    provider_key="cloud",
                    provider_name=settings.cloud_provider_name,
                    model_name=settings.cloud_embedding_model,
                ),
            ):
                hard_filters = HardFilters(
                    note_type=["daily_note"],
                )
                response = search_chunk_vectors_in_db(
                    db_path,
                    "some question",
                    settings=settings,
                    limit=5,
                    hard_filters=hard_filters,
                )

            self.assertFalse(response.disabled)
            self.assertGreaterEqual(len(response.candidates), 1)
            for candidate in response.candidates:
                self.assertEqual(candidate.note_type, "daily_note")

    def test_hard_filter_tags_all_match_mode(self) -> None:
        """Verify that tags hard filter with match_mode='all' returns only notes with all specified tags."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            vault_path.mkdir()
            db_path = temp_root / "knowledge_steward.sqlite3"
            settings = self._make_settings(temp_root)

            (vault_path / "NoteA.md").write_text("# NoteA\n\nNoteA content\n", encoding="utf-8")
            (vault_path / "NoteB.md").write_text("# NoteB\n\nNoteB content\n", encoding="utf-8")

            def _embed(texts, **kw):
                return EmbeddingBatchResult(
                    embeddings=[[1.0, 0.0]] * len(texts),
                    provider_key="cloud",
                    provider_name=settings.cloud_provider_name,
                    model_name=settings.cloud_embedding_model,
                )
            with patch(
                "app.indexing.ingest.embed_texts",
                side_effect=_embed,
            ):
                ingest_vault(vault_path=vault_path, db_path=db_path, settings=settings)

            # Directly set tags_json
            from app.indexing.store import connect_sqlite
            conn = connect_sqlite(db_path)
            conn.execute("UPDATE note SET tags_json = ? WHERE path = ?",
                         (json.dumps(["tag1", "tag2"]), "NoteA.md"))
            conn.execute("UPDATE note SET tags_json = ? WHERE path = ?",
                         (json.dumps(["tag1"]), "NoteB.md"))
            conn.commit()
            conn.close()

            with patch(
                "app.retrieval.sqlite_vector.embed_texts",
                return_value=EmbeddingBatchResult(
                    embeddings=[[1.0, 0.0]],
                    provider_key="cloud",
                    provider_name=settings.cloud_provider_name,
                    model_name=settings.cloud_embedding_model,
                ),
            ):
                hard_filters = HardFilters(
                    tags=TagFilter(values=["tag1", "tag2"], match_mode="all"),
                )
                response = search_chunk_vectors_in_db(
                    db_path,
                    "some question",
                    settings=settings,
                    limit=5,
                    hard_filters=hard_filters,
                    allow_filter_fallback=False,
                )

            self.assertGreaterEqual(len(response.candidates), 1)
            for candidate in response.candidates:
                self.assertEqual(candidate.path, "NoteA.md")

    def test_hard_filter_tags_any_match_mode(self) -> None:
        """Verify that tags hard filter with match_mode='any' returns notes with ANY specified tag."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            vault_path.mkdir()
            db_path = temp_root / "knowledge_steward.sqlite3"
            settings = self._make_settings(temp_root)

            (vault_path / "NoteA.md").write_text("# NoteA\n\nNoteA content\n", encoding="utf-8")
            (vault_path / "NoteB.md").write_text("# NoteB\n\nNoteB content\n", encoding="utf-8")

            def _embed(texts, **kw):
                return EmbeddingBatchResult(
                    embeddings=[[1.0, 0.0]] * len(texts),
                    provider_key="cloud",
                    provider_name=settings.cloud_provider_name,
                    model_name=settings.cloud_embedding_model,
                )
            with patch(
                "app.indexing.ingest.embed_texts",
                side_effect=_embed,
            ):
                ingest_vault(vault_path=vault_path, db_path=db_path, settings=settings)

            from app.indexing.store import connect_sqlite
            conn = connect_sqlite(db_path)
            conn.execute("UPDATE note SET tags_json = ? WHERE path = ?",
                         (json.dumps(["tag1", "tag2"]), "NoteA.md"))
            conn.execute("UPDATE note SET tags_json = ? WHERE path = ?",
                         (json.dumps(["tag3"]), "NoteB.md"))
            conn.commit()
            conn.close()

            with patch(
                "app.retrieval.sqlite_vector.embed_texts",
                return_value=EmbeddingBatchResult(
                    embeddings=[[1.0, 0.0]],
                    provider_key="cloud",
                    provider_name=settings.cloud_provider_name,
                    model_name=settings.cloud_embedding_model,
                ),
            ):
                hard_filters = HardFilters(
                    tags=TagFilter(values=["tag2", "tag3"], match_mode="any"),
                )
                response = search_chunk_vectors_in_db(
                    db_path,
                    "some question",
                    settings=settings,
                    limit=5,
                    hard_filters=hard_filters,
                    allow_filter_fallback=False,
                )

            matched_paths = {c.path for c in response.candidates}
            self.assertIn("NoteA.md", matched_paths)
            self.assertIn("NoteB.md", matched_paths)


if __name__ == "__main__":
    unittest.main()
