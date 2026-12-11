"""W13：用真实模型跑互链取舍的编造用例（开发 / 留出），把每条的结论和那句话、按类的汇总、用量和版本原样打印出来。

    set -a; source backend/.env; set +a
    backend/.venv/bin/python eval/writeback/link_select_check.py --cases eval/writeback/link_select_cases/dev.json [--out <目录>] [--thinking default|off]

每篇新笔记调一次 `app.writeback.link_select.select_links`：和线上同一个函数、同一份提示词，对话配置也用线上的
`load_chat_config`（`KS_RELATION_*`，可以退回 `KS_CLOUD_*`）。账本（`ledger.jsonl`）和轨迹（`traces.jsonl`，含
用例原文）写到 `--out`，不给时新建一个临时目录。用例格式见 W13 卡第 9 节。`--thinking off`（E3a）让取舍的调用关掉
思考（和线上 `KS_RELATION_LINK_SELECT_THINKING=off` 同一个参数），“模型”那一行会标出来，提示词换成
`link_select_v2`（E3c，“提示词”那一行打印实际用的版本和文件）；默认不变（带思考，`link_select_v1`）。

打印：每条用例的类别、期望、结论、方向对不对、那句话；按类汇总 `expansion 留下 k/n`、`same_topic 去掉 k/n`、
留下的 expansion 里方向对的 k/n；调用次数、token、费用（`eval/relations/prices.json`）；模型名、提示词版本和
提示词文件的 sha256、用例文件的 sha256、代码版本和工作区是否干净。达不达标由主控对照事先定的标准判断，脚本不判。

退出码：0 每篇的取舍都做成了；1 有一篇取舍失败（`failed`）；2 用例文件不合格，或者对话模型没有配置。
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.ledger import Ledger, cost_of, load_prices  # noqa: E402
from app.relations.llm import THINKING_DISABLED, load_chat_config  # noqa: E402
from app.writeback.jobs import git_code_version  # noqa: E402
from app.writeback.link_select import (  # noqa: E402
    GAP_SIDES,
    PROMPT_PATHS,
    STATUS_OK,
    LinkToSelect,
    LinkVerdict,
    prompt_version_for,
    select_links,
)

PRICES_PATH = ROOT_DIR / "eval" / "relations" / "prices.json"
KIND_EXPANSION = "expansion"
KIND_SAME_TOPIC = "same_topic"
EXPECT_BY_KIND = {KIND_EXPANSION: "keep", KIND_SAME_TOPIC: "drop"}


class CaseFileError(ValueError):
    """用例文件不合格。消息里只有位置和原因，不带正文。"""


@dataclass(frozen=True)
class Case:
    case_id: str
    kind: str
    expect: str
    gap_side: str | None
    link: LinkToSelect


@dataclass(frozen=True)
class NoteCases:
    new_note_path: str
    cases: tuple[Case, ...]


# ---------------------------------------------------------------- 读用例


def _require_str(value: object, where: str, *, allow_none: bool = False) -> str | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or not value.strip():
        raise CaseFileError(f"{where}：应当是非空字符串")
    return value


def load_cases(path: Path) -> tuple[str, list[NoteCases]]:
    """读用例文件并检查格式（W13 卡第 9 节）。返回 (split, 按新笔记分好的用例)。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CaseFileError(f"读不出用例文件：{exc.__class__.__name__}") from exc
    if not isinstance(data, dict) or data.get("version") != 1:
        raise CaseFileError("顶层应当是对象，且 version 为 1")
    split = _require_str(data.get("split"), "split")
    notes = data.get("notes")
    if not isinstance(notes, list) or not notes:
        raise CaseFileError("notes 应当是非空数组")
    seen_ids: set[str] = set()
    result: list[NoteCases] = []
    for n, note in enumerate(notes):
        where = f"notes[{n}]"
        if not isinstance(note, dict):
            raise CaseFileError(f"{where}：应当是对象")
        new_path = _require_str(note.get("new_note_path"), f"{where}.new_note_path")
        sections = note.get("sections")
        if not isinstance(sections, list) or not sections:
            raise CaseFileError(f"{where}.sections：应当是非空数组")
        cases: list[Case] = []
        for s, section in enumerate(sections):
            swhere = f"{where}.sections[{s}]"
            if not isinstance(section, dict):
                raise CaseFileError(f"{swhere}：应当是对象")
            new_heading = _require_str(section.get("heading_path"), f"{swhere}.heading_path", allow_none=True)
            new_text = _require_str(section.get("text"), f"{swhere}.text")
            candidates = section.get("candidates")
            if not isinstance(candidates, list) or not candidates:
                raise CaseFileError(f"{swhere}.candidates：应当是非空数组")
            for c, candidate in enumerate(candidates):
                cwhere = f"{swhere}.candidates[{c}]"
                if not isinstance(candidate, dict):
                    raise CaseFileError(f"{cwhere}：应当是对象")
                case_id = _require_str(candidate.get("id"), f"{cwhere}.id")
                if case_id in seen_ids:
                    raise CaseFileError(f"{cwhere}.id：编号 {case_id} 重复")
                seen_ids.add(case_id)
                kind = candidate.get("kind")
                if kind not in EXPECT_BY_KIND:
                    raise CaseFileError(f"{cwhere}.kind：应当是 expansion 或 same_topic")
                expect = candidate.get("expect")
                if expect != EXPECT_BY_KIND[kind]:
                    raise CaseFileError(f"{cwhere}.expect：{kind} 的期望应当是 {EXPECT_BY_KIND[kind]}")
                gap_side = candidate.get("gap_side")
                if kind == KIND_EXPANSION and gap_side not in GAP_SIDES:
                    raise CaseFileError(f"{cwhere}.gap_side：expansion 要写 new 或 old")
                if kind == KIND_SAME_TOPIC and gap_side is not None:
                    raise CaseFileError(f"{cwhere}.gap_side：same_topic 不写 gap_side")
                cases.append(
                    Case(
                        case_id=case_id,
                        kind=kind,
                        expect=expect,
                        gap_side=gap_side,
                        link=LinkToSelect(
                            new_note_path=new_path,
                            new_heading_path=new_heading,
                            new_text=new_text,
                            old_note_path=_require_str(candidate.get("old_note_path"), f"{cwhere}.old_note_path"),
                            old_heading_path=_require_str(
                                candidate.get("heading_path"), f"{cwhere}.heading_path", allow_none=True
                            ),
                            old_text=_require_str(candidate.get("text"), f"{cwhere}.text"),
                        ),
                    )
                )
        result.append(NoteCases(new_note_path=new_path, cases=tuple(cases)))
    return split, result


