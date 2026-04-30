from __future__ import annotations

from pydantic import BaseModel, Field


class HeadingInfo(BaseModel):
    level: int
    text: str
    line_no: int
    heading_path: str


class NoteChunk(BaseModel):
    chunk_id: str
    chunk_type: str
    heading_path: str | None = None
    start_line: int
    end_line: int
    text: str
    task_count: int = 0
    wikilinks: list[str] = Field(default_factory=list)


class SectionChunkingConfig(BaseModel):
    section_min_chars: int = Field(default=400, ge=1)
    section_max_chars: int = Field(default=1800, ge=1)
    chunk_min_chars: int = Field(default=120, ge=1)
    chunk_max_chars: int = Field(default=500, ge=1)


class SectionV2(BaseModel):
    section_id: str
    chunking_strategy: str = "v2_section_chunk"
    heading_path: str | None = None
    parent_heading_path: str | None = None
    parent_section_id: str | None = None
    heading_level: int | None = None
    start_line: int
    end_line: int
    text: str
    char_count: int
    source_block_count: int = 1
    is_oversized: bool = False


class SectionChunkV2(BaseModel):
    chunk_id: str
    section_id: str
    chunking_strategy: str = "v2_section_chunk"
    heading_path: str | None = None
    start_line: int
    end_line: int
    text: str
    char_count: int
    task_count: int = 0
    wikilinks: list[str] = Field(default_factory=list)
    is_oversized: bool = False


class ParsedNote(BaseModel):
    path: str
    title: str
    note_type: str
    template_family: str
    daily_note_date: str | None = None
    headings: list[HeadingInfo] = Field(default_factory=list)
    chunks: list[NoteChunk] = Field(default_factory=list)
    sections_v2: list[SectionV2] = Field(default_factory=list)
    chunks_v2: list[SectionChunkV2] = Field(default_factory=list)
    wikilinks: list[str] = Field(default_factory=list)
    task_count: int = 0
    has_frontmatter: bool = False
