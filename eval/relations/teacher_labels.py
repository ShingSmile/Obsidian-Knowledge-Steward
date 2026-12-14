"""M4a: the teacher's last conclusion per pair, out of one judging run.

    teacher_labels.py --pairs <pairs.jsonl> --run <C run dir> --first-pass-run <B+ run dir> --out <teacher_labels.jsonl>
    teacher_labels.py --pairs <pairs.jsonl> --run <B+ run dir> --out <teacher_labels.jsonl>

``--pairs`` is the file the runs judged (its sha256 must be among the final
run's manifest inputs). ``--run`` is the run whose judgments are final: a C
run (B+ then checking; ``--first-pass-run`` is the B+ run it started from,
matched by run id) or a B+ run on its own (then nothing was checked).

One JSON line per pair, in ``--pairs`` order (format fixed by the M4a / M4b
task cards)::

    {"pair_id", "relation": none|link|merge|supersede, "class3": none|link|handover,
     "first_pass_relation", "first_pass_confidence": number|null, "verified": bool, "run_id"}

``relation`` is the final run's judgment (after checking, when the pair was
checked); ``first_pass_relation`` is B+'s, as it was. ``class3`` is
``handover`` when either of the two is merge or supersede, otherwise the
final relation (``none`` / ``link``) -- 主控 2026-12-14 after review: the
small model stands in for the first pass, and a pair the first pass called
merge or supersede always goes on to checking in the real flow, so it is
never the small model's to take; this also makes the label the same whether
the checking ran with the live analysis's guard or without it (the two
differ only when checking retreats from merge / supersede). ``verified``
says whether the pair was sent to checking (the judgment's ``escalated``);
``run_id`` is the final judgment's run. A pair whose conclusion is not a
real judgment is left out and counted: no judgment, a failed one, one the
model left out or answered with an unknown relation (``UNJUDGED_FLAGS``), or
one whose checking gave no result (``verify_incomplete``: its relation is a
fallback, not the checker's conclusion).

Stdout: counts only (left out by reason, the three classes, how many pairs
are ``handover`` only because the first pass said merge / supersede, how
many new sections got every one of their candidates judged). ``--out`` must not exist;
it is written under another name and renamed when complete.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import sys
from typing import Any, Sequence

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.contracts import L3, CandidatePair, PairJudgment, Relation, RunManifest  # noqa: E402
from app.relations.jsonl import read_jsonl  # noqa: E402
from app.relations.judges.single_call import UNJUDGED_FLAGS  # noqa: E402
from app.relations.manifest import sha256_file  # noqa: E402
from app.relations.verify import INCOMPLETE_FLAG  # noqa: E402

CLASS3: dict[Relation, str] = {
    Relation.NONE: "none",
    Relation.LINK: "link",
    Relation.MERGE: "handover",
    Relation.SUPERSEDE: "handover",
}
CLASSES = ("none", "link", "handover")
L3_VALUES = frozenset(relation.value for relation in L3)
FINAL_SYSTEMS = ("C", "Bplus")
# Why a pair has no teacher label, in report order.
SKIP_REASONS = ("missing", "failed", "unjudged", "verify_incomplete")


class LabelsError(ValueError):
    """Bad input; the message carries no note text or path."""


def class3(first_pass: Relation, final: Relation) -> str:
    """``handover`` when the first pass or the final conclusion is merge / supersede, else the final one."""
    if first_pass in L3 or final in L3:
        return "handover"
    return CLASS3[final]


def _latest(judgments: Sequence[PairJudgment]) -> dict[str, PairJudgment]:
    """Last judgment per pair wins (the scoring code's rule)."""
    return {judgment.pair_id: judgment for judgment in judgments}


def load_run(run_dir: Path) -> tuple[RunManifest, dict[str, PairJudgment]]:
    """A finished run: manifest present and the judgments' sha256 as it recorded."""
    manifest_path, judgments_path = run_dir / "manifest.json", run_dir / "judgments.jsonl"
    if not manifest_path.is_file() or not judgments_path.is_file():
        raise LabelsError(f"{run_dir.name}/ 里没有 manifest.json 和 judgments.jsonl（运行没跑完？）")
    manifest = RunManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    recorded = [value for key, value in manifest.outputs.items() if Path(key).name == "judgments.jsonl"]
    if len(recorded) != 1 or recorded[0] != sha256_file(judgments_path):
        raise LabelsError(f"{run_dir.name}/ 的 judgments.jsonl 和运行清单记的哈希不一致")
    judgments = [row for row in read_jsonl(judgments_path, PairJudgment) if isinstance(row, PairJudgment)]
    return manifest, _latest(judgments)


def skip_reason(judgment: PairJudgment | None) -> str | None:
    """Why ``judgment`` is no teacher label (``None``: it is one)."""
    if judgment is None:
        return "missing"
    if judgment.status != "ok":
        return "failed"
    if UNJUDGED_FLAGS.intersection(judgment.flags):
        return "unjudged"
    if INCOMPLETE_FLAG in judgment.flags:
        return "verify_incomplete"
    return None


def teacher_labels(
    pairs: Sequence[CandidatePair],
    final: dict[str, PairJudgment],
    first_pass: dict[str, PairJudgment],
    *,
    checked: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The label rows (``pairs`` order) and the counts."""
    rows: list[dict[str, Any]] = []
    skipped: Counter[str] = Counter()
    sections: dict[tuple[str, str], list[bool]] = {}
    for pair in pairs:
        judgment = final.get(pair.pair_id)
        reason = skip_reason(judgment)
        section_key = (pair.new_note.note_key, pair.new_section.section_id if pair.new_section else "")
        sections.setdefault(section_key, []).append(reason is None)
        if reason is not None:
            skipped[reason] += 1
            continue
        assert judgment is not None
        first = first_pass.get(pair.pair_id)
        if first is None:
            raise LabelsError(f"{pair.pair_id}: 最后的运行有判断，初判的运行却没有")
        rows.append({
            "pair_id": pair.pair_id,
            "relation": judgment.relation.value,
            "class3": class3(first.relation, judgment.relation),
            "first_pass_relation": first.relation.value,
            "first_pass_confidence": first.confidence,
            "verified": bool(checked and judgment.escalated),
            "run_id": judgment.run_id,
        })
    class_counts = Counter(row["class3"] for row in rows)
    complete = [key for key, flags in sections.items() if all(flags)]
    counts = {
        "pairs": len(pairs),
        "labels": len(rows),
        "skipped": {reason: skipped.get(reason, 0) for reason in SKIP_REASONS},
        "class3": {name: class_counts.get(name, 0) for name in CLASSES},
        "relation": dict(sorted(Counter(row["relation"] for row in rows).items())),
        "verified": sum(1 for row in rows if row["verified"]),
        "changed_by_checking": sum(1 for row in rows if row["verified"] and row["relation"] != row["first_pass_relation"]),
        # handover only because the first pass said merge / supersede (the final conclusion says neither).
        "handover_from_first_pass": sum(
            1 for row in rows if row["first_pass_relation"] in L3_VALUES and row["relation"] not in L3_VALUES
        ),
        "new_sections": len(sections),
        "new_sections_all_judged": len(complete),
        "new_sections_all_judged_with_3": sum(1 for key in complete if len(sections[key]) == 3),
    }
    return rows, counts


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="teacher_labels.py", description="The teacher's last conclusion per pair (M4a).")
    parser.add_argument("--pairs", type=Path, required=True, help="the pairs file the runs judged")
    parser.add_argument("--run", type=Path, required=True, help="the final run: C, or B+ on its own")
    parser.add_argument("--first-pass-run", type=Path, default=None, help="the B+ run a C run started from")
    parser.add_argument("--out", type=Path, required=True, help="teacher_labels.jsonl to write (must not exist)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    try:
        if args.out.exists():
            raise LabelsError("--out 已存在，换一个文件名")
        if not args.pairs.is_file():
            raise LabelsError("--pairs 指定的文件不存在")
        manifest, final = load_run(args.run)
        system = manifest.config.get("system")
        if system not in FINAL_SYSTEMS:
            raise LabelsError(f"--run 要是 C 或 B+ 的运行，收到 system={system!r}")
        if sha256_file(args.pairs) not in manifest.inputs.values():
            raise LabelsError("--pairs 和 --run 判的不是同一份文件（sha256 不在它的运行清单 inputs 里）")
        if system == "C":
            if args.first_pass_run is None:
                raise LabelsError("--run 是 C 的运行，要给 --first-pass-run <它出发的 B+ 运行>")
            first_manifest, first_pass = load_run(args.first_pass_run)
            if first_manifest.config.get("system") != "Bplus":
                raise LabelsError("--first-pass-run 不是 B+ 的运行")
            if manifest.config.get("upstream_run_id") != first_manifest.run_id:
                raise LabelsError("--run 不是从 --first-pass-run 那次 B+ 出发的（运行编号对不上）")
        else:
            if args.first_pass_run is not None:
                raise LabelsError("--run 是 B+ 的运行，自己就是初判，不收 --first-pass-run")
            first_pass = final
        pairs = [pair for pair in read_jsonl(args.pairs, CandidatePair) if isinstance(pair, CandidatePair)]
        extra = set(final) - {pair.pair_id for pair in pairs}
        if extra:
            raise LabelsError(f"--run 有 {len(extra)} 个判断的 pair_id 不在 --pairs 里")
        rows, counts = teacher_labels(pairs, final, first_pass, checked=system == "C")
    except (LabelsError, OSError, ValueError) as exc:
        print(f"STOP: {exc}", file=sys.stderr)
        return 1

    args.out.parent.mkdir(parents=True, exist_ok=True)
    temp = args.out.with_name(args.out.name + ".partial")
    with temp.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(temp, args.out)

    skipped = counts["skipped"]
    print(f"运行 {manifest.run_id}（{system}）；章节对 {counts['pairs']}，写出结论 {counts['labels']}")
    print(
        f"没判成、不写的 {sum(skipped.values())}：没有判断 {skipped['missing']}、判断失败 {skipped['failed']}、"
        f"模型漏判或给了不认识的关系 {skipped['unjudged']}、查证没交结果 {skipped['verify_incomplete']}"
    )
    print("三类：" + "，".join(f"{name} {counts['class3'][name]}" for name in CLASSES)
          + f"（四类：{', '.join(f'{k} {v}' for k, v in counts['relation'].items())}）")
    print(f"进过查证的 {counts['verified']}，其中被查证改判的 {counts['changed_by_checking']}")
    print(
        f"初判提了合并或取代、最后结论不是合并或取代、仍记 handover 的 {counts['handover_from_first_pass']} 对"
    )
    print(
        f"新章节 {counts['new_sections']}，候选全部判成的 {counts['new_sections_all_judged']}"
        f"（其中正好 3 个候选的 {counts['new_sections_all_judged_with_3']}）"
    )
    print(f"{args.out.name} sha256: {sha256_file(args.out)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
