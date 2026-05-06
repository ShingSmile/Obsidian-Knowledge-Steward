from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.config import get_settings
from app.contracts.workflow import RetrievalMetadataFilter
from app.indexing.ingest import ingest_vault
from app.retrieval.query_parser import HardFilters, DateFilter, TagFilter
from app.retrieval.sqlite_fts import search_chunks_in_db


class SqliteFTSRetrievalTests(unittest.TestCase):
    def test_search_chunks_supports_natural_language_date_query(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            (vault_path / "日常" / "2023-06").mkdir(parents=True)
            db_path = temp_root / "knowledge_steward.sqlite3"

            (vault_path / "日常" / "2023-06" / "2023-06-05_星期一.md").write_text(
                "# 四、今日总结\n\n"
                "* 有待完成事项\n"
                "\t* 迭代复盘总结\n"
                "\t* 自测相关工作继续推进\n",
                encoding="utf-8",
            )
            (vault_path / "日常" / "2023-06" / "2023-06-06_星期二.md").write_text(
                "# 四、今日总结\n\n"
                "* 有待完成事项\n"
                "\t* 普通跟进事项\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)
            response = search_chunks_in_db(
                db_path,
                "2023-06-05 的今日总结里有哪些待完成事项？",
                limit=5,
            )

            self.assertGreaterEqual(len(response.candidates), 1)
            self.assertEqual(
                response.candidates[0].path,
                "日常/2023-06/2023-06-05_星期一.md",
            )

    def test_search_chunks_supports_natural_language_version_query(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            (vault_path / "日常" / "2023-06").mkdir(parents=True)
            db_path = temp_root / "knowledge_steward.sqlite3"

            (vault_path / "日常" / "2023-06" / "v6.2.5迭代总结.md").write_text(
                "# 二、任务总结\n\n"
                "## 2、优化点\n\n"
                "- 对业务特征积累熟练度，提高阅读代码的效率\n",
                encoding="utf-8",
            )
            (vault_path / "日常" / "2023-06" / "v6.3.0迭代总结.md").write_text(
                "# 二、任务总结\n\n"
                "## 2、优化点\n\n"
                "- 一般性的优化点\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)
            response = search_chunks_in_db(
                db_path,
                "v6.2.5 迭代总结里列了哪些优化点？",
                limit=5,
            )

            self.assertGreaterEqual(len(response.candidates), 1)
            self.assertEqual(
                response.candidates[0].path,
                "日常/2023-06/v6.2.5迭代总结.md",
            )

    def test_search_chunks_reranks_version_hint_before_limit_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            (vault_path / "日常" / "2023-08").mkdir(parents=True)
            db_path = temp_root / "knowledge_steward.sqlite3"

            for index in range(6):
                (vault_path / "日常" / "2023-08" / f"A-{index}-迭代总结.md").write_text(
                    "# 二、任务总结\n\n"
                    "## 2、优化点\n\n"
                    "- 通用优化点\n",
                    encoding="utf-8",
                )

            (vault_path / "日常" / "2023-08" / "Z-v6.2.5迭代总结.md").write_text(
                "# 二、任务总结\n\n"
                "## 2、优化点\n\n"
                "- 目标版本优化点\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)
            response = search_chunks_in_db(
                db_path,
                "v6.2.5 迭代总结里列了哪些优化点？",
                limit=5,
            )

            self.assertEqual(len(response.candidates), 5)
            self.assertEqual(
                response.candidates[0].path,
                "日常/2023-08/Z-v6.2.5迭代总结.md",
            )

    def test_search_chunks_treats_version_hint_as_exact_identifier(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            (vault_path / "日常" / "2023-08").mkdir(parents=True)
            db_path = temp_root / "knowledge_steward.sqlite3"

            (vault_path / "日常" / "2023-08" / "A-v6.2.50迭代总结.md").write_text(
                "# 二、任务总结\n\n"
                "## 2、优化点\n\n"
                "- 错误版本候选\n",
                encoding="utf-8",
            )
            (vault_path / "日常" / "2023-08" / "Z-v6.2.5迭代总结.md").write_text(
                "# 二、任务总结\n\n"
                "## 2、优化点\n\n"
                "- 正确版本候选\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)
            response = search_chunks_in_db(
                db_path,
                "v6.2.5 迭代总结里列了哪些优化点？",
                limit=5,
            )

            self.assertGreaterEqual(len(response.candidates), 1)
            self.assertEqual(
                response.candidates[0].path,
                "日常/2023-08/Z-v6.2.5迭代总结.md",
            )

    def test_search_chunks_uses_hint_only_rescue_when_natural_language_terms_do_not_cooccur(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            (vault_path / "日常" / "2023-08").mkdir(parents=True)
            db_path = temp_root / "knowledge_steward.sqlite3"

            (vault_path / "日常" / "2023-08" / "v6.4.0复盘总结.md").write_text(
                "# 一、周报及任务汇总\n\n"
                "## 整体回顾\n\n"
                "- 最后的多商行登录需求有点超时\n",
                encoding="utf-8",
            )
            (vault_path / "日常" / "2023-08" / "其他复盘总结.md").write_text(
                "# 一、周报及任务汇总\n\n"
                "## 整体回顾\n\n"
                "- 一般事项\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)
            response = search_chunks_in_db(
                db_path,
                "v6.4.0 复盘总结里，整体回顾提到什么任务有点超时？",
                limit=5,
            )

            self.assertGreaterEqual(len(response.candidates), 1)
            self.assertEqual(
                response.candidates[0].path,
                "日常/2023-08/v6.4.0复盘总结.md",
            )

    def test_search_chunks_reranks_hint_rescue_rows_with_remaining_query_terms(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            (vault_path / "日常" / "2023-08").mkdir(parents=True)
            db_path = temp_root / "knowledge_steward.sqlite3"

            (vault_path / "日常" / "2023-08" / "v6.4.0复盘总结.md").write_text(
                "# 一、周报及任务汇总\n\n"
                "## 整体回顾\n\n"
                "- 多商行登录需求有点超时\n",
                encoding="utf-8",
            )
            (vault_path / "日常" / "2023-08" / "v6.4.0迭代任务.md").write_text(
                "# 一、账号多商行登录\n\n"
                "## （一）需求分析\n\n"
                "* 档主手机号校验\n"
                "\t* 校验逻辑\n"
                "\t\t* 在本商行不能重复\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)
            response = search_chunks_in_db(
                db_path,
                "v6.4.0 迭代任务里，档主手机号校验的基础校验逻辑有哪些？",
                limit=5,
            )

            self.assertGreaterEqual(len(response.candidates), 1)
            self.assertEqual(
                response.candidates[0].path,
                "日常/2023-08/v6.4.0迭代任务.md",
            )

    def test_search_chunks_does_not_prune_hint_only_target_before_reranking(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            (vault_path / "日常" / "2023-08").mkdir(parents=True)
            db_path = temp_root / "knowledge_steward.sqlite3"

            for index in range(60):
                (vault_path / "日常" / "2023-08" / f"A-{index:02d}-迭代总结.md").write_text(
                    "# 二、任务总结\n\n"
                    "## 2、优化点\n\n"
                    "- 通用优化点\n",
                    encoding="utf-8",
                )

            (vault_path / "日常" / "2023-08" / "Z-v6.2.5迭代总结.md").write_text(
                "# 二、任务总结\n\n"
                "## 2、优化点\n\n"
                "- 目标版本优化点\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)
            response = search_chunks_in_db(
                db_path,
                "v6.2.5 迭代总结里列了哪些优化点？",
                limit=5,
            )

            self.assertEqual(len(response.candidates), 5)
            self.assertEqual(
                response.candidates[0].path,
                "日常/2023-08/Z-v6.2.5迭代总结.md",
            )

    def test_search_chunks_treats_date_hint_as_exact_identifier(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            (vault_path / "日常" / "2023-06").mkdir(parents=True)
            db_path = temp_root / "knowledge_steward.sqlite3"

            (vault_path / "日常" / "2023-06" / "A-2023-06-05backup.md").write_text(
                "# 四、今日总结\n\n"
                "* 有待完成事项\n"
                "\t* 错误日期候选\n",
                encoding="utf-8",
            )
            (vault_path / "日常" / "2023-06" / "Z-2023-06-05.md").write_text(
                "# 四、今日总结\n\n"
                "* 有待完成事项\n"
                "\t* 正确日期候选\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)
            response = search_chunks_in_db(
                db_path,
                "2023-06-05 的今日总结里有哪些待完成事项？",
                limit=5,
            )

            self.assertGreaterEqual(len(response.candidates), 1)
            self.assertEqual(
                response.candidates[0].path,
                "日常/2023-06/Z-2023-06-05.md",
            )

    def test_search_chunks_supports_identifier_only_date_query(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            (vault_path / "日常" / "2023-06").mkdir(parents=True)
            db_path = temp_root / "knowledge_steward.sqlite3"

            (vault_path / "日常" / "2023-06" / "2023-06-05_星期一.md").write_text(
                "# 四、今日总结\n\n"
                "* 待办记录\n",
                encoding="utf-8",
            )
            (vault_path / "日常" / "2023-06" / "2023-06-06_星期二.md").write_text(
                "# 四、今日总结\n\n"
                "* 其他记录\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)
            response = search_chunks_in_db(
                db_path,
                "2023-06-05",
                limit=5,
            )

            self.assertGreaterEqual(len(response.candidates), 1)
            self.assertEqual(
                response.candidates[0].path,
                "日常/2023-06/2023-06-05_星期一.md",
            )

    def test_search_chunks_supports_identifier_only_version_query(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            (vault_path / "日常" / "2023-06").mkdir(parents=True)
            db_path = temp_root / "knowledge_steward.sqlite3"

            (vault_path / "日常" / "2023-06" / "v6.2.5迭代总结.md").write_text(
                "# 二、任务总结\n\n"
                "## 2、优化点\n\n"
                "- 目标版本优化点\n",
                encoding="utf-8",
            )
            (vault_path / "日常" / "2023-06" / "v6.3.0迭代总结.md").write_text(
                "# 二、任务总结\n\n"
                "## 2、优化点\n\n"
                "- 其他版本优化点\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)
            response = search_chunks_in_db(
                db_path,
                "v6.2.5",
                limit=5,
            )

            self.assertGreaterEqual(len(response.candidates), 1)
            self.assertEqual(
                response.candidates[0].path,
                "日常/2023-06/v6.2.5迭代总结.md",
            )

    def test_search_chunks_returns_standard_candidates_with_metadata_filter(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            (vault_path / "Daily").mkdir(parents=True)
            (vault_path / "Notes").mkdir(parents=True)
            db_path = temp_root / "knowledge_steward.sqlite3"

            (vault_path / "Daily" / "2026-03-14.md").write_text(
                "# 2026-03-14\n\n# 一、工作任务\n\n- [ ] Roadmap tasks\n\n# 四、今日总结\n\nRoadmap wrap-up.\n",
                encoding="utf-8",
            )
            (vault_path / "Notes" / "Roadmap.md").write_text(
                "# Roadmap\n\nThe roadmap details live here.\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)
            response = search_chunks_in_db(
                db_path,
                "roadmap",
                limit=5,
                metadata_filter=RetrievalMetadataFilter(
                    note_types=["DAILY_NOTE"],
                    template_families=["daily_cn_template"],
                ),
            )

            self.assertFalse(response.fallback_used)
            self.assertGreaterEqual(len(response.candidates), 1)
            self.assertEqual(response.requested_filters.note_types, ["daily_note"])
            self.assertEqual(response.effective_filters.template_families, ["daily_cn_template"])
            self.assertTrue(all(candidate.chunk_id for candidate in response.candidates))
            self.assertTrue(all(candidate.path.endswith(".md") for candidate in response.candidates))
            self.assertTrue(all(candidate.score >= 0 for candidate in response.candidates))
            self.assertTrue(all(candidate.snippet for candidate in response.candidates))
            self.assertTrue(all(candidate.text for candidate in response.candidates))
            self.assertTrue(all(candidate.retrieval_source == "sqlite_fts" for candidate in response.candidates))
            self.assertTrue(any("[Roadmap]" in candidate.snippet for candidate in response.candidates))
            self.assertTrue(all(candidate.note_type == "daily_note" for candidate in response.candidates))
            self.assertTrue(
                all(candidate.template_family == "daily_cn_template" for candidate in response.candidates)
            )
            self.assertEqual(
                {candidate.path for candidate in response.candidates},
                {"Daily/2026-03-14.md"},
            )

    def test_search_chunks_supports_path_prefix_filter(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            (vault_path / "Alpha").mkdir(parents=True)
            (vault_path / "Beta").mkdir(parents=True)
            db_path = temp_root / "knowledge_steward.sqlite3"

            (vault_path / "Alpha" / "Alpha.md").write_text(
                "# Alpha\n\nPlan the next retrieval iteration.\n",
                encoding="utf-8",
            )
            (vault_path / "Beta" / "Beta.md").write_text(
                "# Beta\n\nPlan the next retrieval iteration.\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)
            response = search_chunks_in_db(
                db_path,
                "Plan",
                limit=5,
                metadata_filter=RetrievalMetadataFilter(
                    path_prefixes=["Alpha/"],
                ),
            )

            self.assertFalse(response.fallback_used)
            self.assertEqual(len(response.candidates), 1)
            self.assertEqual(response.candidates[0].path, "Alpha/Alpha.md")

    def test_search_chunks_normalizes_absolute_path_prefix_filter(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            (vault_path / "Alpha").mkdir(parents=True)
            (vault_path / "Beta").mkdir(parents=True)
            db_path = temp_root / "knowledge_steward.sqlite3"

            (vault_path / "Alpha" / "Alpha.md").write_text(
                "# Alpha\n\nPlan the next retrieval iteration.\n",
                encoding="utf-8",
            )
            (vault_path / "Beta" / "Beta.md").write_text(
                "# Beta\n\nPlan the next retrieval iteration.\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)
            settings = replace(get_settings(), sample_vault_dir=vault_path)
            response = search_chunks_in_db(
                db_path,
                "Plan",
                limit=5,
                metadata_filter=RetrievalMetadataFilter(
                    path_prefixes=[str((vault_path / "Alpha").resolve())],
                ),
                settings=settings,
            )

            self.assertFalse(response.fallback_used)
            self.assertEqual(len(response.candidates), 1)
            self.assertEqual(response.candidates[0].path, "Alpha/Alpha.md")

    def test_search_chunks_falls_back_when_metadata_filter_is_too_strict(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            vault_path.mkdir()
            db_path = temp_root / "knowledge_steward.sqlite3"

            (vault_path / "Roadmap.md").write_text(
                "# Roadmap\n\nPlan the next retrieval iteration.\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)
            response = search_chunks_in_db(
                db_path,
                "Roadmap",
                limit=3,
                metadata_filter=RetrievalMetadataFilter(note_types=["summary_note"]),
            )

            self.assertTrue(response.fallback_used)
            self.assertEqual(response.fallback_reason, "metadata_filters_too_strict")
            self.assertEqual(response.requested_filters.note_types, ["summary_note"])
            self.assertTrue(response.effective_filters.is_empty())
            self.assertEqual(len(response.candidates), 1)
            self.assertEqual(response.candidates[0].path, "Roadmap.md")

    def test_search_chunks_normalizes_punctuation_and_rejects_blank_query(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            vault_path.mkdir()
            db_path = temp_root / "knowledge_steward.sqlite3"

            (vault_path / "Roadmap.md").write_text(
                "# Roadmap\n\nPlan the next retrieval iteration.\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)
            response = search_chunks_in_db(db_path, "Roadmap!!!", limit=3)

            self.assertEqual(len(response.candidates), 1)
            self.assertEqual(response.candidates[0].path, "Roadmap.md")

            with self.assertRaises(ValueError):
                search_chunks_in_db(db_path, "   ", limit=3)


class SqliteFTSRawQueryForFTSTests(unittest.TestCase):
    """TDD-02: raw_query_for_fts threading through sqlite_fts."""

    def test_fts_uses_raw_query_for_hint_when_provided(self) -> None:
        """raw_query_for_fts is used as effective raw query for hint extraction."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            vault_path.mkdir()
            db_path = temp_root / "knowledge_steward.sqlite3"
            (vault_path / "Note.md").write_text(
                "# Note\n\nWork tasks for the day.\n",
                encoding="utf-8",
            )
            ingest_vault(vault_path=vault_path, db_path=db_path)

            with (
                patch("app.retrieval.sqlite_fts._normalize_query", return_value='"work"') as mock_norm,
                patch("app.retrieval.sqlite_fts._extract_query_hints", return_value=[]) as mock_extract,
            ):
                search_chunks_in_db(
                    db_path,
                    "工作任务",
                    limit=5,
                    raw_query_for_fts="2023-06-05 工作任务",
                )

                self.assertEqual(mock_norm.call_count, 1)
                args, _ = mock_norm.call_args
                self.assertEqual(args[1], "2023-06-05 工作任务")

                self.assertEqual(mock_extract.call_count, 1)
                extract_args, _ = mock_extract.call_args
                self.assertEqual(extract_args[0], "2023-06-05 工作任务")

    def test_fts_falls_back_to_query_when_raw_is_none(self) -> None:
        """When raw_query_for_fts is None, original query is used unchanged."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            vault_path.mkdir()
            db_path = temp_root / "knowledge_steward.sqlite3"
            (vault_path / "Note.md").write_text(
                "# Note\n\nWork tasks for the day.\n",
                encoding="utf-8",
            )
            ingest_vault(vault_path=vault_path, db_path=db_path)

            with (
                patch("app.retrieval.sqlite_fts._normalize_query", return_value='"work"') as mock_norm,
                patch("app.retrieval.sqlite_fts._extract_query_hints", return_value=[]) as mock_extract,
            ):
                search_chunks_in_db(
                    db_path,
                    "工作任务",
                    limit=5,
                    raw_query_for_fts=None,
                )

                self.assertEqual(mock_norm.call_count, 1)
                args, _ = mock_norm.call_args
                self.assertEqual(args[1], "工作任务")

                self.assertEqual(mock_extract.call_count, 1)
                extract_args, _ = mock_extract.call_args
                self.assertEqual(extract_args[0], "工作任务")


class SqliteFTSRetrievalHardFilterTests(unittest.TestCase):
    """Tests for the hard_filters parameter on v1 FTS retrieval."""

    def test_hard_filters_none_sql_identical_to_no_hard_filters(self) -> None:
        """"Verify that hard_filters=None returns exactly the same results as not passing hard_filters."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            (vault_path / "Alpha").mkdir(parents=True)
            (vault_path / "Beta").mkdir(parents=True)
            db_path = temp_root / "knowledge_steward.sqlite3"

            (vault_path / "Alpha" / "Alpha.md").write_text(
                "# Alpha\n\nAlpha content for testing.\n",
                encoding="utf-8",
            )
            (vault_path / "Beta" / "Beta.md").write_text(
                "# Beta\n\nBeta content for testing.\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)

            response_without = search_chunks_in_db(db_path, "testing", limit=5)
            response_with_none = search_chunks_in_db(db_path, "testing", limit=5, hard_filters=None)

            self.assertEqual(len(response_without.candidates), len(response_with_none.candidates))
            if response_without.candidates:
                self.assertEqual(
                    response_without.candidates[0].path,
                    response_with_none.candidates[0].path,
                )

    def test_hard_filter_date_returns_correct_subset(self) -> None:
        """Verify that date hard filter returns only notes within the date range."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            (vault_path / "Daily").mkdir(parents=True)
            db_path = temp_root / "knowledge_steward.sqlite3"

            # Use daily_cn_template trigger to ensure notes get daily_note classification
            # and daily_note_date is populated from the filename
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

            ingest_vault(vault_path=vault_path, db_path=db_path)

            # Filter for notes on or after 2026-04-01
            hard_filters = HardFilters(
                date=DateFilter(**{"from": "2026-04-01"}),
            )
            # Use a term that matches all daily notes
            response = search_chunks_in_db(
                db_path,
                "Summary",
                limit=10,
                hard_filters=hard_filters,
            )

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

            daily_content = (
                "# 一、工作任务\n\n- [ ] Roadmap task\n\n# 四、今日总结\n\nRoadmap summary.\n"
            )
            (vault_path / "Daily" / "2026-03-14.md").write_text(
                "# 2026-03-14\n\n" + daily_content,
                encoding="utf-8",
            )
            (vault_path / "Notes" / "Roadmap.md").write_text(
                "# Roadmap\n\nRoadmap details live here.\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)

            hard_filters = HardFilters(
                note_type=["daily_note"],
            )
            response = search_chunks_in_db(
                db_path,
                "Roadmap",
                limit=5,
                hard_filters=hard_filters,
            )

            self.assertFalse(response.fallback_used)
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

            (vault_path / "NoteA.md").write_text(
                "# NoteA\n\nNoteA content for tags test\n",
                encoding="utf-8",
            )
            (vault_path / "NoteB.md").write_text(
                "# NoteB\n\nNoteB content for tags test\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)

            # Directly set tags_json on the notes for testing
            from app.indexing.store import connect_sqlite
            conn = connect_sqlite(db_path)
            conn.execute("UPDATE note SET tags_json = ? WHERE path = ?",
                         (json.dumps(["tag1", "tag2"]), "NoteA.md"))
            conn.execute("UPDATE note SET tags_json = ? WHERE path = ?",
                         (json.dumps(["tag1"]), "NoteB.md"))
            conn.commit()
            conn.close()

            hard_filters = HardFilters(
                tags=TagFilter(values=["tag1", "tag2"], match_mode="all"),
            )
            response = search_chunks_in_db(
                db_path,
                "tags test",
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

            (vault_path / "NoteA.md").write_text(
                "# NoteA\n\nNoteA content for tags test\n",
                encoding="utf-8",
            )
            (vault_path / "NoteB.md").write_text(
                "# NoteB\n\nNoteB content for tags test\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)

            from app.indexing.store import connect_sqlite
            conn = connect_sqlite(db_path)
            conn.execute("UPDATE note SET tags_json = ? WHERE path = ?",
                         (json.dumps(["tag1", "tag2"]), "NoteA.md"))
            conn.execute("UPDATE note SET tags_json = ? WHERE path = ?",
                         (json.dumps(["tag3"]), "NoteB.md"))
            conn.commit()
            conn.close()

            hard_filters = HardFilters(
                tags=TagFilter(values=["tag2", "tag3"], match_mode="any"),
            )
            response = search_chunks_in_db(
                db_path,
                "tags test",
                limit=5,
                hard_filters=hard_filters,
                allow_filter_fallback=False,
            )

            matched_paths = {c.path for c in response.candidates}
            self.assertIn("NoteA.md", matched_paths)
            self.assertIn("NoteB.md", matched_paths)

    def test_fts_date_filter_matches_non_daily_note_in_range(self) -> None:
        """Non-daily note (daily_note_date=NULL) with updated_at timestamp matches single-day date range."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            vault_path.mkdir()
            db_path = temp_root / "knowledge_steward.sqlite3"

            (vault_path / "Note.md").write_text(
                "# Note\n\nContent for date filter test.\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)

            # Manually set daily_note_date=NULL and updated_at with timestamp
            from app.indexing.store import connect_sqlite
            conn = connect_sqlite(db_path)
            conn.execute(
                "UPDATE note SET daily_note_date = NULL, updated_at = ? WHERE path = ?",
                ("2023-06-05 14:32:11", "Note.md"),
            )
            conn.commit()
            conn.close()

            hard_filters = HardFilters(
                date=DateFilter(**{"from": "2023-06-05", "to": "2023-06-05"}),
            )
            response = search_chunks_in_db(
                db_path,
                "date filter test",
                limit=5,
                hard_filters=hard_filters,
                allow_filter_fallback=False,
            )

            self.assertGreaterEqual(len(response.candidates), 1)
            self.assertEqual(response.candidates[0].path, "Note.md")

    def test_hint_rows_with_date_hard_filter_returns_target(self) -> None:
        """Regression: hint + hard_filter param ordering must match SQL placeholders.

        When both hint clauses (triggered by date-like query terms) and
        hard_filters.date are present, the params list must bind in the same
        order as the WHERE clause: filter → hint → hard_filter.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            vault_path = temp_root / "vault"
            vault_path.mkdir()
            db_path = temp_root / "knowledge_steward.sqlite3"

            (vault_path / "target.md").write_text(
                "# Target\n\nContent for 2023-10-18 work log.\n",
                encoding="utf-8",
            )
            (vault_path / "noise.md").write_text(
                "# Noise\n\nUnrelated content about 2022-01-01.\n",
                encoding="utf-8",
            )

            ingest_vault(vault_path=vault_path, db_path=db_path)

            # Manually set daily_note_date on the target note
            from app.indexing.store import connect_sqlite

            conn = connect_sqlite(db_path)
            conn.execute(
                "UPDATE note SET daily_note_date = ?, updated_at = ? WHERE path = ?",
                ("2023-10-18", "2023-10-18 10:00:00", "target.md"),
            )
            # Set noise to a different date so hard_filter excludes it
            conn.execute(
                "UPDATE note SET daily_note_date = ?, updated_at = ? WHERE path = ?",
                ("2022-01-01", "2022-01-01 10:00:00", "noise.md"),
            )
            conn.commit()
            conn.close()

            hard_filters = HardFilters(
                date=DateFilter(**{"from": "2023-10-18", "to": "2023-10-18"}),
            )
            response = search_chunks_in_db(
                db_path,
                "2023-10-18 work log",
                limit=5,
                hard_filters=hard_filters,
                allow_filter_fallback=False,
            )

            self.assertGreaterEqual(len(response.candidates), 1,
                                    "hint + hard_filter combo must return target note")
            self.assertEqual(response.candidates[0].path, "target.md")


if __name__ == "__main__":
    unittest.main()
