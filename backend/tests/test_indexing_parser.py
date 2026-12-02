from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from app.indexing.models import SectionChunkingConfig
from app.indexing.parser import parse_markdown_note


class IndexingParserTests(unittest.TestCase):
    def test_section_chunking_config_defaults_match_v2_surface(self) -> None:
        config = SectionChunkingConfig()

        self.assertEqual(config.section_min_chars, 300)
        self.assertEqual(config.section_max_chars, 1500)
        self.assertEqual(config.chunk_min_chars, 150)
        self.assertEqual(config.chunk_max_chars, 750)
        self.assertEqual(config.chunk_overlap_chars, 40)

    def test_section_chunking_config_validates_range_ordering(self) -> None:
        with self.assertRaises(ValueError):
            SectionChunkingConfig(section_min_chars=1501, section_max_chars=1500)
        with self.assertRaises(ValueError):
            SectionChunkingConfig(chunk_min_chars=751, chunk_max_chars=750)
        with self.assertRaises(ValueError):
            SectionChunkingConfig(chunk_overlap_chars=750, chunk_max_chars=750)

    def test_parse_markdown_note_builds_v2_sections_and_chunks_with_metadata(self) -> None:
        markdown = """# Project

Intro paragraph.

## Login

Login overview.

- first login item
- second login item

## Billing

Billing overview.
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / "Project.md"
            note_path.write_text(markdown, encoding="utf-8")

            parsed_note = parse_markdown_note(
                note_path,
                section_chunking_config=SectionChunkingConfig(
                    section_min_chars=20,
                    section_max_chars=240,
                    chunk_min_chars=30,
                    chunk_max_chars=80,
                ),
            )

        self.assertGreaterEqual(len(parsed_note.sections_v2), 2)
        self.assertGreaterEqual(len(parsed_note.chunks_v2), 2)
        self.assertNotIn(
            "Project",
            {section.heading_path for section in parsed_note.sections_v2},
        )

        login_section = next(
            section
            for section in parsed_note.sections_v2
            if section.heading_path == "Project > Login"
        )
        self.assertTrue(login_section.section_id)
        self.assertEqual(login_section.heading_level, 2)
        self.assertEqual(login_section.parent_heading_path, "Project")
        self.assertIsNone(login_section.parent_section_id)
        self.assertGreater(login_section.char_count, 0)
        self.assertGreaterEqual(login_section.start_line, 1)
        self.assertGreaterEqual(login_section.end_line, login_section.start_line)
        self.assertIn("Intro paragraph.", login_section.text)
        self.assertEqual(login_section.member_heading_paths, ["Project > Login"])
        self.assertEqual(login_section.source_heading_path, "Project > Login")

        login_chunks = [
            chunk for chunk in parsed_note.chunks_v2 if chunk.section_id == login_section.section_id
        ]
        self.assertGreaterEqual(len(login_chunks), 1)
        self.assertTrue(all(chunk.chunk_id for chunk in login_chunks))
        self.assertTrue(all(chunk.heading_path == "Project > Login" for chunk in login_chunks))
        self.assertTrue(all(chunk.char_count > 0 for chunk in login_chunks))
        self.assertTrue(all(chunk.local_heading_path == chunk.heading_path for chunk in login_chunks))
        self.assertEqual(login_chunks[0].overlap_prefix_chars, 0)
        self.assertTrue(all(0 <= chunk.overlap_prefix_chars <= 40 for chunk in login_chunks))

    def test_v2_sections_never_merge_across_parent_heading_boundaries(self) -> None:
        markdown = """# Project

## Login

short login text

# Archive

## Payment

