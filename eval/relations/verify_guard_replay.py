"""E3b1: replay the guard "a retreat from merge / supersede needs real grounds"
on system C runs, and print counts only.

    backend/.venv/bin/python eval/relations/verify_guard_replay.py \\
        --run <C run dir> [<C run dir> ...] [--labels <labels.jsonl> ...]

Reads each run directory's ``trajectories.jsonl`` (written by
``run_verify.py --system C``). A *retreat* is a pair B+ judged merge or
supersede for which C handed in a result (``stop_reason == "finished"``)
whose relation is neither merge nor supersede -- the very case
``Verifier(guarded=True)`` checks. Each retreat is judged with the guard's
own functions (``app.relations.verify.retreat_has_grounds``, which uses
``history_points_earlier``): the ``section_history`` results are parsed back
from the step records' ``observation`` (the text the model was shown; one
that does not parse is counted on its own line and gives no grounds), and the
evidence locations are read from ``final.evidence``. A trajectory on which
the guard already ran and refused (``"guard": "retreat_unsupported"``)
counts as without grounds.

A pair whose result was merge or supersede but whose final relation is not
(the "one merge or supersede per new section" rule downgraded it after
checking) is not a retreat -- the guard never sees it -- and is counted on
its own line.

``--labels`` (optional; one per ``--run``, in the same order): the gold
labels of that run's data set. Whose labels count is decided by the run
manifest's ``dataset_version``, as in scoring (``replay-v2``: primary;
``revision-v1`` / ``planted-v1``: program); the latest label per pair wins.
A labelled retreat is *right* when the label is neither merge nor
supersede, *wrong* when it is one of them.

stdout carries counts only: no paths, titles, text or pair ids. This is an
after-the-fact replay on runs made without the guard; it does not change
any run. Exit code 0, or 1 on bad input.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
import json
from pathlib import Path
import sys
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.contracts import L3, LabelRecord  # noqa: E402
from app.relations.hard_scoring import GOLD_ANNOTATOR, gold_labels  # noqa: E402
from app.relations.jsonl import read_jsonl  # noqa: E402
from app.relations.verify import RETREAT_UNSUPPORTED_FLAG, retreat_has_grounds  # noqa: E402

L3_VALUES = frozenset(relation.value for relation in L3)
KINDS = ("history", "quote", "both", "none")  # which grounds a retreat had ("none": no grounds)
GROUPS = ("right", "wrong", "unlabeled")


@dataclass
class Tally:
    escalated: int = 0
    retreats: Counter = field(default_factory=Counter)  # (group, kind) -> count
    downgraded: int = 0  # result merge/supersede, final not: not a retreat
    unparsed: int = 0  # section_history observations of retreats that did not parse

    def add(self, other: "Tally") -> None:
        self.escalated += other.escalated
        self.retreats.update(other.retreats)
        self.downgraded += other.downgraded
        self.unparsed += other.unparsed


def _history_outputs(trajectory: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    """The ``section_history`` results the model was shown, and how many did not parse."""
    outputs: list[dict[str, Any]] = []
    unparsed = 0
    for step in trajectory.get("steps") or []:
        if not isinstance(step, dict) or step.get("action") != "section_history" or step.get("status") != "ok":
            continue
        try:
            output = json.loads(step.get("observation") or "")
        except ValueError:
            output = None
        if isinstance(output, dict):
            outputs.append(output)
        else:
            unparsed += 1
    return outputs, unparsed


def grounds_kind(trajectory: dict[str, Any]) -> tuple[str, int]:
    """``(kind, unparsed section_history observations)`` for one retreat."""
    if trajectory.get("guard") == RETREAT_UNSUPPORTED_FLAG:
        return "none", 0
    outputs, unparsed = _history_outputs(trajectory)
    evidence = (trajectory.get("final") or {}).get("evidence") or []
    by_history = retreat_has_grounds(outputs, [])
    by_quote = retreat_has_grounds([], evidence)
    if by_history and by_quote:
        return "both", unparsed
    if by_history:
        return "history", unparsed
    return ("quote" if by_quote else "none"), unparsed


def replay(trajectories: list[dict[str, Any]], gold: dict[str, LabelRecord] | None) -> Tally:
    tally = Tally(escalated=len(trajectories))
    for trajectory in trajectories:
        if (trajectory.get("initial") or {}).get("relation") not in L3_VALUES:
            continue
        result = trajectory.get("result")
        if trajectory.get("stop_reason") != "finished" or not isinstance(result, dict):
            continue
        if result.get("relation") in L3_VALUES:
            if (trajectory.get("final") or {}).get("relation") not in L3_VALUES:
                tally.downgraded += 1
            continue
        kind, unparsed = grounds_kind(trajectory)
        tally.unparsed += unparsed
        label = gold.get(str(trajectory.get("pair_id"))) if gold is not None else None
        group = "unlabeled" if label is None else ("wrong" if label.label in L3 else "right")
        tally.retreats[(group, kind)] += 1
    return tally


def _load_trajectories(run_dir: Path, index: int) -> list[dict[str, Any]]:
    path = run_dir / "trajectories.jsonl"
    if not path.is_file():
        raise ValueError(f"第 {index} 个 --run 目录里没有 trajectories.jsonl")
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict) or row.get("system") != "C":
            raise ValueError(f"第 {index} 个 --run 不是方案 C 的运行（轨迹的 system 不是 C）")
        rows.append(row)
    return rows


def _load_gold(labels_path: Path, run_dir: Path, index: int) -> dict[str, LabelRecord]:
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"第 {index} 个 --run 目录里没有 manifest.json，不知道该用谁的标签")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    version = (manifest.get("config") or {}).get("dataset_version") if isinstance(manifest, dict) else None
    annotator = GOLD_ANNOTATOR.get(str(version))
    if annotator is None:
        raise ValueError(f"第 {index} 个 --run 的数据集 {version!r} 不认识，不知道该用谁的标签")
    if not labels_path.is_file():
        raise ValueError(f"第 {index} 个 --labels 文件不存在")
    records = [record for record in read_jsonl(labels_path, LabelRecord) if isinstance(record, LabelRecord)]
    return gold_labels(records, annotator)


def _describe(retreats: Counter, groups: tuple[str, ...]) -> str:
    def n(kind: str) -> int:
        return sum(count for (group, k), count in retreats.items() if k == kind and group in groups)

    grounded = n("history") + n("quote") + n("both")
    return (
        f"{grounded + n('none')} 次：有凭据 {grounded}"
        f"（只靠修改历史 {n('history')}、只靠摘录 {n('quote')}、两样都有 {n('both')}），没有凭据 {n('none')}"
    )


def _print(name: str, tally: Tally, labelled: bool) -> None:
    print(f"{name}：送去查证 {tally.escalated} 对；撤回（初判合并或取代、交了结果、结果不是合并也不是取代）"
          + _describe(tally.retreats, GROUPS))
    if labelled:
        print(f"  带标签的撤回 {_describe(tally.retreats, ('right', 'wrong'))}")
        print(f"    改对（标签不是合并也不是取代）{_describe(tally.retreats, ('right',))}")
        print(f"    改错（标签是合并或取代）{_describe(tally.retreats, ('wrong',))}")
        print(f"  没有标签的撤回 {_describe(tally.retreats, ('unlabeled',))}")
    print(f"  结果是合并或取代、之后被“每个新章节只留一个”降成互链的：{tally.downgraded} 次（不算撤回）")
    print(f"  撤回里解析不了的修改历史结果：{tally.unparsed} 个（当作没有凭据）")


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="verify_guard_replay.py",
        description="Replay the 'a retreat needs real grounds' check on system C runs (counts only).",
    )
    parser.add_argument("--run", type=Path, nargs="+", action="extend", required=True,
                        help="A system C run directory (with trajectories.jsonl); several may be given.")
    parser.add_argument("--labels", type=Path, nargs="+", action="extend", default=None,
                        help="Gold labels, one file per --run in the same order (optional).")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    labels: list[Path] | None = args.labels
    if labels is not None and len(labels) != len(args.run):
        print(f"ERROR: --labels 要和 --run 一一对应（{len(args.run)} 个运行，{len(labels)} 份标签）", file=sys.stderr)
        return 1
    runs: list[tuple[str, Tally]] = []
    try:
        for index, run_dir in enumerate(args.run, start=1):
            trajectories = _load_trajectories(run_dir, index)
            gold = _load_gold(labels[index - 1], run_dir, index) if labels is not None else None
            run_id = next((str(t["run_id"]) for t in trajectories if t.get("run_id")), "?")
            runs.append((run_id, replay(trajectories, gold)))
    except (ValueError, OSError) as exc:  # json and pydantic errors are ValueErrors
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    total = Tally()
    for index, (run_id, tally) in enumerate(runs, start=1):
        _print(f"运行 {index}（{run_id}）", tally, labels is not None)
        total.add(tally)
    if len(runs) > 1:
        _print(f"合计（{len(runs)} 个运行）", total, labels is not None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
