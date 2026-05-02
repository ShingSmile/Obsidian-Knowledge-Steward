from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.config import get_settings
from app.contracts.workflow import (
    RetrievalSearchResponse,
    RetrievedChunkCandidate,
    ToolExecutionResult,
    WorkflowAction,
    WorkflowInvokeRequest,
)
from app.indexing.ingest import ingest_vault
from app.indexing.models import ParsedNote
from app.retrieval.embeddings import EmbeddingBatchResult
from app.retrieval.strategy import (
    ChunkingStrategy,
    ChunkingStrategyError,
    RetrievalMode,
    resolve_chunking_strategy,
    search_retrieval_in_db,
)
from app.services.ask import build_initial_ask_turn
from app.services.ingest_proposal import _retrieve_related_candidates
from app.tools.ask_tools import execute_search_notes


def _candidate() -> RetrievedChunkCandidate:
    return RetrievedChunkCandidate(
        retrieval_source="hybrid_rrf",
        chunking_strategy="v1_heading",
        chunk_id="chunk-1",
        note_id="note-1",
        path="Notes/Alpha.md",
        title="Alpha",
        heading_path="Alpha",
        note_type="note",
        template_family="default",
        daily_note_date=None,
        source_mtime_ns=1,
        start_line=1,
        end_line=2,
        score=1.0,
        snippet="alpha evidence",
        text="alpha evidence",
    )


class RetrievalStrategyResolverTest(unittest.TestCase):
    def test_resolver_honors_request_override_before_global_default(self) -> None:
        settings = replace(
            get_settings(),
            retrieval_chunking_strategy=ChunkingStrategy.V1_HEADING.value,
        )

        strategy = resolve_chunking_strategy(
            settings=settings,
            request_metadata={"chunking_strategy": ChunkingStrategy.V2_SECTION_CHUNK.value},
        )

        self.assertEqual(strategy, ChunkingStrategy.V2_SECTION_CHUNK)

    def test_resolver_rejects_unknown_request_override(self) -> None:
        with self.assertRaises(ChunkingStrategyError):
            resolve_chunking_strategy(
                settings=get_settings(),
                request_metadata={"chunking_strategy": "v3_magic"},
            )