short payment text
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / "Boundaries.md"
            note_path.write_text(markdown, encoding="utf-8")

            parsed_note = parse_markdown_note(
                note_path,
                section_chunking_config=SectionChunkingConfig(
                    section_min_chars=200,
                    section_max_chars=400,
                    chunk_min_chars=20,
                    chunk_max_chars=120,
                ),
            )

        section_texts = [section.text for section in parsed_note.sections_v2]
        self.assertFalse(
            any("short login text" in text and "short payment text" in text for text in section_texts)
        )
        self.assertIn(
            "Project > Login",
            {section.heading_path for section in parsed_note.sections_v2},
        )
        self.assertIn(
            "Archive > Payment",
            {section.heading_path for section in parsed_note.sections_v2},
        )

    def test_v2_member_heading_paths_preserve_merged_sibling_order(self) -> None:
        markdown = """# Project

## First

first body

## Second

second body

## Third

third body
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / "MergedMembers.md"
            note_path.write_text(markdown, encoding="utf-8")

            parsed_note = parse_markdown_note(
                note_path,
                section_chunking_config=SectionChunkingConfig(
                    section_min_chars=1000,
                    section_max_chars=2000,
                    chunk_min_chars=20,
                    chunk_max_chars=500,
                ),
            )

        self.assertEqual(len(parsed_note.sections_v2), 1)
        merged_section = parsed_note.sections_v2[0]
        self.assertEqual(merged_section.heading_path, "Project > First")
        self.assertEqual(
            merged_section.member_heading_paths,
            ["Project > First", "Project > Second", "Project > Third"],
        )
        self.assertEqual(merged_section.source_heading_path, "Project > First")

    def test_v2_member_heading_paths_preserve_two_way_merge_order(self) -> None:
        markdown = """# Project

## First

first body

## Second

second body
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / "MergedTwoMembers.md"
            note_path.write_text(markdown, encoding="utf-8")

            parsed_note = parse_markdown_note(
                note_path,
                section_chunking_config=SectionChunkingConfig(
                    section_min_chars=1000,
                    section_max_chars=2000,
                    chunk_min_chars=20,
                    chunk_max_chars=500,
                ),
            )

        self.assertEqual(len(parsed_note.sections_v2), 1)
        self.assertEqual(
            parsed_note.sections_v2[0].member_heading_paths,
            ["Project > First", "Project > Second"],
        )

    def test_v2_preamble_section_has_no_member_or_local_heading(self) -> None:
        markdown = """Loose note text before any heading.

Still part of the preamble.
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / "Preamble.md"
            note_path.write_text(markdown, encoding="utf-8")

            parsed_note = parse_markdown_note(
                note_path,
                section_chunking_config=SectionChunkingConfig(
                    section_min_chars=20,
                    section_max_chars=2000,
                    chunk_min_chars=20,
                    chunk_max_chars=500,
                ),
            )

        self.assertEqual(len(parsed_note.sections_v2), 1)
        preamble_section = parsed_note.sections_v2[0]
        self.assertIsNone(preamble_section.heading_path)
        self.assertEqual(preamble_section.member_heading_paths, [])
        self.assertIsNone(preamble_section.source_heading_path)
        self.assertTrue(parsed_note.chunks_v2)
        self.assertTrue(all(chunk.local_heading_path is None for chunk in parsed_note.chunks_v2))

    def test_v2_chunk_local_heading_uses_anchor_sibling_in_merged_section(self) -> None:
        markdown = """# Project

## First

first body has enough detail to form the first retrieval unit.

## Second

