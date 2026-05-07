from __future__ import annotations

import contextlib
import importlib.util
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.benchmark.ask_retrieval_preflight import AskRetrievalPreflightResult


ROOT_DIR = Path(__file__).resolve().parents[2]
CLI_PATH = ROOT_DIR / "eval" / "benchmark" / "run_retrieval_benchmark.py"


def load_cli_module() -> object:
    spec = importlib.util.spec_from_file_location("run_retrieval_benchmark_cli", CLI_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load CLI module from {CLI_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AskRetrievalCliTests(unittest.TestCase):
    def test_main_returns_non_zero_and_skips_benchmark_when_preflight_fails(self) -> None:
        module = load_cli_module()
        mocked_settings = Mock()
        mocked_settings.sample_vault_dir = Path("/tmp/sample-vault")

        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = Path(temp_dir) / "retrieval-benchmark.json"
            with patch.object(module, "get_settings", return_value=mocked_settings):
                with patch.object(
                    module,
                    "run_local_retrieval_preflight",
                    return_value=AskRetrievalPreflightResult(
                        status="provider_not_configured",
                        provider_key=None,
                        provider_name=None,
                        model_name=None,
                        message="Local embedding provider is not configured.",
                    ),
                ):
                    with patch.object(module, "run_ask_retrieval_benchmark") as mocked_run_benchmark:
                        stderr_buffer = io.StringIO()
                        with contextlib.redirect_stderr(stderr_buffer):
                            exit_code = module.main(
                                ["--output", str(output_path)]
                            )

            self.assertFalse(output_path.exists())

        self.assertEqual(exit_code, 1)
        mocked_run_benchmark.assert_not_called()
        self.assertIn(
            "Local embedding provider is not configured.",
            stderr_buffer.getvalue(),
        )

    def test_main_returns_zero_and_forwards_output_and_dataset(self) -> None:
        module = load_cli_module()
        mocked_settings = Mock()
        mocked_settings.sample_vault_dir = Path("/tmp/sample-vault")

        with patch.object(module, "get_settings", return_value=mocked_settings):
            with patch.object(
                module,
                "run_local_retrieval_preflight",
                return_value=AskRetrievalPreflightResult(
                    status="ok",
                    provider_key="local",
                    provider_name="ollama",
                    model_name="nomic-embed-text",
                    message="Local embedding preflight passed.",
                ),
            ):
                with patch.object(
                    module,
                    "run_ask_retrieval_benchmark",
                    return_value={"run_status": "passed"},
                ) as mocked_run_benchmark:
                    exit_code = module.main(
                        [
                            "--output",
                            "/tmp/retrieval-benchmark.json",
                            "--dataset",
                            "/tmp/ask-benchmark.json",
                        ]
                    )

        self.assertEqual(exit_code, 0)
        mocked_run_benchmark.assert_called_once()
        _, kwargs = mocked_run_benchmark.call_args
        self.assertEqual(kwargs["output_path"], Path("/tmp/retrieval-benchmark.json"))
        self.assertEqual(kwargs["dataset_path"], Path("/tmp/ask-benchmark.json"))

    def test_main_compare_strategies_runs_ab_comparison(self) -> None:
        module = load_cli_module()
        mocked_settings = Mock()
        mocked_settings.sample_vault_dir = Path("/tmp/sample-vault")

        with patch.object(module, "get_settings", return_value=mocked_settings):
            with patch.object(
                module,
                "run_local_retrieval_preflight",
                return_value=AskRetrievalPreflightResult(
                    status="ok",
                    provider_key="local",
                    provider_name="ollama",
                    model_name="nomic-embed-text",
                    message="Local embedding preflight passed.",
                ),
            ):
                with patch.object(module, "run_ask_retrieval_benchmark") as mocked_run_benchmark:
                    with patch.object(
                        module,
                        "run_ask_retrieval_strategy_comparison",
                        return_value={"run_status": "passed"},
                    ) as mocked_run_comparison:
                        exit_code = module.main(
                            [
                                "--compare-strategies",
                                "--output",
                                "/tmp/retrieval-ab.json",
                                "--dataset",
                                "/tmp/ask-benchmark.json",
                            ]
                        )

        self.assertEqual(exit_code, 0)
        mocked_run_benchmark.assert_not_called()
        mocked_run_comparison.assert_called_once()
        _, kwargs = mocked_run_comparison.call_args
        self.assertEqual(kwargs["output_path"], Path("/tmp/retrieval-ab.json"))
        self.assertEqual(kwargs["dataset_path"], Path("/tmp/ask-benchmark.json"))

    def test_main_uses_default_output_path_when_output_is_omitted(self) -> None:
        module = load_cli_module()
        mocked_settings = Mock()
        mocked_settings.sample_vault_dir = Path("/tmp/sample-vault")

        with patch.object(module, "get_settings", return_value=mocked_settings):
            with patch.object(
                module,
                "run_local_retrieval_preflight",
                return_value=AskRetrievalPreflightResult(
                    status="ok",
                    provider_key="local",
                    provider_name="ollama",
                    model_name="nomic-embed-text",
                    message="Local embedding preflight passed.",
                ),
            ):
                with patch.object(
                    module,
                    "run_ask_retrieval_benchmark",
                    return_value={"run_status": "passed"},
                ) as mocked_run_benchmark:
                    exit_code = module.main([])

        self.assertEqual(exit_code, 0)
        mocked_run_benchmark.assert_called_once()
        _, kwargs = mocked_run_benchmark.call_args
        self.assertIsNone(kwargs["output_path"])
        self.assertIsNone(kwargs["dataset_path"])

    def test_main_returns_non_zero_when_benchmark_fails(self) -> None:
        module = load_cli_module()
        mocked_settings = Mock()
        mocked_settings.sample_vault_dir = Path("/tmp/sample-vault")

        with patch.object(module, "get_settings", return_value=mocked_settings):
            with patch.object(
                module,
                "run_local_retrieval_preflight",
                return_value=AskRetrievalPreflightResult(
                    status="ok",
                    provider_key="local",
                    provider_name="ollama",
                    model_name="nomic-embed-text",
                    message="Local embedding preflight passed.",
                ),
            ):
                with patch.object(
                    module,
                    "run_ask_retrieval_benchmark",
                    return_value={"run_status": "failed"},
                ):
                    exit_code = module.main(["--output", "/tmp/retrieval-benchmark.json"])

        self.assertEqual(exit_code, 1)

    # ------------------------------------------------------------------
    # Query parser tests (TASK-076)
    # ------------------------------------------------------------------

    def test_with_query_parser_passes_request_metadata(self) -> None:
        module = load_cli_module()
        mocked_settings = Mock()
        mocked_settings.sample_vault_dir = Path("/tmp/sample-vault")

        with patch.object(module, "get_settings", return_value=mocked_settings):
            with patch.object(module, "preflight_query_parser") as mocked_preflight:
                with patch.object(
                    module,
                    "run_local_retrieval_preflight",
                    return_value=AskRetrievalPreflightResult(
                        status="ok",
                        provider_key="local",
                        provider_name="ollama",
                        model_name="nomic-embed-text",
                        message="Local embedding preflight passed.",
                    ),
                ):
                    with patch.object(
                        module,
                        "run_ask_retrieval_benchmark",
                        return_value={"run_status": "passed"},
                    ) as mocked_run_benchmark:
                        exit_code = module.main(
                            [
                                "--with-query-parser",
                                "--output",
                                "/tmp/retrieval-qp.json",
                            ]
                        )

        self.assertEqual(exit_code, 0)
        mocked_preflight.assert_called_once_with(mocked_settings)
        mocked_run_benchmark.assert_called_once()
        _, kwargs = mocked_run_benchmark.call_args
        self.assertEqual(kwargs["request_metadata"], {"use_query_parser": True})

    def test_compare_query_parser_calls_comparison_function(self) -> None:
        module = load_cli_module()
        mocked_settings = Mock()
        mocked_settings.sample_vault_dir = Path("/tmp/sample-vault")

        with patch.object(module, "get_settings", return_value=mocked_settings):
            with patch.object(module, "preflight_query_parser") as mocked_preflight:
                with patch.object(
                    module,
                    "run_local_retrieval_preflight",
                    return_value=AskRetrievalPreflightResult(
                        status="ok",
                        provider_key="local",
                        provider_name="ollama",
                        model_name="nomic-embed-text",
                        message="Local embedding preflight passed.",
                    ),
                ):
                    with patch.object(
                        module,
                        "run_ask_retrieval_benchmark",
                    ) as mocked_run_benchmark:
                        with patch.object(
                            module,
                            "run_ask_retrieval_query_parser_comparison",
                            return_value={"run_status": "passed"},
                        ) as mocked_comparison:
                            exit_code = module.main(
                                [
                                    "--compare-query-parser",
                                    "--output",
                                    "/tmp/retrieval-qp-ab.json",
                                ]
                            )

        self.assertEqual(exit_code, 0)
        mocked_preflight.assert_called_once_with(mocked_settings)
        mocked_run_benchmark.assert_not_called()
        mocked_comparison.assert_called_once()

    def test_compare_query_parser_mutex_with_compare_strategies_fails(self) -> None:
        module = load_cli_module()
        mocked_settings = Mock()
        mocked_settings.sample_vault_dir = Path("/tmp/sample-vault")

        with patch.object(module, "get_settings", return_value=mocked_settings):
            with patch.object(module, "preflight_query_parser") as mocked_preflight:
                with patch.object(module, "run_ask_retrieval_benchmark") as mocked_run_benchmark:
                    with patch.object(module, "run_ask_retrieval_query_parser_comparison") as mocked_qp_cmp:
                        with patch.object(module, "run_ask_retrieval_strategy_comparison") as mocked_strat_cmp:
                            with patch.object(module, "run_local_retrieval_preflight") as mocked_local_preflight:
                                with contextlib.redirect_stderr(io.StringIO()):
                                    exit_code = module.main(
                                        ["--compare-query-parser", "--compare-strategies"]
                                    )

        self.assertEqual(exit_code, 1)
        mocked_preflight.assert_not_called()
        mocked_local_preflight.assert_not_called()
        mocked_run_benchmark.assert_not_called()
        mocked_qp_cmp.assert_not_called()
        mocked_strat_cmp.assert_not_called()

    def test_with_query_parser_mutex_with_compare_query_parser(self) -> None:
        module = load_cli_module()
        mocked_settings = Mock()

        with patch.object(module, "get_settings", return_value=mocked_settings):
            with self.assertRaises(SystemExit):
                with contextlib.redirect_stderr(io.StringIO()):
                    module.main(["--with-query-parser", "--compare-query-parser"])

    def test_main_returns_non_zero_when_preflight_query_parser_fails(self) -> None:
        module = load_cli_module()
        mocked_settings = Mock()
        mocked_settings.sample_vault_dir = Path("/tmp/sample-vault")

        with patch.object(module, "get_settings", return_value=mocked_settings):
            with patch.object(
                module,
                "preflight_query_parser",
                side_effect=RuntimeError("Query parser preflight failed: not configured."),
            ):
                with patch.object(module, "run_ask_retrieval_benchmark") as mocked_run_benchmark:
                    with contextlib.redirect_stderr(io.StringIO()):
                        exit_code = module.main(["--with-query-parser"])

        self.assertEqual(exit_code, 1)
        mocked_run_benchmark.assert_not_called()

    def test_branch_pool_size_flag_parsed(self) -> None:
        module = load_cli_module()
        parsed = module._build_arg_parser().parse_args(["--branch-pool-size", "50"])
        self.assertEqual(parsed.branch_pool_size, 50)

    def test_branch_pool_size_default_none(self) -> None:
        module = load_cli_module()
        parsed = module._build_arg_parser().parse_args([])
        self.assertIsNone(parsed.branch_pool_size)

    # ------------------------------------------------------------------
    # Rerank tests (TDD-08 / TASK-075)
    # ------------------------------------------------------------------

    def test_main_rerank_flag_passed_to_benchmark_function(self) -> None:
        module = load_cli_module()
        mocked_settings = Mock()
        mocked_settings.sample_vault_dir = Path("/tmp/sample-vault")

        with patch.object(module, "get_settings", return_value=mocked_settings):
            with patch.object(
                module,
                "run_local_retrieval_preflight",
                return_value=AskRetrievalPreflightResult(
                    status="ok",
                    provider_key="local",
                    provider_name="ollama",
                    model_name="nomic-embed-text",
                    message="ok",
                ),
            ):
                with patch.object(
                    module,
                    "check_rerank_provider_preflight",
                    return_value=AskRetrievalPreflightResult(
                        status="ok",
                        provider_key="huggingface",
                        provider_name="huggingface",
                        model_name="bge-reranker-v2-m3",
                        message="Rerank preflight passed.",
                    ),
                ):
                    with patch.object(
                        module,
                        "run_ask_retrieval_benchmark",
                        return_value={"run_status": "passed"},
                    ) as mocked_run_benchmark:
                        exit_code = module.main(
                            [
                                "--rerank",
                                "--chunking-strategy", "v1_heading",
                                "--output", "/tmp/rerank-test.json",
                            ]
                        )

        self.assertEqual(exit_code, 0)
        mocked_run_benchmark.assert_called_once()
        _, kwargs = mocked_run_benchmark.call_args
        self.assertTrue(kwargs.get("rerank_enabled"))

    def test_main_rerank_flag_uses_default_strategy_when_not_specified(self) -> None:
        module = load_cli_module()
        mocked_settings = Mock()
        mocked_settings.sample_vault_dir = Path("/tmp/sample-vault")

        with patch.object(module, "get_settings", return_value=mocked_settings):
            with patch.object(
                module,
                "run_local_retrieval_preflight",
                return_value=AskRetrievalPreflightResult(
                    status="ok",
                    provider_key="local",
                    provider_name="ollama",
                    model_name="nomic-embed-text",
                    message="ok",
                ),
            ):
                with patch.object(
                    module,
                    "check_rerank_provider_preflight",
                    return_value=AskRetrievalPreflightResult(
                        status="ok",
                        provider_key="huggingface",
                        provider_name="huggingface",
                        model_name="bge-reranker-v2-m3",
                        message="Rerank preflight passed.",
                    ),
                ):
                    with patch.object(
                        module,
                        "run_ask_retrieval_benchmark",
                        return_value={"run_status": "passed"},
                    ) as mocked_run_benchmark:
                        exit_code = module.main(["--rerank", "--output", "/tmp/rerank-default.json"])

        self.assertEqual(exit_code, 0)
        mocked_run_benchmark.assert_called_once()
        _, kwargs = mocked_run_benchmark.call_args
        self.assertTrue(kwargs.get("rerank_enabled"))
        self.assertIsNone(kwargs.get("chunking_strategy"))

    def test_main_compare_rerank_runs_rerank_comparison(self) -> None:
        module = load_cli_module()
        mocked_settings = Mock()
        mocked_settings.sample_vault_dir = Path("/tmp/sample-vault")

        with patch.object(module, "get_settings", return_value=mocked_settings):
            with patch.object(
                module,
                "run_local_retrieval_preflight",
                return_value=AskRetrievalPreflightResult(
                    status="ok",
                    provider_key="local",
                    provider_name="ollama",
                    model_name="nomic-embed-text",
                    message="ok",
                ),
            ):
                with patch.object(
                    module,
                    "check_rerank_provider_preflight",
                    return_value=AskRetrievalPreflightResult(
                        status="ok",
                        provider_key="huggingface",
                        provider_name="huggingface",
                        model_name="bge-reranker-v2-m3",
                        message="Rerank preflight passed.",
                    ),
                ):
                    with patch.object(
                        module,
                        "run_ask_retrieval_benchmark",
                    ) as mocked_run_benchmark:
                        with patch.object(
                            module,
                            "run_ask_retrieval_strategy_comparison",
                        ) as mocked_strategy_comparison:
                            with patch.object(
                                module,
                                "run_ask_retrieval_rerank_comparison",
                                return_value={"run_status": "passed"},
                            ) as mocked_rerank_comparison:
                                exit_code = module.main(
                                    [
                                        "--compare-rerank",
                                        "--output", "/tmp/rerank-ab.json",
                                        "--dataset", "/tmp/ask-benchmark.json",
                                    ]
                                )

        self.assertEqual(exit_code, 0)
        mocked_run_benchmark.assert_not_called()
        mocked_strategy_comparison.assert_not_called()
        mocked_rerank_comparison.assert_called_once()
        _, kwargs = mocked_rerank_comparison.call_args
        self.assertEqual(kwargs["output_path"], Path("/tmp/rerank-ab.json"))
        self.assertEqual(kwargs["dataset_path"], Path("/tmp/ask-benchmark.json"))

    def test_main_rerank_preflight_fails_closed_when_rerank_enabled_and_provider_probe_fails(
        self,
    ) -> None:
        module = load_cli_module()
        mocked_settings = Mock()
        mocked_settings.sample_vault_dir = Path("/tmp/sample-vault")

        with patch.object(module, "get_settings", return_value=mocked_settings):
            with patch.object(
                module,
                "run_local_retrieval_preflight",
                return_value=AskRetrievalPreflightResult(
                    status="ok",
                    provider_key="local",
                    provider_name="ollama",
                    model_name="nomic-embed-text",
                    message="ok",
                ),
            ):
                with patch.object(
                    module,
                    "check_rerank_provider_preflight",
                    return_value=AskRetrievalPreflightResult(
                        status="rerank_provider_unavailable",
                        provider_key=None,
                        provider_name=None,
                        model_name=None,
                        message="Rerank provider probe failed.",
                    ),
                ):
                    with patch.object(
                        module, "run_ask_retrieval_benchmark",
                    ) as mocked_run_benchmark:
                        stderr_buffer = io.StringIO()
                        with contextlib.redirect_stderr(stderr_buffer):
                            exit_code = module.main(
                                ["--rerank", "--output", "/tmp/rerank-fail.json"]
                            )

        self.assertEqual(exit_code, 1)
        mocked_run_benchmark.assert_not_called()
        self.assertIn("Rerank provider probe failed.", stderr_buffer.getvalue())

    def test_main_rerank_and_compare_rerank_given_together_errors(self) -> None:
        module = load_cli_module()
        mocked_settings = Mock()
        mocked_settings.sample_vault_dir = Path("/tmp/sample-vault")

        with patch.object(module, "get_settings", return_value=mocked_settings):
            with patch.object(
                module,
                "run_local_retrieval_preflight",
                return_value=AskRetrievalPreflightResult(
                    status="ok",
                    provider_key="local",
                    provider_name="ollama",
                    model_name="nomic-embed-text",
                    message="ok",
                ),
            ):
                with patch.object(
                    module,
                    "check_rerank_provider_preflight",
                    return_value=AskRetrievalPreflightResult(
                        status="ok",
                        provider_key="huggingface",
                        provider_name="huggingface",
                        model_name="bge-reranker-v2-m3",
                        message="Rerank preflight passed.",
                    ),
                ):
                    stderr_buffer = io.StringIO()
                    with contextlib.redirect_stderr(stderr_buffer):
                        exit_code = module.main(
                            ["--rerank", "--compare-rerank", "--output", "/tmp/conflict.json"]
                        )

        self.assertEqual(exit_code, 1)
        self.assertIn("mutually exclusive", stderr_buffer.getvalue().lower())



if __name__ == "__main__":
    unittest.main()
