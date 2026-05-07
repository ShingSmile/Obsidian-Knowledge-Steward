from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.config import QueryParserConfig, RerankConfig, Settings, get_settings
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
from app.retrieval.query_parser import (
    DateFilter,
    ExecutionPlan,
    FuzzySignals,
    HardFilters,
    QueryParserError,
    StructuredQuery,
)
from app.retrieval.hybrid import _fuse_candidates
from app.retrieval.rerank import MockRerankProvider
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


    def test_v1_fts_candidates_include_note_metadata_fields(self) -> None:
        """Verify v1 FTS candidates carry note_type, tags, daily_note_date, updated_at."""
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
                "# Alpha\n\nalpha metadata test.\n",
                encoding="utf-8",
            )
            ingest_vault(
                vault_path=vault_path,
                db_path=db_path,
                settings=settings,
                build_v2_index=True,
            )
            response = search_retrieval_in_db(
                db_path,
                "alpha metadata",
                settings=settings,
                mode=RetrievalMode.FTS_ONLY,
                limit=3,
            )
        self.assertTrue(response.candidates)
        candidate = response.candidates[0]
        self.assertEqual(candidate.note_type, "generic_note")
        self.assertEqual(candidate.tags, [])
        self.assertIsNone(candidate.daily_note_date)
        self.assertIsNotNone(candidate.updated_at)

    def test_v2_fts_candidates_include_note_metadata_fields(self) -> None:
        """Verify v2 FTS candidates carry note_type, tags, daily_note_date, updated_at."""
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
            (vault_path / "Beta.md").write_text(
                "# Beta\n\nbeta metadata test.\n",
                encoding="utf-8",
            )
            ingest_vault(
                vault_path=vault_path,
                db_path=db_path,
                settings=settings,
                build_v2_index=True,
            )
            response = search_retrieval_in_db(
                db_path,
                "beta metadata",
                settings=settings,
                mode=RetrievalMode.FTS_ONLY,
                chunking_strategy=ChunkingStrategy.V2_SECTION_CHUNK,
                limit=3,
            )
        self.assertTrue(response.candidates)
        candidate = response.candidates[0]
        self.assertEqual(candidate.note_type, "generic_note")
        self.assertEqual(candidate.tags, [])
        self.assertIsNone(candidate.daily_note_date)
        self.assertIsNotNone(candidate.updated_at)

    def test_vector_candidates_include_note_metadata_fields(self) -> None:
        """Verify v1 and v2 vector candidates carry note_type, tags, daily_note_date, updated_at."""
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
            (vault_path / "Gamma.md").write_text(
                "# Gamma\n\ngamma metadata test.\n",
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
            ), patch(
                "app.retrieval.sqlite_vector.embed_texts",
                return_value=EmbeddingBatchResult(
                    embeddings=[[1.0, 0.0]],
                    provider_key="cloud",
                    provider_name=settings.cloud_provider_name,
                    model_name=settings.cloud_embedding_model,
                ),
            ):
                v1_response = search_retrieval_in_db(
                    db_path,
                    "gamma metadata",
                    settings=settings,
                    mode=RetrievalMode.VECTOR_ONLY,
                    limit=3,
                )
                v2_response = search_retrieval_in_db(
                    db_path,
                    "gamma metadata",
                    settings=settings,
                    mode=RetrievalMode.VECTOR_ONLY,
                    chunking_strategy=ChunkingStrategy.V2_SECTION_CHUNK,
                    limit=3,
                )

        self.assertFalse(v1_response.disabled)
        self.assertTrue(v1_response.candidates)
        v1_candidate = v1_response.candidates[0]
        self.assertEqual(v1_candidate.note_type, "generic_note")
        self.assertEqual(v1_candidate.tags, [])
        self.assertIsNone(v1_candidate.daily_note_date)
        self.assertIsNotNone(v1_candidate.updated_at)

        self.assertFalse(v2_response.disabled)
        self.assertTrue(v2_response.candidates)
        v2_candidate = v2_response.candidates[0]
        self.assertEqual(v2_candidate.note_type, "generic_note")
        self.assertEqual(v2_candidate.tags, [])
        self.assertIsNone(v2_candidate.daily_note_date)
        self.assertIsNotNone(v2_candidate.updated_at)

    def test_candidate_backward_compatibility(self) -> None:
        """Verify old candidate JSON (without tags/updated_at) deserializes with defaults."""
        old_data = {
            "chunk_id": "chunk-legacy",
            "note_id": "note-legacy",
            "path": "Notes/Legacy.md",
            "title": "Legacy",
            "note_type": "note",
            "template_family": "default",
            "source_mtime_ns": 100,
            "start_line": 1,
            "end_line": 2,
            "score": 0.5,
            "snippet": "legacy text",
            "text": "legacy text",
        }
        candidate = RetrievedChunkCandidate(**old_data)
        self.assertEqual(candidate.tags, [])
        self.assertIsNone(candidate.updated_at)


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


