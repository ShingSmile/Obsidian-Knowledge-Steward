from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from app.config import get_settings
from app.contracts.workflow import RetrievalSearchResponse, RetrievedChunkCandidate
from app.tools.ask_tools import execute_find_backlinks, execute_search_notes


def _candidate(
    *,
    heading_path: str | None = "Roadmap > First",
    local_heading_path: str | None = "Roadmap > Second",
) -> RetrievedChunkCandidate:
    return RetrievedChunkCandidate(
        retrieval_source="hybrid_rrf",
        chunking_strategy="v2_section_chunk",
        chunk_id="chunk-1",
        note_id="note-1",
        path="Roadmap.md",
        title="Roadmap",
        heading_path=heading_path,
        local_heading_path=local_heading_path,
        note_type="note",
        template_family="default",
        daily_note_date=None,
        source_mtime_ns=1,
        start_line=1,
        end_line=3,
        score=1.0,
        snippet="second sibling evidence",
        text="second sibling evidence",
    )


class AskToolsTests(unittest.TestCase):
    def test_search_notes_result_heading_path_uses_local_heading_when_available(
        self,
    ) -> None:
        settings = get_settings()
        response = RetrievalSearchResponse(candidates=[_candidate()])

        with patch(
            "app.tools.ask_tools.search_retrieval_in_db",
            return_value=response,
        ):
            result = execute_search_notes(
                {"query": "second sibling", "limit": 3},
                settings=settings,
            )

        self.assertTrue(result.ok)
        self.assertEqual(
            result.data["results"][0]["heading_path"],
            "Roadmap > Second",
        )

    def test_find_backlinks_result_heading_path_uses_local_heading_when_available(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault_path = Path(temp_dir) / "vault"
            vault_path.mkdir()
            db_path = Path(temp_dir) / "knowledge_steward.sqlite3"
            (vault_path / "Roadmap.md").write_text("# Roadmap\n", encoding="utf-8")
            settings = replace(
                get_settings(),
                sample_vault_dir=vault_path,
                index_db_path=db_path,
            )
            backlink = SimpleNamespace(
                source_path="Source.md",
                chunk_id="chunk-1",
                heading_path="Roadmap > First",
                local_heading_path="Roadmap > Second",
                start_line=1,
                end_line=3,
                link_text="Roadmap",
            )

            with patch(
                "app.tools.ask_tools.collect_verified_backlinks",
                return_value=([backlink], {"candidate_count": 1, "verified_candidate_count": 1}),
            ):
                result = execute_find_backlinks(
                    {"note_path": "Roadmap.md"},
                    settings=settings,
                )

        self.assertTrue(result.ok)
        self.assertEqual(
            result.data["backlinks"][0]["heading_path"],
            "Roadmap > Second",
        )


if __name__ == "__main__":
    unittest.main()