second anchor body has enough detail to form another retrieval unit.
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / "MergedLocalHeading.md"
            note_path.write_text(markdown, encoding="utf-8")

            parsed_note = parse_markdown_note(
                note_path,
                section_chunking_config=SectionChunkingConfig(
                    section_min_chars=1000,
                    section_max_chars=2000,
                    chunk_min_chars=30,
                    chunk_max_chars=500,
                ),
            )

        self.assertEqual(len(parsed_note.sections_v2), 1)
        merged_section = parsed_note.sections_v2[0]
        self.assertEqual(merged_section.heading_path, "Project > First")

        second_chunk = next(
            chunk
            for chunk in parsed_note.chunks_v2
            if "second anchor body" in chunk.text
        )
        self.assertEqual(second_chunk.heading_path, "Project > First")
        self.assertEqual(second_chunk.local_heading_path, "Project > Second")

    def test_v2_chunking_splits_oversized_block_without_marking_oversized(self) -> None:
        oversized_paragraph = " ".join(["oversized"] * 40)
        markdown = f"""# Project

## Long Section

{oversized_paragraph}
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / "Oversized.md"
            note_path.write_text(markdown, encoding="utf-8")

            parsed_note = parse_markdown_note(
                note_path,
                section_chunking_config=SectionChunkingConfig(
                    section_min_chars=20,
                    section_max_chars=120,
                    chunk_min_chars=20,
                    chunk_max_chars=80,
                    chunk_overlap_chars=40,
                ),
            )

        long_sections = [
            section
            for section in parsed_note.sections_v2
            if section.source_heading_path == "Project > Long Section"
        ]
        long_section_ids = {section.section_id for section in long_sections}
        long_chunks = [
            chunk for chunk in parsed_note.chunks_v2 if chunk.section_id in long_section_ids
        ]
        paragraph_chunks = [chunk for chunk in long_chunks if "oversized" in chunk.text]

        self.assertGreaterEqual(len(paragraph_chunks), 2)
        self.assertTrue(all(not chunk.is_oversized for chunk in paragraph_chunks))
        self.assertTrue(all(chunk.char_count <= 120 for chunk in paragraph_chunks))
        self.assertTrue(all(0 <= chunk.overlap_prefix_chars <= 40 for chunk in paragraph_chunks))
        self.assertTrue(any(chunk.overlap_prefix_chars == 40 for chunk in paragraph_chunks))

    def test_v2_chunk_overlap_is_section_local(self) -> None:
        first_paragraph = "alpha " * 18
        second_paragraph = "bravo " * 18
        other_first = "charlie " * 18
        other_second = "delta " * 18
        markdown = f"""# Project

## First Section

{first_paragraph.strip()}

{second_paragraph.strip()}

## Second Section

{other_first.strip()}

{other_second.strip()}
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / "Overlap.md"
            note_path.write_text(markdown, encoding="utf-8")

            parsed_note = parse_markdown_note(
                note_path,
                section_chunking_config=SectionChunkingConfig(
                    section_min_chars=20,
                    section_max_chars=2000,
                    chunk_min_chars=40,
                    chunk_max_chars=500,
                    chunk_overlap_chars=40,
                ),
            )

        first_section = next(
            section
            for section in parsed_note.sections_v2
            if section.heading_path == "Project > First Section"
        )
        first_chunks = [
            chunk for chunk in parsed_note.chunks_v2 if chunk.section_id == first_section.section_id
        ]
        self.assertGreaterEqual(len(first_chunks), 2)
        self.assertEqual(first_chunks[0].overlap_prefix_chars, 0)
        self.assertEqual(first_chunks[1].overlap_prefix_chars, 40)
        self.assertTrue(first_chunks[1].text.startswith(first_chunks[0].text[-40:]))
        self.assertGreater(first_chunks[1].start_line, 0)
        self.assertGreaterEqual(first_chunks[1].end_line, first_chunks[1].start_line)

        second_section = next(
            section
            for section in parsed_note.sections_v2
            if section.heading_path == "Project > Second Section"
        )
        second_chunks = [
            chunk for chunk in parsed_note.chunks_v2 if chunk.section_id == second_section.section_id
        ]
        self.assertGreaterEqual(len(second_chunks), 2)
        self.assertEqual(second_chunks[0].overlap_prefix_chars, 0)
        self.assertFalse(second_chunks[0].text.startswith(first_chunks[-1].text[-40:]))

    def test_v2_large_section_without_child_candidates_splits_into_pseudo_sections(self) -> None:
        paragraphs = [
            "alpha " * 18,
            "bravo " * 18,
            "charlie " * 18,
        ]
        markdown = f"""# Project

## Long Section

{paragraphs[0].strip()}

{paragraphs[1].strip()}

{paragraphs[2].strip()}

## Next Section

next body
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / "PseudoSections.md"
            note_path.write_text(markdown, encoding="utf-8")

            parsed_note = parse_markdown_note(
                note_path,
                section_chunking_config=SectionChunkingConfig(
                    section_min_chars=20,
                    section_max_chars=160,
                    chunk_min_chars=20,
                    chunk_max_chars=500,
                ),
            )

        pseudo_sections = [
            section
            for section in parsed_note.sections_v2
            if section.source_heading_path == "Project > Long Section"
        ]
        self.assertGreaterEqual(len(pseudo_sections), 2)
        self.assertTrue(all(section.is_pseudo for section in pseudo_sections))
        self.assertEqual(
            [section.pseudo_ordinal for section in pseudo_sections],
            list(range(len(pseudo_sections))),
        )
        self.assertTrue(
            all(section.heading_path == "Project > Long Section" for section in pseudo_sections)
        )
        self.assertTrue(
            all(
                section.member_heading_paths == ["Project > Long Section"]
                for section in pseudo_sections
            )
        )
        self.assertFalse(any("next body" in section.text for section in pseudo_sections))

    def test_v2_chunking_starts_new_chunk_after_minimum_is_reached(self) -> None:
        markdown = """# Project

