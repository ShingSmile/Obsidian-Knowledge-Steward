"""W6a 往返测试：编译出的补丁交给真实的插件执行器跑一遍（W6a 卡“任务方案”第 9 节）。

做法：编造笔记 → `build_relation_proposal` → 对待审条目 `render_ops` → 按笔记拼成 `WritebackStep`
（`base_fingerprint` 取提案里记的）→ `node plugin/scripts/executeStepCli.ts` → 断言。
找不到 `node` 时整个模块跳过。笔记全部是编造的。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from app.contracts.writeback import (
    ItemStatus,
    OpKind,
    OpPrimitive,
    RelationProposal,
    Relation,
    WritebackOp,
    WritebackStep,
)
from app.indexing.models import SectionChunkingConfig, SectionV2
from app.indexing.parser import parse_markdown_note
from app.writeback.compile import JudgedPair, SectionInput, _NoteView, build_relation_proposal
from app.writeback.fingerprint import fingerprint, is_blank_line, logical_lines, marker_token, physical_lines
from app.writeback.ops import render_ops


REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_PATH = REPO_ROOT / "plugin" / "scripts" / "executeStepCli.ts"
NODE = shutil.which("node")
T0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
FOREIGN_MARKER_A = "%%ks:op_0123456789ab%%"
FOREIGN_MARKER_B = "%%ks:op_fedcba987654%%"


def setUpModule() -> None:
    if NODE is None:
        raise unittest.SkipTest("node is not on PATH; the round trip needs the real plugin executor")


# ---------------------------------------------------------------- 执行器和拼步骤


@dataclass(frozen=True)
class Execution:
    step: WritebackStep
    before: str
    text: str
    result: dict


def run_executor(data: str, step: WritebackStep) -> tuple[str, dict]:
    payload = json.dumps({"data": data, "step": step.model_dump(mode="json")})
    completed = subprocess.run(
        [NODE, str(CLI_PATH)],
        input=payload.encode("utf-8"),
        capture_output=True,
        cwd=REPO_ROOT,
        timeout=60,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"executeStepCli exited with {completed.returncode}: {completed.stderr.decode('utf-8', 'replace')}"
        )
    output = json.loads(completed.stdout.decode("utf-8"))
    return output["text"], output["result"]


def build_steps(proposal: RelationProposal, *, draft_edits: dict[str, str] | None = None) -> list[WritebackStep]:
    """待审条目全部批准：按笔记拼步骤，旧笔记按路径在前、新笔记最后；同一篇上的操作按条目顺序。"""
    edits = draft_edits or {}
    ops_by_note: dict[str, list[WritebackOp]] = {}
    for item in proposal.items:
        if item.status != ItemStatus.PENDING:
            continue
        if item.item_id in edits:
            item = item.model_copy(update={"draft_edited": edits[item.item_id]})
        for op in render_ops(item):
            ops_by_note.setdefault(op.note_path, []).append(op)
    base = {note.note_path: note.base_fingerprint for note in proposal.notes}
    order = sorted(path for path in ops_by_note if path != proposal.new_note_path)
    if proposal.new_note_path in ops_by_note:
        order.append(proposal.new_note_path)
    return [
        WritebackStep(
            step_id=f"{proposal.proposal_id}_s{seq}",
            proposal_id=proposal.proposal_id,
            seq=seq,
            note_path=path,
            base_fingerprint=base[path],
            ops=ops_by_note[path],
        )
        for seq, path in enumerate(order)
    ]


def execute(proposal: RelationProposal, texts: dict[str, str], **kwargs) -> dict[str, Execution]:
    executions: dict[str, Execution] = {}
    for step in build_steps(proposal, **kwargs):
        text, result = run_executor(texts[step.note_path], step)
        executions[step.note_path] = Execution(step=step, before=texts[step.note_path], text=text, result=result)
    return executions


def compile_pairs(proposal_id: str, new_note_path: str, texts: dict[str, str], pairs: list[JudgedPair]) -> RelationProposal:
    return build_relation_proposal(
        proposal_id=proposal_id,
        new_note_path=new_note_path,
        note_texts=texts,
        pairs=pairs,
        created_at=T0,
    )


def parse_sections(note_path: str, text: str, config: SectionChunkingConfig | None = None) -> list[SectionV2]:
    with tempfile.TemporaryDirectory() as temp_dir:
        path = Path(temp_dir) / "note.md"
        path.write_bytes(text.encode("utf-8"))
        return parse_markdown_note(path, section_chunking_config=config).sections_v2


def from_parser(note_path: str, section: SectionV2) -> SectionInput:
    return SectionInput(
        note_path=note_path,
        text=section.text,
        heading_path=section.heading_path,
        section_id=section.section_id,
        start_line=section.start_line,
        end_line=section.end_line,
    )


# ---------------------------------------------------------------- 断言小工具


def norm_lines(text: str) -> list[str]:
    return physical_lines(text)


def index_of(lines: list[str], wanted: str, start: int = 0) -> int:
    for index in range(start, len(lines)):
        if lines[index] == wanted:
            return index
    raise AssertionError(f"line not found: {wanted!r}")


def next_nonblank(lines: list[str], index: int) -> int:
    for position in range(index + 1, len(lines)):
        if not is_blank_line(lines[position]):
            return position
    raise AssertionError(f"no non-blank line after {index}")


def previous_nonblank(lines: list[str], index: int) -> int:
    for position in range(index - 1, -1, -1):
        if not is_blank_line(lines[position]):
            return position
    raise AssertionError(f"no non-blank line before {index}")


def is_subsequence(needles: list[str], haystack: list[str]) -> bool:
    iterator = iter(haystack)
    return all(any(needle == candidate for candidate in iterator) for needle in needles)


class RoundTripCase(unittest.TestCase):
    def assertApplied(self, execution: Execution) -> None:
        self.assertEqual(execution.result["outcome"], "applied", execution.result)

    def assertMarkersOnce(self, execution: Execution) -> None:
        for op in execution.step.ops:
            self.assertEqual(execution.text.count(marker_token(op.op_id)), 1, op.op_id)

    def assertMarkerOnlyStepKeepsFingerprint(self, execution: Execution) -> None:
        self.assertTrue(all(op.primitive == OpPrimitive.INSERT_AFTER for op in execution.step.ops))
        self.assertEqual(execution.result["after_fingerprint"], execution.step.base_fingerprint)
        self.assertEqual(fingerprint(execution.text), execution.step.base_fingerprint)

    def assertRerunIsAlreadyApplied(self, execution: Execution) -> None:
        text, result = run_executor(execution.text, execution.step)
        self.assertEqual(result["outcome"], "already_applied", result)
        self.assertEqual(text, execution.text)

    def assertOriginalLinesKept(self, execution: Execution) -> None:
        """原文的每一行（含 \\r、BOM）按顺序原样留在结果里：只插入、不改动。"""
        self.assertTrue(is_subsequence(execution.before.split("\n"), execution.text.split("\n")))

    def marker_line(self, execution: Execution, op: WritebackOp) -> int:
        lines = norm_lines(execution.text)
        matches = [index for index, line in enumerate(lines) if marker_token(op.op_id) in line]
        self.assertEqual(len(matches), 1)
        return matches[0]


# ---------------------------------------------------------------- 互链、取代、合并在同一份提案里

NEW = "收件箱/新笔记.md"
OLD_A = "项目/指标.md"
OLD_B = "流程/发布.md"

NEW_TEXT = (
    "# 新笔记\n"
    "\n"
    "## 指标口径\n"
    "\n"
    "本周把留存的口径改成按自然周统计。\n"
    "旧口径按滚动 7 天。\n"
    "\n"
    "## 发布流程\n"
    "\n"
    "发布前先在预发环境跑一遍冒烟测试。\n"
    "\n"
    "需要两个人复核变更单。\n"
    "\n"
    "```bash\n"
    "make smoke\n"
    "\n"
    "make deploy\n"
    "```\n"
    "\n"
    "## 结论\n"
    "\n"
    "所有数据看板统一用新口径。\n"
)
OLD_A_TEXT = (
    "# 指标\n"
    "\n"
    "## 留存口径\n"
    "\n"
    "留存按滚动 7 天计算。\n"
    "每周一更新。\n"
    "\n"
    "## 看板\n"
    "\n"
    "看板用旧口径。\n"
)
OLD_B_TEXT = (
    "# 发布\n"
    "\n"
    "## 发布检查\n"
    "\n"
    "发布前先在预发环境跑一遍冒烟测试。\n"
    "\n"
    "## 回滚\n"
    "回滚按手册执行。\n"
)
MAIN_TEXTS = {NEW: NEW_TEXT, OLD_A: OLD_A_TEXT, OLD_B: OLD_B_TEXT}
MAIN_PAIRS = [
    JudgedPair(
        Relation.LINK,
        SectionInput(NEW, "## 指标口径\n\n本周把留存的口径改成按自然周统计。\n旧口径按滚动 7 天。", "新笔记 > 指标口径", start_line=3),
        SectionInput(OLD_A, "## 留存口径\n\n留存按滚动 7 天计算。\n每周一更新。", "指标 > 留存口径", start_line=3),
        confidence=0.7,
        reason="新笔记按自然周，\n旧笔记按滚动 7 天",
    ),
    JudgedPair(
        Relation.SUPERSEDE,
        SectionInput(NEW, "## 结论\n\n所有数据看板统一用新口径。", "新笔记 > 结论", start_line=20),
        SectionInput(OLD_A, "## 看板\n\n看板用旧口径。", "指标 > 看板", start_line=8),
        confidence=0.85,
    ),
    JudgedPair(
        Relation.MERGE,
        SectionInput(
            NEW,
            "## 发布流程\n\n发布前先在预发环境跑一遍冒烟测试。\n\n需要两个人复核变更单。\n\n```bash\nmake smoke\n\nmake deploy\n```",
            "新笔记 > 发布流程",
            start_line=8,
        ),
        SectionInput(OLD_B, "## 发布检查\n\n发布前先在预发环境跑一遍冒烟测试。", "发布 > 发布检查", start_line=3),
        confidence=0.9,
    ),
]


class MainProposalRoundTripTests(RoundTripCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.proposal = compile_pairs("prop_rt_main", NEW, MAIN_TEXTS, MAIN_PAIRS)
        cls.executions = execute(cls.proposal, MAIN_TEXTS)

    def test_all_three_relations_apply_note_by_note(self) -> None:
        self.assertEqual([item.status for item in self.proposal.items], [ItemStatus.PENDING] * 3)
        # 同一篇笔记上的操作在同一步里一起执行。
        self.assertEqual(
            {path: [op.kind for op in execution.step.ops] for path, execution in self.executions.items()},
            {
                OLD_A: [OpKind.LINK, OpKind.SUPERSEDE_MARKER],
                OLD_B: [OpKind.MERGE_BODY],
                NEW: [OpKind.LINK, OpKind.MERGED_MARKER],
            },
        )
        self.assertEqual([execution.step.note_path for execution in self.executions.values()], [OLD_B, OLD_A, NEW])
        for path, execution in self.executions.items():
            with self.subTest(note=path):
                self.assertApplied(execution)
                self.assertEqual(execution.result["observed_fingerprint"], execution.step.base_fingerprint)

    def test_each_marker_once_marker_only_fingerprint_and_rerun(self) -> None:
        for path, execution in self.executions.items():
            with self.subTest(note=path):
                self.assertMarkersOnce(execution)
                self.assertRerunIsAlreadyApplied(execution)
        self.assertMarkerOnlyStepKeepsFingerprint(self.executions[OLD_A])
        self.assertMarkerOnlyStepKeepsFingerprint(self.executions[NEW])
        merged = self.executions[OLD_B]
        self.assertNotEqual(merged.result["after_fingerprint"], merged.step.base_fingerprint)
        self.assertEqual(merged.result["after_fingerprint"], fingerprint(merged.text))

    def test_supersede_marker_is_the_first_line_under_the_heading(self) -> None:
        execution = self.executions[OLD_A]
        lines = norm_lines(execution.text)
        supersede = execution.step.ops[1]
        self.assertEqual(next_nonblank(lines, index_of(lines, "## 看板")), self.marker_line(execution, supersede))
        self.assertEqual(lines[self.marker_line(execution, supersede)], supersede.text)

    def test_link_markers_sit_after_the_section_before_the_next_heading(self) -> None:
        for path, last_line, next_heading in ((OLD_A, "每周一更新。", "## 看板"), (NEW, "旧口径按滚动 7 天。", "## 发布流程")):
            with self.subTest(note=path):
                execution = self.executions[path]
                lines = norm_lines(execution.text)
                link = execution.step.ops[0]
                marker = self.marker_line(execution, link)
                self.assertEqual(next_nonblank(lines, index_of(lines, last_line)), marker)
                self.assertEqual(lines[next_nonblank(lines, marker)], next_heading)
        new_link = self.executions[NEW].step.ops[0]
        self.assertEqual(
            new_link.text,
            # 判断依据不进笔记（6.6.1）：稿子为空，链接和标记之间一个空格。
            f"> [!info] 相关：[[项目/指标#留存口径]] {marker_token(new_link.op_id)}",
        )

    def test_merge_writes_marker_then_draft_and_keeps_the_new_section(self) -> None:
        merged = self.executions[OLD_B]
        lines = norm_lines(merged.text)
        body = merged.step.ops[0]
        marker = next_nonblank(lines, index_of(lines, "## 发布检查"))
        self.assertIn(marker_token(body.op_id), lines[marker])
        self.assertTrue(lines[marker].startswith("> [!info] 已并入 [[收件箱/新笔记#发布流程]] 的内容 "))
        draft = self.proposal.items[2].draft
        self.assertEqual(
            draft,
            "发布前先在预发环境跑一遍冒烟测试。\n\n以下并入自 [[收件箱/新笔记#发布流程]]：\n\n"
            "需要两个人复核变更单。\n\n```bash\nmake smoke\n\nmake deploy\n```",
        )
        draft_lines = draft.split("\n")
        start = next_nonblank(lines, marker)
        self.assertEqual(lines[start : start + len(draft_lines)], draft_lines)
        self.assertEqual(lines[next_nonblank(lines, start + len(draft_lines) - 1)], "## 回滚")
        self.assertTrue(merged.text.endswith("## 回滚\n回滚按手册执行。\n"))

        new = self.executions[NEW]
        self.assertOriginalLinesKept(new)
        new_lines = norm_lines(new.text)
        merged_marker = new.step.ops[1]
        self.assertEqual(next_nonblank(new_lines, index_of(new_lines, "## 发布流程")), self.marker_line(new, merged_marker))
        self.assertEqual(merged_marker.text, f"> [!info] 这一节已合并到 [[流程/发布#发布检查]] {marker_token(merged_marker.op_id)}")
        # 新章节原文一个字不少：正文行原样连在一起。
        section_body = NEW_TEXT.split("## 发布流程\n", 1)[1].split("## 结论", 1)[0]
        self.assertIn(section_body, new.text)


# ---------------------------------------------------------------- 没碰的行逐字节不变


class ByteForByteTests(RoundTripCase):
    def test_crlf_note_keeps_untouched_lines_and_writes_crlf(self) -> None:
        old_path = "项目/换行.md"
        old_text = (
            "## 甲\r\n"
            "\r\n"
            "甲的正文。   \r\n"
            "还有一行。\r\n"
            "\r\n"
            "## 乙\r\n"
            "乙的正文。\r\n"
            "\r\n"
            "## 丙\r\n"
            "\r\n"
            "丙的第一段。\r\n"
            "\r\n"
            "丙的第二段。\r\n"
        )
        texts = {NEW: NEW_TEXT, old_path: old_text}
        pairs = [
            JudgedPair(Relation.LINK, MAIN_PAIRS[0].new_section, SectionInput(old_path, "## 甲\n甲的正文。\n还有一行。")),
            JudgedPair(Relation.SUPERSEDE, MAIN_PAIRS[1].new_section, SectionInput(old_path, "## 乙\n乙的正文。")),
            JudgedPair(Relation.MERGE, MAIN_PAIRS[2].new_section, SectionInput(old_path, "## 丙\n丙的第一段。\n\n丙的第二段。")),
        ]
        proposal = compile_pairs("prop_rt_crlf", NEW, texts, pairs)
        self.assertEqual([item.status for item in proposal.items], [ItemStatus.PENDING] * 3)
        execution = execute(proposal, texts)[old_path]
        self.assertApplied(execution)
        self.assertMarkersOnce(execution)
        self.assertRerunIsAlreadyApplied(execution)
        result = execution.text
        # 新写的行也是 \r\n：没有不带 \r 的 \n。
        self.assertEqual(result.count("\n"), result.count("\r\n"))
        # 合并替换的范围之外，原文的行逐字节都在、顺序不变。
        before = old_text.split("\n")
        replaced = {index_of(before, "丙的第一段。\r"), index_of(before, "\r", index_of(before, "丙的第一段。\r")), index_of(before, "丙的第二段。\r")}
        untouched = [line for index, line in enumerate(before) if index not in replaced]
        self.assertTrue(is_subsequence(untouched, result.split("\n")))
        self.assertTrue(result.startswith("## 甲\r\n\r\n甲的正文。   \r\n还有一行。\r\n\r\n> [!info] 相关："))

    def test_bom_note_keeps_the_bom_and_untouched_lines(self) -> None:
        old_path = "项目/带BOM.md"
        old_text = "﻿## 甲\n\n甲的正文。\n\n## 乙\n\n乙的正文。\n"
        texts = {NEW: NEW_TEXT, old_path: old_text}
        pairs = [
            JudgedPair(Relation.LINK, MAIN_PAIRS[0].new_section, SectionInput(old_path, "## 甲\n\n甲的正文。", start_line=1)),
            JudgedPair(Relation.SUPERSEDE, MAIN_PAIRS[1].new_section, SectionInput(old_path, "## 乙\n\n乙的正文。", start_line=5)),
        ]
        proposal = compile_pairs("prop_rt_bom", NEW, texts, pairs)
        execution = execute(proposal, texts)[old_path]
        self.assertApplied(execution)
        self.assertMarkersOnce(execution)
        self.assertMarkerOnlyStepKeepsFingerprint(execution)
        self.assertRerunIsAlreadyApplied(execution)
        self.assertOriginalLinesKept(execution)
        self.assertTrue(execution.text.startswith("﻿## 甲\n"))
        self.assertEqual(execution.text.count("﻿"), 1)
        # 定位行原文里没有 BOM（逻辑行去掉了），执行器照样对得上。
        self.assertEqual(execution.step.ops[1].line_text, "## 乙")


# ---------------------------------------------------------------- 属性区、伪章节、代码块


class PositionEdgeTests(RoundTripCase):
    def test_pseudo_section_marker_goes_above_its_first_line(self) -> None:
        old_path = "项目/长文.md"
        paragraphs = [f"第{index}段，" + "内容" * 30 for index in range(6)]
        old_text = "## 长章节\n\n" + "\n\n".join(paragraphs) + "\n\n## 下一节\n\n下一节正文。\n"
        config = SectionChunkingConfig(
            section_min_chars=10, section_max_chars=150, chunk_min_chars=10, chunk_max_chars=100, chunk_overlap_chars=5
        )
        sections = parse_sections(old_path, old_text, config)
        pseudo = sections[1]
        self.assertTrue(pseudo.is_pseudo)
        self.assertEqual(pseudo.pseudo_ordinal, 1)
        self.assertTrue(pseudo.text.startswith("第2段"))
        texts = {NEW: NEW_TEXT, old_path: old_text}
        pairs = [
            JudgedPair(Relation.SUPERSEDE, MAIN_PAIRS[1].new_section, from_parser(old_path, pseudo)),
            JudgedPair(Relation.LINK, MAIN_PAIRS[0].new_section, from_parser(old_path, pseudo)),
        ]
        proposal = compile_pairs("prop_rt_pseudo", NEW, texts, pairs)
        self.assertEqual([item.status for item in proposal.items], [ItemStatus.PENDING] * 2)
        self.assertIn("相关：[[项目/长文]]{{draft}} ", proposal.items[1].ops[1].text)

        execution = execute(proposal, texts)[old_path]
        self.assertApplied(execution)
        self.assertMarkersOnce(execution)
        self.assertMarkerOnlyStepKeepsFingerprint(execution)
        self.assertRerunIsAlreadyApplied(execution)
        self.assertOriginalLinesKept(execution)
        lines = norm_lines(execution.text)
        supersede = self.marker_line(execution, execution.step.ops[0])
        self.assertEqual(previous_nonblank(lines, index_of(lines, paragraphs[2])), supersede)
        self.assertEqual(lines[previous_nonblank(lines, supersede)], paragraphs[1])
        link = self.marker_line(execution, execution.step.ops[1])
        self.assertEqual(next_nonblank(lines, index_of(lines, paragraphs[3])), link)
        self.assertEqual(lines[next_nonblank(lines, link)], paragraphs[4])

    def test_link_after_a_closing_fence_is_accepted_and_unclosed_fence_is_refused(self) -> None:
        old_path = "项目/脚本.md"
        old_text = "## 部署脚本\n\n先跑测试。\n\n```bash\nmake test\n\nmake deploy\n```\n## 备注\n\n```text\n没有闭合\n"
        texts = {NEW: NEW_TEXT, old_path: old_text}
        closed = SectionInput(old_path, "## 部署脚本\n\n先跑测试。\n\n```bash\nmake test\n\nmake deploy\n```", start_line=1)
        unclosed = SectionInput(old_path, "## 备注\n\n```text\n没有闭合", start_line=10)
        proposal = compile_pairs(
            "prop_rt_fence",
            NEW,
            texts,
            [
                JudgedPair(Relation.LINK, MAIN_PAIRS[0].new_section, closed),
                JudgedPair(Relation.LINK, MAIN_PAIRS[0].new_section, unclosed),
            ],
        )
        ok, refused = proposal.items
        self.assertEqual(ok.status, ItemStatus.PENDING)
        self.assertEqual((refused.status, refused.status_detail, refused.ops), (ItemStatus.FAILED, "no_safe_position", []))

        execution = execute(proposal, texts)[old_path]
        self.assertApplied(execution)
        self.assertMarkerOnlyStepKeepsFingerprint(execution)
        lines = norm_lines(execution.text)
        link = self.marker_line(execution, execution.step.ops[0])
        self.assertEqual(next_nonblank(lines, index_of(lines, "make deploy")), index_of(lines, "```"))
        self.assertEqual(next_nonblank(lines, index_of(lines, "```")), link)
        self.assertEqual(lines[next_nonblank(lines, link)], "## 备注")

        # 执行器也不接受那个位置：硬塞一个操作进去，它回 unsafe_position。
        last_line = [line.n for line in logical_lines(old_text) if line.text == "没有闭合"][0]
        self.assertEqual(last_line, 9)
        forced = ok.ops[0].model_copy(update={"line": last_line, "line_text": "没有闭合"})
        forced_step = execution.step.model_copy(update={"ops": [render_ops(ok.model_copy(update={"ops": [forced]}))[0]]})
        text, result = run_executor(old_text, forced_step)
        self.assertEqual((result["outcome"], result.get("error_code")), ("failed", "unsafe_position"))
        self.assertEqual(text, old_text)

    def test_first_logical_line_without_heading_inserts_at_line_zero(self) -> None:
        new_path = "收件箱/无标题.md"
        new_text = "\n开头没有标题的想法：发布前先在预发环境跑一遍冒烟测试。\n\n第二段补充。\n"
        texts = {new_path: new_text, OLD_B: OLD_B_TEXT}
        new_section = SectionInput(new_path, "开头没有标题的想法：发布前先在预发环境跑一遍冒烟测试。\n\n第二段补充。", start_line=1)
        proposal = compile_pairs(
            "prop_rt_top",
            new_path,
            texts,
            [JudgedPair(Relation.MERGE, new_section, MAIN_PAIRS[2].old_section)],
        )
        item = proposal.items[0]
        self.assertEqual(item.status, ItemStatus.PENDING, item.status_detail)
        self.assertEqual((item.ops[1].line, item.ops[1].line_text), (0, ""))
        self.assertIn("[[流程/发布#发布检查]]", item.ops[1].text)
        self.assertIn("以下并入自 [[收件箱/无标题]]：", item.draft)
        executions = execute(proposal, texts)
        new = executions[new_path]
        self.assertApplied(new)
        self.assertApplied(executions[OLD_B])
        self.assertMarkerOnlyStepKeepsFingerprint(new)
        self.assertRerunIsAlreadyApplied(new)
        self.assertEqual(norm_lines(new.text)[0], item.ops[1].text)


# ---------------------------------------------------------------- 真实解析器切出来的四种笔记（任务卡 6.5 第 5 条）

NEW_H1_TEXT = (
    "# 新笔记\n"
    "\n"
    "新笔记的导语。\n"
    "\n"
    "## 新口径\n"
    "\n"
    + "本周把留存的口径改成按自然周统计。" * 18
    + "\n"
    "\n"
    "需要两个人复核变更单。\n"
    "\n"
    "## 其他\n"
    "\n"
    + "其他内容。" * 70
    + "\n"
)
NEW_H1_PREFIX = "# 新笔记\n\n新笔记的导语。\n\n## 新口径\n"
NEW_H1_PARAGRAPHS = ["本周把留存的口径改成按自然周统计。" * 18, "需要两个人复核变更单。"]


class ParserShapeRoundTripTests(RoundTripCase):
    """新旧两侧的章节都由真实解析器切出来；每种关系单独一份提案，都对着原文执行。"""

    @classmethod
    def setUpClass(cls) -> None:
        sections = parse_sections(NEW, NEW_H1_TEXT)
        # 一级标题和导语被拼到第一个二级章节前面。
        assert sections[0].heading_path == "新笔记 > 新口径" and sections[0].text.startswith("# 新笔记"), sections[0]
        cls.new_section = from_parser(NEW, sections[0])

    def run_pair(self, proposal_id: str, relation: Relation, old_path: str, old_text: str, old_section: SectionInput):
        texts = {NEW: NEW_H1_TEXT, old_path: old_text}
        proposal = compile_pairs(
            proposal_id, NEW, texts, [JudgedPair(relation, self.new_section, old_section, reason="口径不同")]
        )
        item = proposal.items[0]
        self.assertEqual(item.status, ItemStatus.PENDING, item.status_detail)
        executions = execute(proposal, texts)
        for execution in executions.values():
            self.assertApplied(execution)
            self.assertMarkersOnce(execution)
            self.assertRerunIsAlreadyApplied(execution)
            if all(op.primitive == OpPrimitive.INSERT_AFTER for op in execution.step.ops):
                self.assertMarkerOnlyStepKeepsFingerprint(execution)
                self.assertOriginalLinesKept(execution)
        if NEW in executions:
            # 新笔记的一级标题、导语和自己的标题逐字节不变。
            self.assertTrue(executions[NEW].text.startswith(NEW_H1_PREFIX))
        return item, executions[old_path], executions.get(NEW)

    def assertDraftAfterMarker(self, execution: Execution, heading_index: int, draft: str) -> None:
        lines = norm_lines(execution.text)
        marker = next_nonblank(lines, heading_index)
        self.assertIn(marker_token(execution.step.ops[0].op_id), lines[marker])
        self.assertTrue(lines[marker].startswith("> [!info] 已并入 [[收件箱/新笔记#新口径]] 的内容 "), lines[marker])
        start = next_nonblank(lines, marker)
        self.assertEqual(lines[start : start + len(draft.split("\n"))], draft.split("\n"))

    def test_h1_intro_and_h2_sections_first_section(self) -> None:
        old_path = "项目/指标.md"
        body = "留存按滚动 7 天计算，每周一更新一次，口径说明见下。" * 12
        old_text = (
            f"# 指标\n\n导语：这篇记录指标口径。\n\n## 留存口径\n\n{body}\n\n最后一行说明。\n\n"
            "## 看板\n\n看板用旧口径。" + "补充说明。" * 60 + "\n"
        )
        prefix = "# 指标\n\n导语：这篇记录指标口径。\n\n## 留存口径\n"
        sections = parse_sections(old_path, old_text)
        self.assertEqual(sections[0].heading_path, "指标 > 留存口径")
        self.assertTrue(sections[0].text.startswith("# 指标\n\n导语"))
        first = from_parser(old_path, sections[0])

        item, old, _ = self.run_pair("prop_shape_h1_supersede", Relation.SUPERSEDE, old_path, old_text, first)
        lines = norm_lines(old.text)
        self.assertEqual(next_nonblank(lines, index_of(lines, "## 留存口径")), self.marker_line(old, old.step.ops[0]))
        self.assertIn("这一节已被 [[收件箱/新笔记#新口径]] 取代", old.step.ops[0].text)
        self.assertTrue(old.text.startswith(prefix))

        item, old, new = self.run_pair("prop_shape_h1_link", Relation.LINK, old_path, old_text, first)
        lines = norm_lines(old.text)
        link = self.marker_line(old, old.step.ops[0])
        self.assertEqual(next_nonblank(lines, index_of(lines, "最后一行说明。")), link)
        self.assertEqual(lines[next_nonblank(lines, link)], "## 看板")
        self.assertTrue(old.text.startswith(prefix))
        new_lines = norm_lines(new.text)
        new_link = self.marker_line(new, new.step.ops[0])
        self.assertEqual(next_nonblank(new_lines, index_of(new_lines, NEW_H1_PARAGRAPHS[1])), new_link)
        self.assertEqual(new_lines[next_nonblank(new_lines, new_link)], "## 其他")
        self.assertEqual(new.step.ops[0].text, f"> [!info] 相关：[[项目/指标#留存口径]] {marker_token(new.step.ops[0].op_id)}")

        item, old, new = self.run_pair("prop_shape_h1_merge", Relation.MERGE, old_path, old_text, first)
        self.assertEqual(
            item.draft,
            f"{body}\n\n最后一行说明。\n\n以下并入自 [[收件箱/新笔记#新口径]]：\n\n" + "\n\n".join(NEW_H1_PARAGRAPHS),
        )
        self.assertTrue(old.text.startswith(prefix))
        self.assertDraftAfterMarker(old, index_of(norm_lines(old.text), "## 留存口径"), item.draft)
        self.assertIn("## 看板", old.text)
        new_lines = norm_lines(new.text)
        self.assertEqual(next_nonblank(new_lines, index_of(new_lines, "## 新口径")), self.marker_line(new, new.step.ops[0]))
        self.assertIn("这一节已合并到 [[项目/指标#留存口径]] ", new.step.ops[0].text)

    def test_properties_and_only_an_h1(self) -> None:
        old_path = "项目/只有一级标题.md"
        properties = "---\ntitle: 只有一级标题\ntags: [a]\n---\n"
        old_text = properties + "# 唯一标题\n\n第一段正文。\n\n第二段正文。\n"
        sections = parse_sections(old_path, old_text)
        by_text = {section.text.split("\n", 1)[0]: section for section in sections}
        h1 = from_parser(old_path, by_text["# 唯一标题"])
        self.assertIsNone(h1.heading_path)
        # 解析器把属性区单独切成一段：去掉属性区后没有内容，定位失败。
        only_props = from_parser(old_path, by_text["---"])
        failed = compile_pairs("prop_shape_props_only", NEW, {NEW: NEW_H1_TEXT, old_path: old_text}, [JudgedPair(Relation.SUPERSEDE, self.new_section, only_props)])
        self.assertEqual(failed.items[0].status_detail, "locate_failed:old")

        item, old, _ = self.run_pair("prop_shape_only_h1_supersede", Relation.SUPERSEDE, old_path, old_text, h1)
        lines = norm_lines(old.text)
        self.assertEqual(next_nonblank(lines, index_of(lines, "# 唯一标题")), self.marker_line(old, old.step.ops[0]))
        self.assertTrue(old.text.startswith(properties + "# 唯一标题\n"))

        item, old, new = self.run_pair("prop_shape_only_h1_merge", Relation.MERGE, old_path, old_text, h1)
        self.assertTrue(old.text.startswith(properties + "# 唯一标题\n"))
        self.assertTrue(item.draft.startswith("第一段正文。\n\n第二段正文。\n\n以下并入自"))
        self.assertDraftAfterMarker(old, index_of(norm_lines(old.text), "# 唯一标题"), item.draft)
        # 合并只换标题之后的内容：原来的两段只剩合并稿里那一份。
        self.assertEqual(old.text.count("第一段正文。"), 1)
        self.assertIn("这一节已合并到 [[项目/只有一级标题]] ", new.step.ops[0].text)

    def test_properties_and_content_before_the_first_heading(self) -> None:
        old_path = "项目/属性笔记.md"
        properties = "---\ntitle: 属性笔记\ntags: [指标]\n---\n"
        old_text = properties + "\n开头的介绍。\n介绍第二行。\n\n## 小节\n\n小节正文。\n"
        sections = parse_sections(old_path, old_text)
        preamble = from_parser(old_path, sections[0])
        # 解析器给的这一段带着属性区，没有标题。
        self.assertIsNone(preamble.heading_path)
        self.assertTrue(preamble.text.startswith("---\n"))

        # 取代：标记插在属性区结尾那一行之后，执行器接受。
        item, old, _ = self.run_pair("prop_shape_pre_supersede", Relation.SUPERSEDE, old_path, old_text, preamble)
        self.assertEqual((item.ops[0].line, item.ops[0].line_text), (4, "---"))
        lines = norm_lines(old.text)
        marker = self.marker_line(old, old.step.ops[0])
        self.assertEqual(next_nonblank(lines, 3), marker)
        self.assertEqual(lines[next_nonblank(lines, marker)], "开头的介绍。")
        self.assertTrue(old.text.startswith(properties))

        # 合并：替换属性区之后的那一段，属性区逐字节不变。
        item, old, _ = self.run_pair("prop_shape_pre_merge", Relation.MERGE, old_path, old_text, preamble)
        self.assertTrue(old.text.startswith(properties))
        self.assertTrue(item.draft.startswith("开头的介绍。\n介绍第二行。\n\n以下并入自"))
        self.assertNotIn("title", item.draft)
        self.assertDraftAfterMarker(old, 3, item.draft)
        self.assertIn("\n## 小节\n\n小节正文。\n", old.text)

        # 互链：写在这一段最后一行之后，链接只指到笔记。
        item, old, new = self.run_pair("prop_shape_pre_link", Relation.LINK, old_path, old_text, preamble)
        lines = norm_lines(old.text)
        link = self.marker_line(old, old.step.ops[0])
        self.assertEqual(next_nonblank(lines, index_of(lines, "介绍第二行。")), link)
        self.assertEqual(lines[next_nonblank(lines, link)], "## 小节")
        self.assertEqual(new.step.ops[0].text, f"> [!info] 相关：[[项目/属性笔记]] {marker_token(new.step.ops[0].op_id)}")

    def test_small_sections_merged_into_one(self) -> None:
        old_path = "项目/合集.md"
        old_text = "# 合集\n\n## 甲\n\n甲很短。\n\n## 乙\n\n乙也短。\n\n## 丙\n\n丙还是短。\n"
        sections = parse_sections(old_path, old_text)
        self.assertEqual(len(sections), 1)
        self.assertEqual(sections[0].heading_path, "合集 > 甲")
        self.assertEqual(sections[0].member_heading_paths, ["合集 > 甲", "合集 > 乙", "合集 > 丙"])
        merged = from_parser(old_path, sections[0])

        item, old, _ = self.run_pair("prop_shape_small_supersede", Relation.SUPERSEDE, old_path, old_text, merged)
        lines = norm_lines(old.text)
        self.assertEqual(next_nonblank(lines, index_of(lines, "## 甲")), self.marker_line(old, old.step.ops[0]))
        # 一组三个小章节：标记写明范围（6.6.2），位置仍在第一个小标题下。
        self.assertEqual(
            lines[self.marker_line(old, old.step.ops[0])],
            f"> [!warning] 从“甲”到“丙”这几节已被 [[收件箱/新笔记#新口径]] 取代 {marker_token(old.step.ops[0].op_id)}",
        )
        self.assertNotIn("这一节", old.text)

        item, old, new = self.run_pair("prop_shape_small_merge", Relation.MERGE, old_path, old_text, merged)
        self.assertTrue(item.draft.startswith("甲很短。\n\n## 乙\n\n乙也短。\n\n## 丙\n\n丙还是短。\n\n以下并入自"))
        self.assertTrue(old.text.startswith("# 合集\n\n## 甲\n"))
        self.assertDraftAfterMarker(old, index_of(norm_lines(old.text), "## 甲"), item.draft)
        for heading in ("## 乙", "## 丙"):
            self.assertEqual(norm_lines(old.text).count(heading), 1)
        self.assertIn("这一节已合并到 [[项目/合集#甲]] ", new.step.ops[0].text)

        item, old, _ = self.run_pair("prop_shape_small_link", Relation.LINK, old_path, old_text, merged)
        lines = norm_lines(old.text)
        self.assertEqual(next_nonblank(lines, index_of(lines, "丙还是短。")), self.marker_line(old, old.step.ops[0]))
        # 互链那一行不变：不写“这一节”，也不写范围。
        self.assertEqual(old.step.ops[0].text, f"> [!info] 相关：[[收件箱/新笔记#新口径]] {marker_token(old.step.ops[0].op_id)}")

    def test_small_new_sections_merged_marker_names_the_range(self) -> None:
        new_path = "收件箱/小节合集.md"
        new_text = "# 小节合集\n\n## 新甲\n\n发布前先在预发环境跑一遍冒烟测试。\n\n## 新乙\n\n需要两个人复核变更单。\n"
        sections = parse_sections(new_path, new_text)
        self.assertEqual([section.heading_path for section in sections], ["小节合集 > 新甲"])
        old_path = "流程/发布.md"
        old_sections = parse_sections(old_path, OLD_B_TEXT)
        old_section = next(section for section in old_sections if section.text.startswith("# 发布\n\n## 发布检查"))
        texts = {new_path: new_text, old_path: OLD_B_TEXT}
        proposal = compile_pairs(
            "prop_shape_small_new",
            new_path,
            texts,
            [JudgedPair(Relation.MERGE, from_parser(new_path, sections[0]), from_parser(old_path, old_section))],
        )
        item = proposal.items[0]
        self.assertEqual(item.status, ItemStatus.PENDING, item.status_detail)
        executions = execute(proposal, texts)
        new = executions[new_path]
        for execution in executions.values():
            self.assertApplied(execution)
            self.assertMarkersOnce(execution)
            self.assertRerunIsAlreadyApplied(execution)
        self.assertMarkerOnlyStepKeepsFingerprint(new)
        lines = norm_lines(new.text)
        marker = self.marker_line(new, new.step.ops[0])
        self.assertEqual(next_nonblank(lines, index_of(lines, "## 新甲")), marker)
        self.assertEqual(
            lines[marker], f"> [!info] 从“新甲”到“新乙”这几节已合并到 [[流程/发布#发布检查]] {marker_token(new.step.ops[0].op_id)}"
        )
        # 旧笔记一侧的“已并入……的内容”不变。
        old_lines = norm_lines(executions[old_path].text)
        self.assertTrue(old_lines[next_nonblank(old_lines, index_of(old_lines, "## 发布检查"))].startswith("> [!info] 已并入 [[收件箱/小节合集#新甲]] 的内容 "))


# ---------------------------------------------------------------- 已有标记、链接退化、用户改稿


class ContentEdgeTests(RoundTripCase):
    def test_existing_system_markers_do_not_disturb_location_draft_or_survive(self) -> None:
        old_path = "项目/有旧标记.md"
        old_marker_body = f"> [!info] 相关：[[别处#某节]] —— 早先的提案 {FOREIGN_MARKER_A}"
        old_marker_end = f"> [!info] 相关：[[另一处]] —— 早先的另一条 {FOREIGN_MARKER_B}"
        old_text = (
            "## 发布检查\n"
            "\n"
            "发布前先在预发环境跑一遍冒烟测试。\n"
            "\n"
            f"{old_marker_body}\n"
            "\n"
            "检查清单放在共享盘。\n"
            "\n"
            "## 回滚\n"
            "回滚按手册执行。\n"
            "\n"
            f"{old_marker_end}\n"
            "\n"
            "## 附录\n"
            "无。\n"
        )
        # 解析器不认识系统标记行，给的章节正文里带着它们。
        merge_section = SectionInput(
            old_path,
            f"## 发布检查\n\n发布前先在预发环境跑一遍冒烟测试。\n\n{old_marker_body}\n\n检查清单放在共享盘。",
            start_line=1,
        )
        link_section = SectionInput(old_path, f"## 回滚\n回滚按手册执行。\n\n{old_marker_end}", start_line=9)
        texts = {NEW: NEW_TEXT, old_path: old_text}
        proposal = compile_pairs(
            "prop_rt_markers",
            NEW,
            texts,
            [
                JudgedPair(Relation.MERGE, MAIN_PAIRS[2].new_section, merge_section),
                JudgedPair(Relation.LINK, MAIN_PAIRS[0].new_section, link_section),
            ],
        )
        merge, link = proposal.items
        self.assertEqual((merge.status, link.status), (ItemStatus.PENDING, ItemStatus.PENDING))
        body = merge.ops[0]
        self.assertEqual((body.line, body.line_text, body.end_line, body.end_text), (2, "发布前先在预发环境跑一遍冒烟测试。", 3, "检查清单放在共享盘。"))
        self.assertEqual((link.ops[0].line, link.ops[0].line_text), (5, "回滚按手册执行。"))
        self.assertNotIn("%%ks:", merge.draft)
        self.assertTrue(merge.draft.startswith("发布前先在预发环境跑一遍冒烟测试。\n\n\n检查清单放在共享盘。\n\n以下并入自"))

        execution = execute(proposal, texts)[old_path]
        self.assertApplied(execution)
        self.assertMarkersOnce(execution)
        self.assertRerunIsAlreadyApplied(execution)
        self.assertEqual(execution.text.count(FOREIGN_MARKER_A), 1)
        self.assertEqual(execution.text.count(FOREIGN_MARKER_B), 1)
        lines = norm_lines(execution.text)
        self.assertIn(old_marker_body, lines)
        self.assertIn(old_marker_end, lines)
        # 新的互链标记写在旧标记之后、下一个标题之前。
        new_link = self.marker_line(execution, execution.step.ops[1])
        self.assertGreater(new_link, index_of(lines, old_marker_end))
        self.assertEqual(lines[next_nonblank(lines, new_link)], "## 附录")

    def test_duplicate_heading_and_brackets_in_heading_link_to_the_note(self) -> None:
        new_path = "收件箱/周记.md"
        new_text = "## 小结\n\n这周把留存口径改成了按自然周。\n\n## 其他\n\n### 小结\n\n别的事情。\n"
        old_path = "项目/待办.md"
        old_text = "## 任务 [x] 完成\n\n留存口径已经改好。\n"
        texts = {new_path: new_text, old_path: old_text}
        proposal = compile_pairs(
            "prop_rt_names",
            new_path,
            texts,
            [
                JudgedPair(
                    Relation.LINK,
                    SectionInput(new_path, "## 小结\n\n这周把留存口径改成了按自然周。", "小结", start_line=1),
                    SectionInput(old_path, "## 任务 [x] 完成\n\n留存口径已经改好。", "任务 [x] 完成", start_line=1),
                    reason="同一件事的计划和结果",
                )
            ],
        )
        item = proposal.items[0]
        self.assertEqual(item.status, ItemStatus.PENDING, item.status_detail)
        executions = execute(proposal, texts)
        for path, target in ((old_path, "[[收件箱/周记]]"), (new_path, "[[项目/待办]]")):
            with self.subTest(note=path):
                execution = executions[path]
                self.assertApplied(execution)
                self.assertMarkerOnlyStepKeepsFingerprint(execution)
                line = norm_lines(execution.text)[self.marker_line(execution, execution.step.ops[0])]
                self.assertEqual(line, f"> [!info] 相关：{target} {marker_token(execution.step.ops[0].op_id)}")
                self.assertNotIn("同一件事的计划和结果", execution.text)

    def test_edited_drafts_are_what_gets_written(self) -> None:
        proposal = compile_pairs("prop_rt_edit", NEW, MAIN_TEXTS, MAIN_PAIRS)
        link, _, merge = proposal.items
        edited_merge = "我自己重写的合并稿。\n\n- 预发环境冒烟\n- 两人复核"
        edited_link = " —— 我改过的区别说明"
        executions = execute(proposal, MAIN_TEXTS, draft_edits={merge.item_id: edited_merge, link.item_id: edited_link})
        merged = executions[OLD_B]
        self.assertApplied(merged)
        lines = norm_lines(merged.text)
        marker = next_nonblank(lines, index_of(lines, "## 发布检查"))
        self.assertIn(marker_token(merged.step.ops[0].op_id), lines[marker])
        start = next_nonblank(lines, marker)
        self.assertEqual(lines[start : start + 4], edited_merge.split("\n"))
        self.assertNotIn("以下并入自", merged.text)
        self.assertNotIn(merge.draft, merged.text)
        for path, target in ((OLD_A, "[[收件箱/新笔记#指标口径]]"), (NEW, "[[项目/指标#留存口径]]")):
            with self.subTest(note=path):
                self.assertApplied(executions[path])
                self.assertIn(f"> [!info] 相关：{target} —— 我改过的区别说明 %%ks:op_", executions[path].text)

    def test_link_draft_empty_or_with_a_note_is_written_as_is(self) -> None:
        # 6.6.1：互链稿子为空，或者是审批面板拼的 " —— 说明"；两种真实执行器都接受。
        link_pair = MAIN_PAIRS[0]
        texts = {NEW: NEW_TEXT, OLD_A: OLD_A_TEXT}
        for label, edit, tail in (("empty", None, ""), ("with note", " —— 两边口径不同", " —— 两边口径不同")):
            with self.subTest(draft=label):
                proposal = compile_pairs(f"prop_rt_link_{label.replace(' ', '_')}", NEW, texts, [link_pair])
                item = proposal.items[0]
                self.assertEqual((item.status, item.draft), (ItemStatus.PENDING, ""))
                edits = {item.item_id: edit} if edit is not None else None
                executions = execute(proposal, texts, draft_edits=edits)
                for path, target in ((OLD_A, "[[收件箱/新笔记#指标口径]]"), (NEW, "[[项目/指标#留存口径]]")):
                    execution = executions[path]
                    self.assertApplied(execution)
                    self.assertMarkersOnce(execution)
                    self.assertMarkerOnlyStepKeepsFingerprint(execution)
                    self.assertRerunIsAlreadyApplied(execution)
                    self.assertOriginalLinesKept(execution)
                    op = execution.step.ops[0]
                    line = norm_lines(execution.text)[self.marker_line(execution, op)]
                    self.assertEqual(line, f"> [!info] 相关：{target}{tail} {marker_token(op.op_id)}")
                    self.assertNotIn(link_pair.reason, execution.text)


# ---------------------------------------------------------------- 安全位置判定和执行器逐条对上

PARITY_NOTES = {
    "fences": (
        "---\n"
        "title: 混合\n"
        "tags: [a]\n"
        "---\n"
        "\n"
        "前言。\n"
        "\n"
        "  ```py\n"
        "  x = 1\n"
        "  ```\n"
        "\n"
        "> ```\n"
        "> 引用里的代码\n"
        "> ```\n"
        "- ~~~\n"
        "  列表里的围栏\n"
        "  ~~~\n"
        "````\n"
        "```\n"
        "内层\n"
        "```\n"
        "````\n"
        "~~~ a`b\n"
        "x\n"
        "~~~\n"
        "```js`x\n"
        "不是围栏\n"
        f"> [!info] 旧标记 {FOREIGN_MARKER_A}\n"
        "\n"
        "中间。\n"
        f"```{FOREIGN_MARKER_B}\n"
        "标记行开的围栏\n"
        "```\n"
        "1. ```\n"
        "没闭合\n"
        "到文件尾\n"
    ),
    "unclosed_properties": "---\ntitle: x\n--- \n正文。\n更多。\n",
    "properties_after_blank": "\n\n---   \na: 1\n---\n正文。\n```\n代码\n```\n结尾。\n",
}


class SafePositionParityTests(RoundTripCase):
    """编译器认为安全的位置，执行器一定接受；编译器拒的，执行器也拒（逐条移植，不宽不窄）。"""

    def run_many(self, jobs: list[tuple[str, WritebackStep]]) -> list[dict]:
        with ThreadPoolExecutor(max_workers=4) as pool:
            return [result for _, result in pool.map(lambda job: run_executor(*job), jobs)]

    def single_op_step(self, note: str, op: WritebackOp) -> WritebackStep:
        return WritebackStep(
            step_id="step_parity", proposal_id="prop_parity", seq=0, note_path="p.md", base_fingerprint=fingerprint(note), ops=[op]
        )

    def test_insert_positions_match_the_executor(self) -> None:
        op_id = "op_aaaaaaaaaaa1"
        for name, note in PARITY_NOTES.items():
            view = _NoteView(note)
            logical = logical_lines(note)
            lines = list(range(0, len(logical) + 1))
            jobs = []
            for line in lines:
                op = WritebackOp(
                    op_id=op_id, item_id="i", note_path="p.md", kind=OpKind.LINK, primitive=OpPrimitive.INSERT_AFTER,
                    line=line, line_text="" if line == 0 else logical[line - 1].text, text=f"> [!info] 对照 {marker_token(op_id)}",
                )
                jobs.append((note, self.single_op_step(note, op)))
            results = self.run_many(jobs)
            safe_lines = []
            for line, result in zip(lines, results):
                with self.subTest(note=name, line=line):
                    safe = view.insert_is_safe(line)
                    self.assertEqual(safe, result["outcome"] == "applied", result)
                    if not safe:
                        self.assertIn(result.get("error_code"), {"unsafe_position", "anchor_mismatch"})
                    if safe:
                        safe_lines.append(line)
            # 每篇都既有安全也有不安全的位置（“没闭合的属性区”除外），对照才有意义。
            if name == "unclosed_properties":
                self.assertEqual(safe_lines, [])
            else:
                self.assertTrue(0 < len(safe_lines) < len(lines), (name, safe_lines))

    def test_replace_ranges_match_the_executor(self) -> None:
        op_id = "op_bbbbbbbbbbb2"
        for name, note in PARITY_NOTES.items():
            view = _NoteView(note)
            logical = logical_lines(note)
            ranges = [(start, end) for start in range(1, len(logical) + 1) for end in range(start, min(start + 3, len(logical) + 1))]
            jobs = []
            for start, end in ranges:
                op = WritebackOp(
                    op_id=op_id, item_id="i", note_path="p.md", kind=OpKind.MERGE_BODY, primitive=OpPrimitive.REPLACE_LINES,
                    line=start, line_text=logical[start - 1].text, end_line=end, end_text=logical[end - 1].text,
                    text=f"> [!info] 对照 {marker_token(op_id)}\n\n替换的正文",
                )
                jobs.append((note, self.single_op_step(note, op)))
            results = self.run_many(jobs)
            for (start, end), result in zip(ranges, results):
                with self.subTest(note=name, start=start, end=end):
                    safe = view.replace_is_safe(start, end)
                    self.assertEqual(safe, result["outcome"] == "applied", result)
                    if not safe:
                        self.assertEqual(result.get("error_code"), "unsafe_position")


if __name__ == "__main__":
    unittest.main()