class RetrievalStrategyAdapterTest(unittest.TestCase):
    def test_v1_default_and_v2_fts_override_return_unified_candidate_contract(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            vault_path.mkdir()
            db_path = temp_root / "knowledge_steward.sqlite3"
            settings = replace(
                get_settings(),
                sample_vault_dir=vault_path,
                index_db_path=db_path,
            )
            (vault_path / "Alpha.md").write_text(
                "# Alpha\n\nalpha adapter evidence in a short note.\n",
                encoding="utf-8",
            )
            ingest_vault(
                vault_path=vault_path,
                db_path=db_path,
                settings=settings,
                build_v2_index=True,
            )

            v1_response = search_retrieval_in_db(
                db_path,
                "alpha adapter",
                settings=settings,
                mode=RetrievalMode.FTS_ONLY,
                limit=3,
            )
            v2_response = search_retrieval_in_db(
                db_path,
                "alpha adapter",
                settings=settings,
                mode=RetrievalMode.FTS_ONLY,
                chunking_strategy=ChunkingStrategy.V2_SECTION_CHUNK,
                limit=3,
            )

        self.assertEqual(v1_response.chunking_strategy, ChunkingStrategy.V1_HEADING.value)
        self.assertEqual(v1_response.candidates[0].chunking_strategy, ChunkingStrategy.V1_HEADING.value)
        self.assertIsNone(v1_response.candidates[0].section_id)
        self.assertIsNone(v1_response.candidates[0].local_heading_path)
        self.assertEqual(v2_response.chunking_strategy, ChunkingStrategy.V2_SECTION_CHUNK.value)
        self.assertEqual(v2_response.candidates[0].chunking_strategy, ChunkingStrategy.V2_SECTION_CHUNK.value)
        self.assertIsNotNone(v2_response.candidates[0].section_id)
        self.assertIn("alpha adapter evidence", v2_response.candidates[0].section_text or "")
        self.assertEqual(v2_response.candidates[0].chunk_char_count, len(v2_response.candidates[0].text))
        self.assertGreater(v2_response.candidates[0].section_char_count or 0, 0)

    def test_v2_fts_returns_local_heading_for_merged_sibling_chunk(self) -> None:
        first_body = "first sibling filler " * 10
        second_body = "secondlocator sibling evidence " * 10
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            vault_path.mkdir()
            db_path = temp_root / "knowledge_steward.sqlite3"
            settings = replace(
                get_settings(),
                sample_vault_dir=vault_path,
                index_db_path=db_path,
            )
            (vault_path / "Merged.md").write_text(
                f"""# Project

## First

{first_body.strip()}

## Second

{second_body.strip()}
""",
                encoding="utf-8",
            )
            ingest_vault(
                vault_path=vault_path,
                db_path=db_path,
                settings=settings,
                build_v2_index=True,
            )

            v1_response = search_retrieval_in_db(
                db_path,
                "secondlocator",
                settings=settings,
                mode=RetrievalMode.FTS_ONLY,
                limit=3,
            )
            v2_response = search_retrieval_in_db(
                db_path,
                "secondlocator",
                settings=settings,
                mode=RetrievalMode.FTS_ONLY,
                chunking_strategy=ChunkingStrategy.V2_SECTION_CHUNK,
                limit=3,
            )

        self.assertTrue(v1_response.candidates)
        self.assertIsNone(v1_response.candidates[0].local_heading_path)
        self.assertTrue(v2_response.candidates)
        self.assertEqual(v2_response.candidates[0].heading_path, "Project > First")
        self.assertEqual(v2_response.candidates[0].local_heading_path, "Project > Second")

    def test_v2_vector_and_hybrid_branches_preserve_section_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            vault_path.mkdir()
            db_path = temp_root / "knowledge_steward.sqlite3"
            settings = replace(
                get_settings(),
                sample_vault_dir=vault_path,
                index_db_path=db_path,
                cloud_base_url="https://example.com",
                cloud_embedding_model="text-embedding-test",
                local_embedding_model="",
            )
            (vault_path / "Alpha.md").write_text(
                "# Alpha\n\nalpha vector evidence for v2 retrieval.\n",
                encoding="utf-8",
            )

            with patch(
                "app.indexing.ingest.embed_texts",
                side_effect=lambda texts, **_: EmbeddingBatchResult(
                    embeddings=[[1.0, 0.0] for _ in texts],
                    provider_key="cloud",
                    provider_name=settings.cloud_provider_name,
                    model_name=settings.cloud_embedding_model,
                ),
            ):
                ingest_vault(
                    vault_path=vault_path,
                    db_path=db_path,
                    settings=settings,
                    build_v2_index=True,
                )

            with patch(
                "app.retrieval.strategy.embed_texts",
                return_value=EmbeddingBatchResult(
                    embeddings=[[1.0, 0.0]],
                    provider_key="cloud",
                    provider_name=settings.cloud_provider_name,
                    model_name=settings.cloud_embedding_model,
                ),
            ):
                vector_response = search_retrieval_in_db(
                    db_path,
                    "alpha vector",
                    settings=settings,
                    mode=RetrievalMode.VECTOR_ONLY,
                    chunking_strategy=ChunkingStrategy.V2_SECTION_CHUNK,
                    limit=3,
                )
                hybrid_response = search_retrieval_in_db(
                    db_path,
                    "alpha vector",
                    settings=settings,
                    mode=RetrievalMode.HYBRID_RRF,
                    chunking_strategy=ChunkingStrategy.V2_SECTION_CHUNK,
                    limit=3,
                )

        self.assertFalse(vector_response.disabled)
        self.assertEqual(vector_response.candidates[0].retrieval_source, "sqlite_vector")
        self.assertEqual(vector_response.candidates[0].chunking_strategy, ChunkingStrategy.V2_SECTION_CHUNK.value)
        self.assertIsNotNone(vector_response.candidates[0].section_id)
        self.assertFalse(hybrid_response.disabled)
        self.assertEqual(hybrid_response.candidates[0].retrieval_source, "hybrid_rrf")
        self.assertEqual(hybrid_response.candidates[0].chunking_strategy, ChunkingStrategy.V2_SECTION_CHUNK.value)
        self.assertIsNotNone(hybrid_response.candidates[0].section_id)

    def test_adapter_fails_closed_for_illegal_override(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "knowledge_steward.sqlite3"

            with self.assertRaises(ChunkingStrategyError):
                search_retrieval_in_db(
                    db_path,
                    "alpha",
                    settings=get_settings(),
                    chunking_strategy="v3_magic",
                )


class RetrievalConsumerWiringTest(unittest.TestCase):
    def test_ask_initial_turn_forwards_request_metadata_to_retrieval_adapter(self) -> None:
        settings = get_settings()
        request = WorkflowInvokeRequest(
            action_type=WorkflowAction.ASK_QA,
            user_query="alpha?",
            metadata={"chunking_strategy": ChunkingStrategy.V2_SECTION_CHUNK.value},
        )
        response = RetrievalSearchResponse(candidates=[_candidate()])

        with patch(
            "app.services.ask.search_retrieval_in_db",
            return_value=response,
        ) as mocked_search:
            result = build_initial_ask_turn(request, settings=settings)

        self.assertFalse(isinstance(result, ToolExecutionResult))
        mocked_search.assert_called_once()
        _, kwargs = mocked_search.call_args
        self.assertEqual(kwargs["request_metadata"], request.metadata)
        self.assertEqual(kwargs["mode"], RetrievalMode.HYBRID_RRF)

    def test_search_notes_tool_uses_retrieval_adapter(self) -> None:
        settings = get_settings()
        response = RetrievalSearchResponse(candidates=[_candidate()])

        with patch(
            "app.tools.ask_tools.search_retrieval_in_db",
            return_value=response,
        ) as mocked_search:
            result = execute_search_notes(
                {"query": "alpha", "limit": 3},
                settings=settings,
            )

        self.assertTrue(result.ok)
        mocked_search.assert_called_once()
        _, kwargs = mocked_search.call_args
        self.assertEqual(kwargs["mode"], RetrievalMode.HYBRID_RRF)
        self.assertEqual(kwargs["limit"], 3)

    def test_ingest_related_retrieval_uses_retrieval_adapter(self) -> None:
        settings = get_settings()
        parsed_note = ParsedNote(
            path="Target.md",
            title="Alpha",
            note_type="note",
            template_family="default",
        )
        response = RetrievalSearchResponse(candidates=[_candidate()])

        with patch(
            "app.services.ingest_proposal.search_retrieval_in_db",
            return_value=response,
        ) as mocked_search:
            queries, candidates = _retrieve_related_candidates(
                db_path=Path("/tmp/index.sqlite3"),
                target_note_path="Target.md",
                parsed_note=parsed_note,
                settings=settings,
                provider_preference="cloud",
            )

        self.assertEqual(queries, ["Alpha"])
        self.assertEqual(candidates, [_candidate()])
        mocked_search.assert_called_once()
        _, kwargs = mocked_search.call_args
        self.assertEqual(kwargs["mode"], RetrievalMode.HYBRID_RRF)
        self.assertEqual(kwargs["provider_preference"], "cloud")


if __name__ == "__main__":
    unittest.main()