## Detail

First paragraph has enough detail to stand as its own retrieval unit.

Second paragraph should not be merged only because the max budget still has room.
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / "ChunkMin.md"
            note_path.write_text(markdown, encoding="utf-8")

            parsed_note = parse_markdown_note(
                note_path,
                section_chunking_config=SectionChunkingConfig(
                    section_min_chars=20,
                    section_max_chars=400,
                    chunk_min_chars=30,
                    chunk_max_chars=240,
                ),
            )

        detail_section = next(
            section for section in parsed_note.sections_v2 if section.heading_path == "Project > Detail"
        )
        detail_chunks = [
            chunk for chunk in parsed_note.chunks_v2 if chunk.section_id == detail_section.section_id
        ]

        self.assertGreaterEqual(len(detail_chunks), 2)
        self.assertTrue(any("First paragraph" in chunk.text for chunk in detail_chunks))
        self.assertTrue(any("Second paragraph" in chunk.text for chunk in detail_chunks))
        self.assertFalse(
            any(
                "First paragraph" in chunk.text and "Second paragraph" in chunk.text
                for chunk in detail_chunks
            )
        )

    def test_v2_section_candidates_fold_h5_h6_into_nearest_candidate(self) -> None:
        markdown = """# Project

## Area

Area overview.

#### Candidate

Candidate overview.

##### Deep Detail

Deep detail text.

###### Deeper Detail

Deeper detail text.

## Next Area

Next area text.
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / "DeepHeadings.md"
            note_path.write_text(markdown, encoding="utf-8")

            parsed_note = parse_markdown_note(
                note_path,
                section_chunking_config=SectionChunkingConfig(
                    section_min_chars=20,
                    section_max_chars=2000,
                    chunk_min_chars=20,
                    chunk_max_chars=500,
                ),
            )

        heading_paths = {section.heading_path for section in parsed_note.sections_v2}
        self.assertIn("Project > Area > Candidate", heading_paths)
        self.assertNotIn("Project > Area > Candidate > Deep Detail", heading_paths)
        self.assertNotIn(
            "Project > Area > Candidate > Deep Detail > Deeper Detail",
            heading_paths,
        )

        candidate_section = next(
            section
            for section in parsed_note.sections_v2
            if section.heading_path == "Project > Area > Candidate"
        )
        self.assertIn("##### Deep Detail", candidate_section.text)
        self.assertIn("Deep detail text.", candidate_section.text)
        self.assertIn("###### Deeper Detail", candidate_section.text)
        self.assertIn("Deeper detail text.", candidate_section.text)

    def test_v2_section_candidates_do_not_emit_later_h1_body_as_candidate(self) -> None:
        markdown = """# First

## Alpha

alpha body

# Later

later h1 body

## Beta

