"""T23: print one pair's verification as numbered steps a person can read.

    backend/.venv/bin/python eval/relations/replay_case.py --run <C or C0 run dir> --pair <pair_id>

Reads ``trajectories.jsonl`` (and ``judgments.jsonl`` for the final record)
of a ``run_verify.py`` run. A pair that was not escalated has no trajectory;
its judgment is printed with a note saying so. Each step's result is printed
in full, as the model saw it (C keeps observations up to the observation
limit sent to the model; whitespace runs are collapsed to one space). Exit code 1 when the pair is
in neither file.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any


def _load_lines(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _confidence(value: Any) -> str:
    return "（没给）" if value is None else f"{value:g}"


def _args(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False) if value not in (None, {}) else ""


def render(trajectory: dict[str, Any], judgment: dict[str, Any] | None) -> list[str]:
    initial = trajectory["initial"]
    lines = [
        f"运行 {trajectory['run_id']}（方案 {trajectory['system']}）  对 {trajectory['pair_id']}",
        f"新章节：{trajectory.get('new_path')} › {trajectory.get('new_heading_path') or '（无标题路径）'}",
        f"候选章节：{trajectory.get('candidate_path')} › {trajectory.get('candidate_heading_path') or '（无标题路径）'}",
        f"快照提交：{(trajectory.get('snapshot_commit') or '')[:12] or '（无）'}",
        "",
        f"初判（B+）：{initial['relation']}，把握 {_confidence(initial.get('confidence'))}",
        f"  理由：{initial.get('reason') or '（没给）'}",
        f"  引用的规则：{'、'.join(initial.get('rule_refs') or []) or '（无）'}",
        "",
    ]
    steps = trajectory.get("steps")
    if steps is not None:
        lines.append("查证过程：" if steps else "查证过程：（没有走任何一步）")
        for step in steps:
            head = f"  第 {step['step']} 步  {step.get('action') or '（回复读不出来）'} {_args(step.get('args'))}".rstrip()
            lines.append(head + f"   [{step['status']}]")
            if step.get("thought"):
                lines.append(f"      想法：{step['thought']}")
            if step.get("status") != "finished" and step.get("observation"):
                more = "（结果截断后发给模型）" if step.get("truncated") else ""
                lines.append(f"      结果{more}：{step['observation']}")
            if step.get("reply"):
                lines.append(f"      原始回复：{step['reply']}")
    for number, attempt in enumerate(trajectory.get("attempts") or [], start=1):
        lines.append(f"第 {number} 次调用 [{attempt['status']}]{'：' + attempt['problem'] if attempt.get('problem') else ''}")
        lines.append(f"  回复：{attempt.get('reply')}")
    lines.append("")
    lines.append(f"结束原因：{trajectory.get('stop_reason')}；模型调用 {trajectory.get('calls', 0)} 次")
    if trajectory.get("error"):
        lines.append(f"  说明：{trajectory['error']}")
    final = trajectory.get("final") or {}
    if final:
        if "verify_incomplete" in (final.get("flags") or []):
            changed = "没交结果：合并或取代退成 link" if initial["relation"] in ("merge", "supersede") else "没交结果：沿用 B+"
        else:
            changed = "改判" if final.get("changed") else "没有改判"
        lines.append(f"最终：{final['relation']}，把握 {_confidence(final.get('confidence'))}（{changed}）")
        if final.get("reason"):
            lines.append(f"  理由：{final['reason']}")
        for item in final.get("evidence") or []:
            mark = f"已核对，见 {item['location']}" if item.get("verified") else "没核对上"
            lines.append(f"  证据 [{item['source']}]：“{item['quote']}”（{mark}）")
        if final.get("flags"):
            lines.append(f"  标记：{'、'.join(final['flags'])}")
    if judgment is not None and judgment.get("call_ids"):
        lines.append(f"判断记录的调用：{len(judgment['call_ids'])} 次（含 B+ 的）")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="replay_case.py", description="Print one pair's verification steps.")
    parser.add_argument("--run", type=Path, required=True, help="A run_verify.py run directory.")
    parser.add_argument("--pair", required=True, help="pair_id")
    args = parser.parse_args(argv)

    trajectories = [t for t in _load_lines(args.run / "trajectories.jsonl") if t.get("pair_id") == args.pair]
    judgments = [j for j in _load_lines(args.run / "judgments.jsonl") if j.get("pair_id") == args.pair]
    judgment = judgments[-1] if judgments else None
    if not trajectories:
        if judgment is None:
            print(f"ERROR: {args.run} 里没有对 {args.pair}", file=sys.stderr)
            return 1
        print(f"对 {args.pair} 没有送去查证，沿用 B+ 的判断：{judgment['relation']}，"
              f"把握 {_confidence(judgment.get('confidence'))}")
        print(f"  理由：{judgment.get('reason') or '（没给）'}")
        return 0
    print("\n".join(render(trajectories[-1], judgment)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