# ---------------------------------------------------------------- 小工具


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git_worktree_dirty(root: Path) -> bool | None:
    """工作区有没有未提交的改动（含没跟踪的文件，不含忽略的）；拿不到时为 None。
    和 `eval/writeback/usage_report.py` 的同名函数同一个口径。"""
    try:
        completed = subprocess.run(
            ["git", "status", "--porcelain"], cwd=root, capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return bool(completed.stdout.strip())


def _ratio(k: int, n: int) -> str:
    return f"{k}/{n}" if n else "0/0（没有这一类）"


def _verdict_text(verdict: LinkVerdict | None) -> str:
    if verdict is None:
        return "没有结论（取舍失败）"
    return f"留（{verdict.gap_side}）" if verdict.keep else "不留"


def _expect_text(case: Case) -> str:
    return f"留（{case.gap_side}）" if case.expect == "keep" else "不留"


def _direction_text(case: Case, verdict: LinkVerdict | None) -> str:
    if verdict is None or not verdict.keep or case.kind != KIND_EXPANSION:
        return "—"
    return "对" if verdict.gap_side == case.gap_side else "错"


# ---------------------------------------------------------------- 主流程


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="link_select_check.py",
        description="用真实模型跑互链取舍（W13）的编造用例，打印每条的结论和那句话、按类汇总、用量和版本信息。",
    )
    parser.add_argument("--cases", required=True, type=Path, help="用例文件（W13 卡第 9 节的格式）。")
    parser.add_argument("--out", type=Path, default=None, help="账本和轨迹写到这里（默认新建一个临时目录）。")
    parser.add_argument(
        "--thinking",
        choices=("default", "off"),
        default="default",
        help="off：取舍的调用关掉思考（线上 KS_RELATION_LINK_SELECT_THINKING=off 的样子）；默认 default，请求和以前相同。",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    cases_path: Path = args.cases
    try:
        split, notes = load_cases(cases_path)
    except CaseFileError as exc:
        print(f"用例文件不合格：{exc}", file=sys.stderr)
        return 2
    chat_config = load_chat_config(os.environ)
    if not (chat_config.base_url and chat_config.model):
        print(
            "对话模型没有配置：设 KS_RELATION_BASE_URL / KS_RELATION_MODEL（或 KS_CLOUD_*）；"
            "先 `set -a; source backend/.env; set +a` 再运行。",
            file=sys.stderr,
        )
        return 2

    out_dir = args.out if args.out is not None else Path(tempfile.mkdtemp(prefix="link_select_check_"))
    out_dir.mkdir(parents=True, exist_ok=True)
    run_id = f"link-select-{split}-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    ledger = Ledger(out_dir / "ledger.jsonl")
    dirty = git_worktree_dirty(ROOT_DIR)
    dirty_text = {True: "工作区有未提交的改动", False: "工作区干净", None: "拿不到工作区状态"}[dirty]

    thinking = THINKING_DISABLED if args.thinking == "off" else None
    # 打印的是这次实际用的那一版（E3c：关掉思考用 v2），和 `select_links` 同一个选法。
    prompt_version = prompt_version_for(thinking if thinking is not None else chat_config.thinking)
    prompt_path = PROMPT_PATHS[prompt_version]
    print(f"用例: {cases_path}（split={split}，sha256 {sha256_of(cases_path)}）")
    print(f"提示词: {prompt_version}（{prompt_path.relative_to(ROOT_DIR)}，sha256 {sha256_of(prompt_path)}）")
    print(
        f"模型: {chat_config.model}（provider {chat_config.provider or '未填'}）"
        + ("；思考：关掉（thinking disabled）" if thinking is not None else "")
    )
    print(f"代码版本: {git_code_version(ROOT_DIR) or '拿不到'}（{dirty_text}）")
    print(f"输出目录: {out_dir}（run_id {run_id}）")

    failed_notes = 0
    tallies = {
        "expansion_total": 0, "expansion_kept": 0, "expansion_kept_direction_ok": 0,
        "same_topic_total": 0, "same_topic_dropped": 0, "no_verdict": 0,
    }
    for note in notes:
        selection = select_links(
            [case.link for case in note.cases],
            chat_config=chat_config,
            ledger=ledger,
            run_id=run_id,
            new_note_key=note.new_note_path,
            out_dir=out_dir,
            thinking=thinking,
        )
        ok = selection.status == STATUS_OK
        failed_notes += 0 if ok else 1
        verdicts: list[LinkVerdict | None] = list(selection.verdicts) if ok else [None] * len(note.cases)
        print()
        print(f"== {note.new_note_path}：取舍 {selection.status}（chat() 调用 {len(selection.call_ids)} 次）")
        for case, verdict in zip(note.cases, verdicts):
            sentence = verdict.sentence if verdict is not None and verdict.keep else ""
            print(
                f"{case.case_id}  {case.kind:<10}  期望 {_expect_text(case):<7}  结论 {_verdict_text(verdict):<7}  "
                f"方向 {_direction_text(case, verdict)}  {sentence}".rstrip()
            )
            if verdict is None:
                tallies["no_verdict"] += 1
            if case.kind == KIND_EXPANSION:
                tallies["expansion_total"] += 1
                if verdict is not None and verdict.keep:
                    tallies["expansion_kept"] += 1
                    tallies["expansion_kept_direction_ok"] += int(verdict.gap_side == case.gap_side)
            else:
                tallies["same_topic_total"] += 1
                if verdict is not None and not verdict.keep:
                    tallies["same_topic_dropped"] += 1

    records = [record for record in ledger.records() if record.run_id == run_id]
    prices = load_prices(PRICES_PATH)
    currency = prices.get("currency")
    costs = [cost_of(record, prices) for record in records]  # type: ignore[arg-type]
    priced = [cost for cost in costs if cost is not None]

    print()
    print("== 汇总")
    print(f"expansion 留下 {_ratio(tallies['expansion_kept'], tallies['expansion_total'])}")
    print(f"same_topic 去掉 {_ratio(tallies['same_topic_dropped'], tallies['same_topic_total'])}")
    print(
        f"留下的 expansion 里方向对的 {_ratio(tallies['expansion_kept_direction_ok'], tallies['expansion_kept'])}"
    )
    print(f"取舍失败的新笔记 {failed_notes}/{len(notes)}（没有结论的用例 {tallies['no_verdict']} 条，上面两类里都不算做到）")
    print(
        f"调用: {len(records)} 次 HTTP 尝试（失败 {sum(1 for record in records if record.status == 'failed')}），"
        f"输入 {sum(record.input_tokens for record in records)} token"
        f"（缓存命中 {sum(record.cached_input_tokens for record in records)}），"
        f"输出 {sum(record.output_tokens for record in records)} token"
    )
    print(
        f"费用: {sum(priced):.6f} {currency or ''}（有价格 {len(priced)} 次；没有价格 {len(costs) - len(priced)} 次，未计入）"
    )
    return 1 if failed_notes else 0


if __name__ == "__main__":
    raise SystemExit(main())