beta body
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / "LaterH1.md"
            note_path.write_text(markdown, encoding="utf-8")

            parsed_note = parse_markdown_note(
                note_path,
                section_chunking_config=SectionChunkingConfig(
                    section_min_chars=20,
                    section_max_chars=2000,
                    chunk_min_chars=20,
                    chunk_max_chars=500,
                ),
            )

        heading_paths = {section.heading_path for section in parsed_note.sections_v2}
        self.assertIn("First > Alpha", heading_paths)
        self.assertIn("Later > Beta", heading_paths)
        self.assertNotIn("Later", heading_paths)

        beta_section = next(
            section
            for section in parsed_note.sections_v2
            if section.heading_path == "Later > Beta"
        )
        self.assertIn("later h1 body", beta_section.text)

    def test_v2_section_candidates_retain_later_h1_body_at_eof(self) -> None:
        markdown = """# First

## Alpha

alpha body

# Later

later h1 body
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / "LaterH1Eof.md"
            note_path.write_text(markdown, encoding="utf-8")

            parsed_note = parse_markdown_note(
                note_path,
                section_chunking_config=SectionChunkingConfig(
                    section_min_chars=20,
                    section_max_chars=2000,
                    chunk_min_chars=20,
                    chunk_max_chars=500,
                ),
            )

        heading_paths = {section.heading_path for section in parsed_note.sections_v2}
        self.assertIn("First > Alpha", heading_paths)
        self.assertNotIn("Later", heading_paths)
        self.assertTrue(
            any("later h1 body" in section.text for section in parsed_note.sections_v2)
        )
        self.assertTrue(
            any("later h1 body" in chunk.text for chunk in parsed_note.chunks_v2)
        )

    def test_v2_section_candidates_fold_later_h1_and_deep_headings_into_next_candidate(self) -> None:
        markdown = """# First

## Alpha

alpha body

# Later

later h1 body

##### Deep Detail

deep detail body

## Beta

beta body
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / "LaterH1Deep.md"
            note_path.write_text(markdown, encoding="utf-8")

            parsed_note = parse_markdown_note(
                note_path,
                section_chunking_config=SectionChunkingConfig(
                    section_min_chars=20,
                    section_max_chars=2000,
                    chunk_min_chars=20,
                    chunk_max_chars=500,
                ),
            )

        heading_paths = {section.heading_path for section in parsed_note.sections_v2}
        self.assertIn("Later > Beta", heading_paths)
        self.assertNotIn("Later", heading_paths)
        self.assertNotIn("Later > Deep Detail", heading_paths)
        self.assertFalse(
            any(
                section.heading_path is None and "Deep Detail" in section.text
                for section in parsed_note.sections_v2
            )
        )

        beta_section = next(
            section
            for section in parsed_note.sections_v2
            if section.heading_path == "Later > Beta"
        )
        self.assertLess(beta_section.text.index("later h1 body"), beta_section.text.index("Deep Detail"))
        self.assertLess(beta_section.text.index("Deep Detail"), beta_section.text.index("beta body"))

    def test_v2_section_candidates_fold_deep_headings_after_empty_later_h1(self) -> None:
        markdown = """# First

## Alpha

alpha body

# Later

##### Deep Detail

deep detail body

## Beta

beta body
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / "LaterEmptyH1Deep.md"
            note_path.write_text(markdown, encoding="utf-8")

            parsed_note = parse_markdown_note(
                note_path,
                section_chunking_config=SectionChunkingConfig(
                    section_min_chars=20,
                    section_max_chars=2000,
                    chunk_min_chars=20,
                    chunk_max_chars=500,
                ),
            )

        heading_paths = {section.heading_path for section in parsed_note.sections_v2}
        self.assertIn("Later > Beta", heading_paths)
        self.assertNotIn("Later", heading_paths)
        self.assertNotIn("Later > Deep Detail", heading_paths)
        self.assertFalse(
            any(
                section.heading_path is None and "Deep Detail" in section.text
                for section in parsed_note.sections_v2
            )
        )

        beta_section = next(
            section
            for section in parsed_note.sections_v2
            if section.heading_path == "Later > Beta"
        )
        self.assertLess(beta_section.text.index("Deep Detail"), beta_section.text.index("beta body"))
        self.assertIn("deep detail body", beta_section.text)

    def test_v2_section_candidates_preserve_consecutive_later_h1_context(self) -> None:
        markdown = """# First

## Alpha

alpha

# Later

later body

# Other

other body

## Beta