class QueryParserStrategyAdapterTest(unittest.TestCase):
    """TDD-13: strategy.py search_retrieval parser integration (fail-soft + parser path)."""

    _STRUCTURED = StructuredQuery(
        semantic_query="alpha",
        query_type="single",
        hard_filters=HardFilters(),
        fuzzy_signals=FuzzySignals(),
        overall_confidence=0.9,
        parser_model="test-model",
        parser_prompt_version="test-v1",
    )

    _PLAN = ExecutionPlan(
        primary_query="alpha",
        raw_primary_query="alpha",
        sub_queries=[],
        multi_query_kind="none",
        hard_filter_clauses=HardFilters(),
        fuzzy_descriptors=[],
        sub_question_focuses=[],
        paraphrase_count=0,
        sub_question_count=0,
        requested_limit=3,
    )

    def _make_settings(self, temp_root: Path, *, parser_enabled: bool = False) -> Settings:
        parser_cfg = QueryParserConfig(
            enabled=parser_enabled,
            base_url="http://test.example.com",
            api_key="test-key",
            model="test-model",
        )
        return replace(
            get_settings(),
            query_parser=parser_cfg,
            sample_vault_dir=temp_root / "vault",
            index_db_path=temp_root / "knowledge_steward.sqlite3",
        )

    def _ingest_note(self, temp_root: Path, settings: Settings) -> Path:
        vault_path = settings.sample_vault_dir
        vault_path.mkdir(parents=True, exist_ok=True)
        db_path = settings.index_db_path
        (vault_path / "Alpha.md").write_text(
            "# Alpha\n\nalpha test content for parser integration.\n",
            encoding="utf-8",
        )
        ingest_vault(
            vault_path=vault_path,
            db_path=db_path,
            settings=settings,
            build_v2_index=True,
        )
        return db_path

    # ------------------------------------------------------------------
    # Test 1: disabled by default
    # ------------------------------------------------------------------
    def test_parser_disabled_by_default(self) -> None:
        """Default path: response has query_parser_status='disabled'."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            settings = self._make_settings(temp_root, parser_enabled=False)
            db_path = self._ingest_note(temp_root, settings)

            response = search_retrieval_in_db(
                db_path,
                "alpha",
                settings=settings,
                mode=RetrievalMode.FTS_ONLY,
                limit=3,
            )

        self.assertEqual(response.query_parser_status, "disabled")
        self.assertIsNone(response.structured_query)
        self.assertIsNone(response.routing_decisions)
        self.assertIsNone(response.query_parser_latency_ms)

    # ------------------------------------------------------------------
    # Test 2: enabled via request metadata (with mock parser)
    # ------------------------------------------------------------------
    def test_parser_enabled_via_request_metadata(self) -> None:
        """metadata use_query_parser=True triggers parser path."""
        mock_parser = Mock()
        mock_parser.parse.return_value = self._STRUCTURED

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            settings = self._make_settings(temp_root, parser_enabled=False)
            db_path = self._ingest_note(temp_root, settings)

            with patch(
                "app.retrieval.strategy.QueryParser.from_settings",
                return_value=mock_parser,
            ), patch(
                "app.retrieval.strategy.QueryRouter.route",
                return_value=self._PLAN,
            ):
                response = search_retrieval_in_db(
                    db_path,
                    "alpha",
                    settings=settings,
                    mode=RetrievalMode.FTS_ONLY,
                    limit=3,
                    request_metadata={"use_query_parser": True},
                )

        self.assertEqual(response.query_parser_status, "ok")
        self.assertIsNotNone(response.structured_query)
        self.assertIsNotNone(response.routing_decisions)
        self.assertIsNotNone(response.query_parser_latency_ms)
        self.assertGreater(response.query_parser_latency_ms, 0)
        self.assertTrue(response.candidates)
        mock_parser.parse.assert_called_once_with("alpha")

    # ------------------------------------------------------------------
    # Test 3: fail-soft on QueryParserError
    # ------------------------------------------------------------------
    def test_parser_fail_soft_on_error(self) -> None:
        """QueryParserError -> fallback path, status='failed'."""
        mock_parser = Mock()
        mock_parser.parse.side_effect = QueryParserError("simulated parse failure")

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            settings = self._make_settings(temp_root, parser_enabled=False)
            db_path = self._ingest_note(temp_root, settings)

            with patch(
                "app.retrieval.strategy.QueryParser.from_settings",
                return_value=mock_parser,
            ):
                response = search_retrieval_in_db(
                    db_path,
                    "alpha",
                    settings=settings,
                    mode=RetrievalMode.FTS_ONLY,
                    limit=3,
                    request_metadata={"use_query_parser": True},
                )

        self.assertEqual(response.query_parser_status, "failed")
        self.assertTrue(response.candidates)

    # ------------------------------------------------------------------
    # Test 4: metadata override off (global on, request off)
    # ------------------------------------------------------------------
    def test_parser_metadata_override_off(self) -> None:
        """use_query_parser=False overrides global enabled -> disabled."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            settings = self._make_settings(temp_root, parser_enabled=True)
            db_path = self._ingest_note(temp_root, settings)

            response = search_retrieval_in_db(
                db_path,
                "alpha",
                settings=settings,
                mode=RetrievalMode.FTS_ONLY,
                limit=3,
                request_metadata={"use_query_parser": False},
            )

        self.assertEqual(response.query_parser_status, "disabled")

    # ------------------------------------------------------------------
    # Test 5: response contains structured_query, routing_decisions, latency
    # ------------------------------------------------------------------
    def test_response_contains_structured_query_and_latency(self) -> None:
        """Parser-on response has structured_query / routing_decisions / latency."""
        mock_parser = Mock()
        mock_parser.parse.return_value = self._STRUCTURED

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            settings = self._make_settings(temp_root, parser_enabled=False)
            db_path = self._ingest_note(temp_root, settings)

            with patch(
                "app.retrieval.strategy.QueryParser.from_settings",
                return_value=mock_parser,
            ), patch(
                "app.retrieval.strategy.QueryRouter.route",
                return_value=self._PLAN,
            ):
                response = search_retrieval_in_db(
                    db_path,
                    "alpha",
                    settings=settings,
                    mode=RetrievalMode.FTS_ONLY,
                    limit=3,
                    request_metadata={"use_query_parser": True},
                )

        self.assertEqual(response.query_parser_status, "ok")
        self.assertIsNotNone(response.structured_query)
        self.assertIsNotNone(response.routing_decisions)
        self.assertIsNotNone(response.query_parser_latency_ms)

        sq = response.structured_query
        self.assertEqual(sq.semantic_query, "alpha")
        self.assertEqual(sq.query_type, "single")
        self.assertEqual(sq.overall_confidence, 0.9)

        rd = response.routing_decisions
        self.assertEqual(rd.multi_query_kind, "none")
        self.assertEqual(rd.sub_query_count, 0)
        self.assertEqual(rd.applied_hard_filter_dimensions, [])
        self.assertEqual(rd.applied_fuzzy_boost_dimensions, [])

    # ------------------------------------------------------------------
    # Test 6: failure_reason on QueryParserError
    # ------------------------------------------------------------------
    def test_failed_response_carries_failure_reason(self) -> None:
        """QueryParserError -> fallback path carries failure reason in response."""
        mock_parser = Mock()
        mock_parser.parse.side_effect = QueryParserError("json decode failed")

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            settings = self._make_settings(temp_root, parser_enabled=False)
            db_path = self._ingest_note(temp_root, settings)

            with patch(
                "app.retrieval.strategy.QueryParser.from_settings",
                return_value=mock_parser,
            ):
                response = search_retrieval_in_db(
                    db_path,
                    "alpha",
                    settings=settings,
                    mode=RetrievalMode.FTS_ONLY,
                    limit=3,
                    request_metadata={"use_query_parser": True},
                )

        self.assertEqual(response.query_parser_status, "failed")
        self.assertEqual(response.query_parser_failure_reason, "json decode failed")
        self.assertTrue(response.candidates)

    # ------------------------------------------------------------------
    # TDD-02: raw_query_for_fts threading through retrieval chain
    # ------------------------------------------------------------------
    def test_strategy_adapter_threads_raw_query_to_fts(self) -> None:
        """Parser path threads raw_primary_query as raw_query_for_fts to FTS."""
        plan_with_raw = self._PLAN.model_copy(
            update={"raw_primary_query": "2023-06-05 工作任务"},
        )

        mock_parser = Mock()
        mock_parser.parse.return_value = self._STRUCTURED

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            settings = self._make_settings(temp_root, parser_enabled=False)
            db_path = self._ingest_note(temp_root, settings)

            with (
                patch(
                    "app.retrieval.strategy.QueryParser.from_settings",
                    return_value=mock_parser,
                ),
                patch(
                    "app.retrieval.strategy.QueryRouter.route",
                    return_value=plan_with_raw,
                ),
                patch(
                    "app.retrieval.strategy.search_chunks",
                    return_value=RetrievalSearchResponse(candidates=[]),
                ) as mock_fts,
            ):
                search_retrieval_in_db(
                    db_path,
                    "工作任务",
                    settings=settings,
                    mode=RetrievalMode.FTS_ONLY,
                    limit=3,
                    request_metadata={"use_query_parser": True},
                )

        mock_fts.assert_called_once()
        _, kwargs = mock_fts.call_args
        self.assertEqual(kwargs.get("raw_query_for_fts"), "2023-06-05 工作任务")

    def test_strategy_adapter_vector_branch_unchanged_by_raw_query(self) -> None:
        """raw_query_for_fts does not reach vector search_chunk_vectors."""
        plan_with_raw = self._PLAN.model_copy(
            update={"raw_primary_query": "2023-06-05 工作任务"},
        )

        mock_parser = Mock()
        mock_parser.parse.return_value = self._STRUCTURED

        with tempfile.TemporaryDirectory() as temp_dir:
                temp_root = Path(temp_dir)
                settings = self._make_settings(temp_root, parser_enabled=False)
                db_path = self._ingest_note(temp_root, settings)

                with (
                    patch(
                        "app.retrieval.strategy.QueryParser.from_settings",
                        return_value=mock_parser,
                    ),
                    patch(
                        "app.retrieval.strategy.QueryRouter.route",
                        return_value=plan_with_raw,
                    ),
                    patch(
                        "app.retrieval.strategy.search_chunk_vectors",
                        return_value=RetrievalSearchResponse(candidates=[]),
                    ) as mock_vector,
                ):
                    search_retrieval_in_db(
                        db_path,
                        "工作任务",
                        settings=settings,
                        mode=RetrievalMode.VECTOR_ONLY,
                        limit=3,
                        request_metadata={"use_query_parser": True},
                    )

        mock_vector.assert_called_once()
        _, kwargs = mock_vector.call_args
        self.assertNotIn("raw_query_for_fts", kwargs)

    # ------------------------------------------------------------------
    # Test 7: strategy diagnostics preserved on parser-on response
    # ------------------------------------------------------------------
    def test_parser_on_response_preserves_strategy_diagnostics(self) -> None:
        """Parser-on response preserves chunking_strategy and other strategy-level fields."""
        mock_parser = Mock()
        mock_parser.parse.return_value = self._STRUCTURED

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            settings = self._make_settings(temp_root, parser_enabled=False)
            db_path = self._ingest_note(temp_root, settings)

            with patch(
                "app.retrieval.strategy.QueryParser.from_settings",
                return_value=mock_parser,
            ), patch(
                "app.retrieval.strategy.QueryRouter.route",
                return_value=self._PLAN,
            ):
                response = search_retrieval_in_db(
                    db_path,
                    "alpha",
                    settings=settings,
                    mode=RetrievalMode.FTS_ONLY,
                    limit=3,
                    request_metadata={"use_query_parser": True},
                )

        self.assertEqual(response.query_parser_status, "ok")
        self.assertEqual(response.chunking_strategy, ChunkingStrategy.V1_HEADING.value)
        self.assertIsNotNone(response.structured_query)
        self.assertIsNotNone(response.routing_decisions)
        self.assertIsNotNone(response.query_parser_latency_ms)

    def test_v2_hint_rows_with_date_hard_filter_returns_target(self) -> None:
        """Regression: v2 hint + hard_filter param ordering matches SQL placeholders."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            settings = self._make_settings(temp_root)
            vault_path = settings.sample_vault_dir
            db_path = settings.index_db_path
            vault_path.mkdir(parents=True, exist_ok=True)

            (vault_path / "target.md").write_text(
                "# Target\n\nContent for 2023-10-18 work log.\n",
                encoding="utf-8",
            )
            (vault_path / "noise.md").write_text(
                "# Noise\n\nUnrelated 2022-01-01 content.\n",
                encoding="utf-8",
            )
            ingest_vault(vault_path=vault_path, db_path=db_path, build_v2_index=True)

            from app.indexing.store import connect_sqlite

            conn = connect_sqlite(db_path)
            conn.execute(
                "UPDATE note SET daily_note_date = ?, updated_at = ? WHERE path = ?",
                ("2023-10-18", "2023-10-18 10:00:00", "target.md"),
            )
            conn.execute(
                "UPDATE note SET daily_note_date = ?, updated_at = ? WHERE path = ?",
                ("2022-01-01", "2022-01-01 10:00:00", "noise.md"),
            )
            conn.commit()
            conn.close()

            hard_filters = HardFilters(
                date=DateFilter(**{"from": "2023-10-18", "to": "2023-10-18"}),
            )
            response = search_retrieval_in_db(
                db_path,
                "2023-10-18 work log",
                settings=settings,
                mode=RetrievalMode.FTS_ONLY,
                limit=5,
                chunking_strategy=ChunkingStrategy.V2_SECTION_CHUNK,
                hard_filters=hard_filters,
                allow_filter_fallback=False,
            )

            self.assertGreaterEqual(len(response.candidates), 1,
                                    "v2 hint + hard_filter combo must return target note")
            self.assertEqual(response.candidates[0].path, "target.md")

class RerankHybridIntegrationTest(unittest.TestCase):
    """Hybrid retrieval rerank integration tests (TDD-07)."""

    def _ingest_vault(self, vault_path, db_path, settings):
        """Helper: ingest vault with mocked embeddings."""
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

    def _search(self, db_path, query, settings, **kwargs):
        """Helper: search with mocked embeddings."""
        with patch(
            "app.retrieval.strategy.embed_texts",
            return_value=EmbeddingBatchResult(
                embeddings=[[1.0, 0.0]],
                provider_key="cloud",
                provider_name=settings.cloud_provider_name,
                model_name=settings.cloud_embedding_model,
            ),
        ):
            return search_retrieval_in_db(db_path, query, settings=settings, **kwargs)

    def _setup_vault(
        self,
        temp_dir: str,
        *,
        notes: list[tuple[str, str]] | None = None,
        rerank_enabled: bool = False,
    ) -> tuple[Settings, Path, Path]:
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
            rerank=RerankConfig(enabled=rerank_enabled, top_k=10),
        )
        if notes is None:
            notes = [
                ("Alpha.md", "# Alpha\n\nalpha rerank evidence in a short note.\n"),
            ]
        for filename, content in notes:
            (vault_path / filename).write_text(content, encoding="utf-8")
        self._ingest_vault(vault_path, db_path, settings)
        return settings, vault_path, db_path

    # ------------------------------------------------------------------
    # 1) disabled by default — existing tests no regression
    # ------------------------------------------------------------------

    def test_rerank_disabled_by_default(self) -> None:
        """rerank disabled → hybrid behavior unchanged, rerank_status=None."""
        with tempfile.TemporaryDirectory() as temp_dir:
            settings, _, db_path = self._setup_vault(temp_dir)
            response = self._search(
                db_path, "alpha", settings, mode=RetrievalMode.HYBRID_RRF, limit=3,
            )
            self.assertIsNone(response.rerank_status)
            for c in response.candidates:
                self.assertIsNone(c.rerank_score)
                self.assertIsNone(c.pre_rerank_score)

    # ------------------------------------------------------------------
    # 2) enabled=True + Mock provider → reorder + ok
    # ------------------------------------------------------------------

    def test_rerank_enabled_reorders_with_mock_provider(self) -> None:
        """enabled=True + Mock provider → candidates reordered; rerank_status=ok."""
        with tempfile.TemporaryDirectory() as temp_dir:
            notes = [
                ("Alpha.md", "# Alpha\n\nalpha rerank evidence one.\n"),
                ("Beta.md", "# Beta\n\nbeta rerank evidence two.\n"),
                ("Gamma.md", "# Gamma\n\ngamma rerank evidence three.\n"),
            ]
            settings, _, db_path = self._setup_vault(
                temp_dir, notes=notes, rerank_enabled=True,
            )
            mock_provider = MockRerankProvider(scores=[0.9, 0.5, 0.7])
            response = self._search(
                db_path, "rerank", settings,
                mode=RetrievalMode.HYBRID_RRF, limit=5,
                rerank_provider=mock_provider,
            )
            self.assertEqual(response.rerank_status, "ok")
            self.assertGreater(len(response.candidates), 0)
            # Rerank scores should be applied across all candidates (top_k=10 > len)
            for c in response.candidates:
                self.assertIsNotNone(c.rerank_score)
                self.assertIsNotNone(c.pre_rerank_score)

    # ------------------------------------------------------------------
    # 3) provider probe failed → fail-soft, unchanged, rerank_status=failed
    # ------------------------------------------------------------------

    def test_rerank_provider_fail_soft(self) -> None:
        """enabled=True + provider throws → fail-soft; rerank_status=failed."""
        with tempfile.TemporaryDirectory() as temp_dir:
            notes = [
                ("Alpha.md", "# Alpha\n\nalpha rerank evidence one.\n"),
                ("Beta.md", "# Beta\n\nbeta rerank evidence two.\n"),
            ]
            settings, _, db_path = self._setup_vault(
                temp_dir, notes=notes, rerank_enabled=True,
            )
            failing_provider = MockRerankProvider(exception=RuntimeError("mock failure"))
            response = self._search(
                db_path, "rerank", settings,
                mode=RetrievalMode.HYBRID_RRF, limit=5,
                rerank_provider=failing_provider,
            )
            self.assertEqual(response.rerank_status, "failed")
            # Candidates should NOT have rerank_score when rerank failed
            for c in response.candidates:
                self.assertIsNone(c.rerank_score)
                self.assertIsNone(c.pre_rerank_score)

    # ------------------------------------------------------------------
    # 4) metadata.use_rerank=False override
    # ------------------------------------------------------------------

    def test_rerank_use_rerank_false_override(self) -> None:
        """metadata.use_rerank=False → skip rerank even if globally enabled."""
        with tempfile.TemporaryDirectory() as temp_dir:
            settings, _, db_path = self._setup_vault(
                temp_dir, rerank_enabled=True,
            )
            # A provider that would fail if called — proves it was not called
            failing_provider = MockRerankProvider(exception=RuntimeError("should not be called"))
            response = self._search(
                db_path, "alpha", settings,
                mode=RetrievalMode.HYBRID_RRF, limit=3,
                request_metadata={"use_rerank": False},
                rerank_provider=failing_provider,
            )
            self.assertEqual(response.rerank_status, "disabled")
            for c in response.candidates:
                self.assertIsNone(c.rerank_score)

    # ------------------------------------------------------------------
    # 5) metadata.use_rerank=True + globally disabled
    # ------------------------------------------------------------------

    def test_rerank_use_rerank_true_override_disabled_config(self) -> None:
        """metadata.use_rerank=True → call provider even if config disabled."""
        with tempfile.TemporaryDirectory() as temp_dir:
            # rerank_enabled=False (default)
            settings, _, db_path = self._setup_vault(temp_dir)
            mock_provider = MockRerankProvider(scores=[0.8])
            response = self._search(
                db_path, "alpha", settings,
                mode=RetrievalMode.HYBRID_RRF, limit=3,
                request_metadata={"use_rerank": True},
                rerank_provider=mock_provider,
            )
            self.assertEqual(response.rerank_status, "ok")
            for c in response.candidates:
                self.assertIsNotNone(c.rerank_score)

    # ------------------------------------------------------------------
    # 6) v1 and v2 hybrid both use the same rerank path
    # ------------------------------------------------------------------

    def test_rerank_v1_and_v2_hybrid(self) -> None:
        """v1_heading hybrid and v2_section_chunk hybrid both rerank."""
        with tempfile.TemporaryDirectory() as temp_dir:
            notes = [
                ("Alpha.md", "# Alpha\n\nalpha rerank v1v2 test.\n"),
                ("Beta.md", "# Beta\n\nbeta rerank v1v2 test.\n"),
            ]
            settings, _, db_path = self._setup_vault(
                temp_dir, notes=notes, rerank_enabled=True,
            )
            mock_provider = MockRerankProvider(scores=[0.7, 0.5])

            v1_response = self._search(
                db_path, "rerank", settings,
                mode=RetrievalMode.HYBRID_RRF, limit=5,
                rerank_provider=mock_provider,
            )
            self.assertEqual(v1_response.rerank_status, "ok")

            v2_response = self._search(
                db_path, "rerank", settings,
                mode=RetrievalMode.HYBRID_RRF, limit=5,
                chunking_strategy=ChunkingStrategy.V2_SECTION_CHUNK,
                rerank_provider=mock_provider,
            )
            self.assertEqual(v2_response.rerank_status, "ok")

    # ------------------------------------------------------------------
    # 7) FTS-only / vector-only default NOT to call rerank
    # ------------------------------------------------------------------

    def test_rerank_not_applied_to_fts_only(self) -> None:
        """FTS-only should NOT rerank even when rerank is enabled."""
        with tempfile.TemporaryDirectory() as temp_dir:
            settings, _, db_path = self._setup_vault(temp_dir, rerank_enabled=True)
            failing_provider = MockRerankProvider(exception=RuntimeError("should not be called"))
            response = self._search(
                db_path, "alpha", settings,
                mode=RetrievalMode.FTS_ONLY, limit=3,
                rerank_provider=failing_provider,
            )
            self.assertIsNone(response.rerank_status)

    def test_rerank_not_applied_to_vector_only(self) -> None:
        """Vector-only should NOT rerank even when rerank is enabled."""
        with tempfile.TemporaryDirectory() as temp_dir:
            settings, _, db_path = self._setup_vault(temp_dir, rerank_enabled=True)
            failing_provider = MockRerankProvider(exception=RuntimeError("should not be called"))
            response = self._search(
                db_path, "alpha", settings,
                mode=RetrievalMode.VECTOR_ONLY, limit=3,
                rerank_provider=failing_provider,
            )
            self.assertIsNone(response.rerank_status)

    # ------------------------------------------------------------------
    # 8) top_k window — only top_k candidates get reranked
    # ------------------------------------------------------------------

    def test_rerank_top_k_window(self) -> None:
        """top_k=3 with 5 candidates → only top 3 reranked; beyond stay unchanged."""
        # Create candidates directly to control the count
        candidates = [
            RetrievedChunkCandidate(
                retrieval_source="hybrid_rrf",
                chunking_strategy="v1_heading",
                chunk_id=f"chunk-{i}",
                note_id=f"note-{i}",
                path=f"Notes/{i}.md",
                title=f"Note {i}",
                heading_path=f"Note {i}",
                note_type="note",
                template_family="default",
                daily_note_date=None,
                source_mtime_ns=i,
                start_line=1,
                end_line=2,
                score=float(5 - i),
                snippet=f"evidence {i}",
                text=f"evidence text {i}",
            )
            for i in range(1, 6)
        ]

        # Distribute 3 lexical + 3 vector (overlap 2 → 5 fused)
        lexical = candidates[:3]
        vector = candidates[2:]  # chunks 3,4,5 overlap with chunks 3 from lexical

        reranked, status, truncation_count = _fuse_candidates(
            query="test query",
            lexical_candidates=lexical,
            vector_candidates=vector,
            limit=5,
            rerank_config=RerankConfig(enabled=True, top_k=3),
            rerank_provider=MockRerankProvider(scores=[0.1, 0.9, 0.5]),
        )

        self.assertEqual(status, "ok")
        self.assertEqual(len(reranked), 5)
        # First 3 (top_k) should have rerank_score set
        for i, c in enumerate(reranked[:3]):
            self.assertIsNotNone(
                c.rerank_score,
                f"candidate[{i}] is within top_k but has no rerank_score",
            )
            self.assertIsNotNone(
                c.pre_rerank_score,
                f"candidate[{i}] is within top_k but has no pre_rerank_score",
            )
            # rerank_score should match the provider's returned score
            self.assertIn(c.rerank_score, [0.1, 0.9, 0.5])
        # Last 2 should NOT have rerank_score
        for i, c in enumerate(reranked[3:]):
            self.assertIsNone(c.rerank_score, f"candidate[{i+3}] beyond top_k has rerank_score")
            self.assertIsNone(c.pre_rerank_score, f"candidate[{i+3}] beyond top_k has pre_rerank_score")



if __name__ == "__main__":
    unittest.main()
