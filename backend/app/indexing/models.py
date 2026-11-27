from __future__ import annotations

from pydantic import BaseModel, Field, model_validator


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
    section_min_chars: int = Field(default=300, ge=1)
    section_max_chars: int = Field(default=1500, ge=1)
    chunk_min_chars: int = Field(default=150, ge=1)
    chunk_max_chars: int = Field(default=750, ge=1)
    chunk_overlap_chars: int = Field(default=40, ge=0)

    @model_validator(mode="after")
    def validate_ranges(self) -> "SectionChunkingConfig":
        if self.section_min_chars > self.section_max_chars:
            raise ValueError("section_min_chars must be <= section_max_chars.")
        if self.chunk_min_chars > self.chunk_max_chars:
            raise ValueError("chunk_min_chars must be <= chunk_max_chars.")
        if self.chunk_overlap_chars >= self.chunk_max_chars:
            raise ValueError("chunk_overlap_chars must be < chunk_max_chars.")
        return self


class SectionV2(BaseModel):
    section_id: str
    chunking_strategy: str = "v2_section_chunk"
    heading_path: str | None = None
    member_heading_paths: list[str] = Field(default_factory=list)
    is_pseudo: bool = False
    pseudo_ordinal: int | None = None
    source_heading_path: str | None = None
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
    local_heading_path: str | None = None
    start_line: int
    end_line: int
    text: str
    char_count: int
    overlap_prefix_chars: int = 0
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
    # T05 (relation module): frontmatter `aliases` (string or list), filled by
    # parser.py. Not in the task card's 3-file change list, but the card's own
    # prose ("进 ParsedNote.aliases") requires the field to exist here -- see
    # the T05 task report for this gap (same class of necessary addition as
    # T04's `repo` param on `select_pool`).
    aliases: list[str] = Field(default_factory=list)
    task_count: int = 0
    has_frontmatter: bool = False
