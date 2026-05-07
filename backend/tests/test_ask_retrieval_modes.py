from __future__ import annotations

import unittest
from unittest.mock import call, patch, sentinel

from app.benchmark.ask_retrieval_modes import (
    RETRIEVAL_BENCHMARK_LIMIT,
    RetrievalBenchmarkMode,
    RetrievalBenchmarkModeError,
    run_retrieval_mode,
)
from app.config import get_settings
from app.contracts.workflow import RetrievalSearchResponse, RetrievedChunkCandidate
from app.retrieval.embeddings import EmbeddingProviderTarget
from app.retrieval.strategy import ChunkingStrategy, RetrievalMode


def _candidate(*, retrieval_source: str = "sqlite_fts") -> RetrievedChunkCandidate:
    return RetrievedChunkCandidate(
        retrieval_source=retrieval_source,
        chunk_id="chunk-1",
        note_id="note-1",
        path="Notes/Alpha.md",
        title="Alpha",
        heading_path="Summary",
        note_type="note",
        template_family="default",
        daily_note_date=None,
        source_mtime_ns=1,
        start_line=1,
        end_line=2,
        score=1.0,
        snippet="snippet",
        text="alpha evidence",
    )


class AskRetrievalModesTest(unittest.TestCase):
    def test_run_retrieval_mode_dispatches_each_mode_through_strategy_adapter(self) -> None:
        settings = get_settings()
        connection = sentinel.connection
        candidate = _candidate()
        local_target = EmbeddingProviderTarget(
            provider_key="local",
            provider_name="ollama",
            base_url="http://127.0.0.1:11434",
            model_name="nomic-embed-text",
        )

        with patch(
            "app.benchmark.ask_retrieval_modes.resolve_exact_embedding_provider_target",
            return_value=local_target,
        ) as mocked_resolve_target:
            with patch(
                "app.benchmark.ask_retrieval_modes.search_retrieval",
                return_value=RetrievalSearchResponse(candidates=[candidate]),
            ) as mocked_search:
                fts_result = run_retrieval_mode(
                    connection=connection,
                    query="fts query",
                    settings=settings,
                    mode=RetrievalBenchmarkMode.FTS_ONLY,
                )
                vector_result = run_retrieval_mode(
                    connection=connection,
                    query="vector query",
                    settings=settings,
                    mode=RetrievalBenchmarkMode.VECTOR_ONLY,
                )
                hybrid_result = run_retrieval_mode(
                    connection=connection,
                    query="hybrid query",
                    settings=settings,
                    mode=RetrievalBenchmarkMode.HYBRID_RRF,
                )

        self.assertEqual(fts_result.candidates, [candidate])
        self.assertEqual(vector_result.candidates, [candidate])
        self.assertEqual(hybrid_result.candidates, [candidate])
        self.assertEqual(
            mocked_resolve_target.call_args_list,
            [
                call(settings=settings, provider_key="local"),
                call(settings=settings, provider_key="local"),
            ],
        )
        self.assertEqual(
            mocked_search.call_args_list,
            [
                call(
                    connection,
                    "fts query",
                    settings=settings,
                    mode=RetrievalMode.FTS_ONLY,
                    limit=RETRIEVAL_BENCHMARK_LIMIT,
                    chunking_strategy=None,
                    request_metadata=None,
                    rerank_override=False,
                    rerank_provider=None,
                ),
                call(
                    connection,
                    "vector query",
                    settings=settings,
                    mode=RetrievalMode.VECTOR_ONLY,
                    limit=RETRIEVAL_BENCHMARK_LIMIT,
                    provider_targets=[local_target],
                    chunking_strategy=None,
                    request_metadata=None,
                    rerank_override=False,
                    rerank_provider=None,
                ),
                call(
                    connection,
                    "hybrid query",
                    settings=settings,
                    mode=RetrievalMode.HYBRID_RRF,
                    limit=RETRIEVAL_BENCHMARK_LIMIT,
                    provider_targets=[local_target],
                    chunking_strategy=None,
                    require_vector_branch=True,
                    request_metadata=None,
                    rerank_override=False,
                    rerank_provider=None,
                ),
            ],
        )

    def test_run_retrieval_mode_forwards_chunking_strategy_override(self) -> None:
        settings = get_settings()
        connection = sentinel.connection

        with patch(
            "app.benchmark.ask_retrieval_modes.search_retrieval",
            return_value=RetrievalSearchResponse(candidates=[_candidate()]),
        ) as mocked_search:
            run_retrieval_mode(
                connection=connection,
                query="fts query",
                settings=settings,
                mode=RetrievalBenchmarkMode.FTS_ONLY,
                chunking_strategy=ChunkingStrategy.V2_SECTION_CHUNK,
            )

        _, kwargs = mocked_search.call_args
        self.assertEqual(kwargs["chunking_strategy"], ChunkingStrategy.V2_SECTION_CHUNK)

    def test_run_retrieval_mode_raises_for_disabled_responses(self) -> None:
        settings = get_settings()
        connection = sentinel.connection
        response = RetrievalSearchResponse(
            candidates=[],
            disabled=True,
            disabled_reason="vector_index_not_ready",
        )
        local_target = EmbeddingProviderTarget(
            provider_key="local",
            provider_name="ollama",
            base_url="http://127.0.0.1:11434",
            model_name="nomic-embed-text",
        )

        with patch(
            "app.benchmark.ask_retrieval_modes.resolve_exact_embedding_provider_target",
            return_value=local_target,
        ):
            with patch(
                "app.benchmark.ask_retrieval_modes.search_retrieval",
                return_value=response,
            ):
                with self.assertRaises(RetrievalBenchmarkModeError) as ctx:
                    run_retrieval_mode(
                        connection=connection,
                        query="vector query",
                        settings=settings,
                        mode=RetrievalBenchmarkMode.VECTOR_ONLY,
                    )

        self.assertIn("vector_index_not_ready", str(ctx.exception))

    def test_run_retrieval_mode_preserves_intentional_benchmark_errors(self) -> None:
        settings = get_settings()
        connection = sentinel.connection

        with patch(
            "app.benchmark.ask_retrieval_modes.search_retrieval",
            side_effect=RetrievalBenchmarkModeError("Retrieval mode hybrid_rrf is disabled: explicit"),
        ):
            with self.assertRaises(RetrievalBenchmarkModeError) as ctx:
                run_retrieval_mode(
                    connection=connection,
                    query="hybrid query",
                    settings=settings,
                    mode=RetrievalBenchmarkMode.FTS_ONLY,
                )

        self.assertEqual(
            str(ctx.exception),
            "Retrieval mode hybrid_rrf is disabled: explicit",
        )

    def test_run_retrieval_mode_wraps_backend_exceptions(self) -> None:
        settings = get_settings()
        connection = sentinel.connection

        with patch(
            "app.benchmark.ask_retrieval_modes.search_retrieval",
            side_effect=RuntimeError("backend exploded"),
        ):
            with self.assertRaises(RetrievalBenchmarkModeError) as ctx:
                run_retrieval_mode(
                    connection=connection,
                    query="fts query",
                    settings=settings,
                    mode=RetrievalBenchmarkMode.FTS_ONLY,
                )

        self.assertIn("backend exploded", str(ctx.exception))

    def test_run_retrieval_mode_raises_when_local_target_is_missing_for_vector_only(self) -> None:
        settings = get_settings()
        connection = sentinel.connection

        with patch(
            "app.benchmark.ask_retrieval_modes.resolve_exact_embedding_provider_target",
            return_value=None,
        ):
            with self.assertRaises(RetrievalBenchmarkModeError) as ctx:
                run_retrieval_mode(
                    connection=connection,
                    query="vector query",
                    settings=settings,
                    mode=RetrievalBenchmarkMode.VECTOR_ONLY,
                )

        self.assertEqual(
            str(ctx.exception),
            "Retrieval mode vector_only is disabled: local_embedding_provider_not_configured",
        )

    def test_run_retrieval_mode_raises_when_local_target_is_missing_for_hybrid(self) -> None:
        settings = get_settings()
        connection = sentinel.connection

        with patch(
            "app.benchmark.ask_retrieval_modes.resolve_exact_embedding_provider_target",
            return_value=None,
        ):
            with self.assertRaises(RetrievalBenchmarkModeError) as ctx:
                run_retrieval_mode(
                    connection=connection,
                    query="hybrid query",
                    settings=settings,
                    mode=RetrievalBenchmarkMode.HYBRID_RRF,
                )

        self.assertEqual(
            str(ctx.exception),
            "Retrieval mode hybrid_rrf is disabled: local_embedding_provider_not_configured",
        )


if __name__ == "__main__":
    unittest.main()