beta
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / "ConsecutiveLaterH1.md"
            note_path.write_text(markdown, encoding="utf-8")

            parsed_note = parse_markdown_note(
                note_path,
                section_chunking_config=SectionChunkingConfig(
                    section_min_chars=20,
                    section_max_chars=2000,
                    chunk_min_chars=20,
                    chunk_max_chars=500,
                ),
            )

        heading_paths = {section.heading_path for section in parsed_note.sections_v2}
        self.assertIn("First > Alpha", heading_paths)
        self.assertIn("Other > Beta", heading_paths)
        self.assertNotIn("Later", heading_paths)
        self.assertNotIn("Other", heading_paths)
        self.assertTrue(any("later body" in section.text for section in parsed_note.sections_v2))

        beta_section = next(
            section
            for section in parsed_note.sections_v2
            if section.heading_path == "Other > Beta"
        )
        self.assertIn("other body", beta_section.text)
        self.assertIn("beta", beta_section.text)

    def test_v2_section_candidates_fold_deep_headings_before_first_candidate(self) -> None:
        markdown = """# Project

##### Deep Intro

deep intro body

## Candidate

candidate body
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / "DeepBeforeCandidate.md"
            note_path.write_text(markdown, encoding="utf-8")

            parsed_note = parse_markdown_note(
                note_path,
                section_chunking_config=SectionChunkingConfig(
                    section_min_chars=20,
                    section_max_chars=2000,
                    chunk_min_chars=20,
                    chunk_max_chars=500,
                ),
            )

        heading_paths = {section.heading_path for section in parsed_note.sections_v2}
        self.assertIn("Project > Candidate", heading_paths)
        self.assertNotIn("Project > Deep Intro", heading_paths)
        self.assertFalse(
            any(
                section.heading_path is None and "Deep Intro" in section.text
                for section in parsed_note.sections_v2
            )
        )

        candidate_section = next(
            section
            for section in parsed_note.sections_v2
            if section.heading_path == "Project > Candidate"
        )
        self.assertLess(candidate_section.text.index("Deep Intro"), candidate_section.text.index("candidate body"))
        self.assertIn("deep intro body", candidate_section.text)

    def test_v2_section_candidates_retain_deep_heading_context_across_pre_candidate_h1(
        self,
    ) -> None:
        markdown = """# First

##### Deep Intro

deep intro body

# Other

## Beta

beta body
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / "PreCandidateH1Deep.md"
            note_path.write_text(markdown, encoding="utf-8")

            parsed_note = parse_markdown_note(
                note_path,
                section_chunking_config=SectionChunkingConfig(
                    section_min_chars=20,
                    section_max_chars=2000,
                    chunk_min_chars=20,
                    chunk_max_chars=500,
                ),
            )

        heading_paths = {section.heading_path for section in parsed_note.sections_v2}
        self.assertIn("Other > Beta", heading_paths)
        self.assertNotIn("First", heading_paths)
        self.assertNotIn("Other", heading_paths)
        self.assertNotIn("First > Deep Intro", heading_paths)
        self.assertFalse(
            any(
                section.heading_path is None and "Deep Intro" in section.text
                for section in parsed_note.sections_v2
            )
        )

        beta_section = next(
            section
            for section in parsed_note.sections_v2
            if section.heading_path == "Other > Beta"
        )
        self.assertLess(beta_section.text.index("Deep Intro"), beta_section.text.index("deep intro body"))
        self.assertLess(beta_section.text.index("deep intro body"), beta_section.text.index("beta body"))

    def test_v2_section_candidates_keep_pre_candidate_h1_context_in_document_order(
        self,
    ) -> None:
        markdown = """# First

first body

##### Deep Intro

deep intro body

# Other

other body

## Beta

beta body
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / "PreCandidateH1BodyDeep.md"
            note_path.write_text(markdown, encoding="utf-8")

            parsed_note = parse_markdown_note(
                note_path,
                section_chunking_config=SectionChunkingConfig(
                    section_min_chars=20,
                    section_max_chars=2000,
                    chunk_min_chars=20,
                    chunk_max_chars=500,
                ),
            )

        heading_paths = {section.heading_path for section in parsed_note.sections_v2}
        self.assertIn("Other > Beta", heading_paths)
        self.assertNotIn("First", heading_paths)
        self.assertNotIn("Other", heading_paths)
        self.assertFalse(
            any(
                section.heading_path is None and "Deep Intro" in section.text
                for section in parsed_note.sections_v2
            )
        )

        beta_section = next(
            section
            for section in parsed_note.sections_v2
            if section.heading_path == "Other > Beta"
        )
        self.assertLess(beta_section.text.index("first body"), beta_section.text.index("Deep Intro"))
        self.assertLess(beta_section.text.index("Deep Intro"), beta_section.text.index("other body"))
        self.assertLess(beta_section.text.index("other body"), beta_section.text.index("beta body"))

    # W1: pseudo-section chunk line numbers come from the original text blocks,
    # not from the blank-line-joined pseudo-section text.

    _PSEUDO_LINE_CONFIG = SectionChunkingConfig(
        section_min_chars=20,
        section_max_chars=200,
        chunk_min_chars=20,
        chunk_max_chars=60,
        chunk_overlap_chars=0,
    )

    @staticmethod
    def _repeat_word(word: str, count: int = 6) -> str:
        return ((word + " ") * count).strip()

    def _list_after_paragraph_markdown(self) -> str:
        # Each paragraph is followed by a list item with no blank line between.
        body: list[str] = []
        for word in ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel"]:
            body.append(self._repeat_word(word))
            body.append("- " + self._repeat_word(word[:3]))
        return "# P\n\n## Long\n\n" + "\n".join(body) + "\n\n## Next\n\nnext body\n"

    def _multi_blank_gap_markdown(self) -> str:
        # Paragraphs separated by three blank lines.
        words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel"]
        body = "\n\n\n\n".join(self._repeat_word(word) for word in words)
        return "# P\n\n## Wide\n\n" + body + "\n\n## Next\n\nnext body\n"

    def _parse_markdown(self, markdown: str, file_name: str, config: SectionChunkingConfig):
        with tempfile.TemporaryDirectory() as temp_dir:
            note_path = Path(temp_dir) / file_name
            note_path.write_text(markdown, encoding="utf-8")
            return parse_markdown_note(note_path, section_chunking_config=config)

    @staticmethod
    def _non_blank_lines(lines: list[str]) -> list[str]:
        return [line.strip() for line in lines if line.strip()]

    def _assert_chunk_lines_match_source(self, markdown: str, parsed_note) -> None:
        source_lines = markdown.splitlines()
        sections_by_id = {section.section_id: section for section in parsed_note.sections_v2}
        self.assertTrue(parsed_note.chunks_v2)
        for chunk in parsed_note.chunks_v2:
            section = sections_by_id[chunk.section_id]
            self.assertEqual(chunk.overlap_prefix_chars, 0)
            self.assertFalse(chunk.is_oversized)
            self.assertLessEqual(1, chunk.start_line)
            self.assertLessEqual(chunk.start_line, chunk.end_line)
            self.assertLessEqual(section.start_line, chunk.start_line)
            self.assertLessEqual(chunk.end_line, section.end_line)
            self.assertEqual(
                self._non_blank_lines(source_lines[chunk.start_line - 1 : chunk.end_line]),
                self._non_blank_lines(chunk.text.split("\n")),
                msg=f"chunk lines {chunk.start_line}-{chunk.end_line} do not match the source",
            )

    def test_v2_pseudo_section_chunk_lines_match_source_when_list_follows_paragraph(self) -> None:
        markdown = self._list_after_paragraph_markdown()
        parsed_note = self._parse_markdown(markdown, "ListAfterParagraph.md", self._PSEUDO_LINE_CONFIG)

        pseudo_sections = [section for section in parsed_note.sections_v2 if section.is_pseudo]
        self.assertGreaterEqual(len(pseudo_sections), 2)
        pseudo_ids = {section.section_id for section in pseudo_sections}
        chunk_count_by_pseudo_section = {
            section_id: sum(1 for chunk in parsed_note.chunks_v2 if chunk.section_id == section_id)
            for section_id in pseudo_ids
        }
        self.assertTrue(all(count >= 2 for count in chunk_count_by_pseudo_section.values()))
        self._assert_chunk_lines_match_source(markdown, parsed_note)

    def test_v2_pseudo_section_chunk_lines_match_source_across_multi_blank_gaps(self) -> None:
        markdown = self._multi_blank_gap_markdown()
        parsed_note = self._parse_markdown(markdown, "MultiBlankGaps.md", self._PSEUDO_LINE_CONFIG)

        pseudo_sections = [section for section in parsed_note.sections_v2 if section.is_pseudo]
        self.assertGreaterEqual(len(pseudo_sections), 2)
        pseudo_ids = {section.section_id for section in pseudo_sections}
        self.assertTrue(
            all(
                sum(1 for chunk in parsed_note.chunks_v2 if chunk.section_id == section_id) >= 2
                for section_id in pseudo_ids
            )
        )
        self._assert_chunk_lines_match_source(markdown, parsed_note)

    def test_v2_pseudo_section_lines_match_source(self) -> None:
        for file_name, markdown in [
            ("ListAfterParagraphSections.md", self._list_after_paragraph_markdown()),
            ("MultiBlankGapSections.md", self._multi_blank_gap_markdown()),
        ]:
            with self.subTest(file_name=file_name):
                parsed_note = self._parse_markdown(markdown, file_name, self._PSEUDO_LINE_CONFIG)
                source_lines = markdown.splitlines()
                pseudo_sections = [
                    section for section in parsed_note.sections_v2 if section.is_pseudo
                ]
                self.assertGreaterEqual(len(pseudo_sections), 2)
                for section in parsed_note.sections_v2:
                    self.assertLessEqual(1, section.start_line)
                    self.assertLessEqual(section.start_line, section.end_line)
                    self.assertEqual(
                        self._non_blank_lines(source_lines[section.start_line - 1 : section.end_line]),
                        self._non_blank_lines(section.text.split("\n")),
                        msg=f"section lines {section.start_line}-{section.end_line} do not match",
                    )

    def test_v2_pseudo_section_chunk_local_heading_follows_member_after_merge(self) -> None:
        paragraphs = "\n\n".join(
            self._repeat_word(word) for word in ["alpha", "bravo", "charlie", "delta", "echo"]
        )
        markdown = (
            "# Project\n\n## First\n\nfirst short body.\n\n## Second\n\n" + paragraphs + "\n"
        )
        parsed_note = self._parse_markdown(
            markdown,
            "MergedPseudoLocalHeading.md",
            SectionChunkingConfig(
                section_min_chars=60,
                section_max_chars=120,
                chunk_min_chars=20,
                chunk_max_chars=60,
                chunk_overlap_chars=0,
            ),
        )

        pseudo_sections = [section for section in parsed_note.sections_v2 if section.is_pseudo]
        self.assertGreaterEqual(len(pseudo_sections), 2)
        self.assertEqual(len(pseudo_sections), len(parsed_note.sections_v2))
        self.assertTrue(
            all(
                section.member_heading_paths == ["Project > First", "Project > Second"]
                for section in pseudo_sections
            )
        )
        # The "## Second" heading line sits in the first pseudo section only.
        self.assertIn("## Second", pseudo_sections[0].text)
        later_ids = {section.section_id for section in pseudo_sections[1:]}
        later_chunks = [chunk for chunk in parsed_note.chunks_v2 if chunk.section_id in later_ids]
        self.assertTrue(later_chunks)
        self.assertTrue(all(chunk.heading_path == "Project > First" for chunk in later_chunks))
        self.assertTrue(
            all(chunk.local_heading_path == "Project > Second" for chunk in later_chunks)
        )
        first_body_chunk = next(
            chunk for chunk in parsed_note.chunks_v2 if "first short body" in chunk.text
        )
        self.assertEqual(first_body_chunk.local_heading_path, "Project > First")
        self._assert_chunk_lines_match_source(markdown, parsed_note)


if __name__ == "__main__":
    unittest.main()
