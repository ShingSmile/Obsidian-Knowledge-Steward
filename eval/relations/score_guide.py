"""T21b: score a vault guide against a planted vault's answer key.

    backend/.venv/bin/python eval/relations/score_guide.py --guide <guide.json> --planted <planted.json>

``planted.json`` (T20a card section 3) holds one entry per planted habit:
``{"about", "new_scope", "old_scope", "habit"}`` (other keys are ignored),
either as a bare list or under ``"rules"`` of an object (what
``app.relations.planted`` writes). A guide rule *recovers* a planted habit when ``about`` and
``habit`` are equal and both scopes are equal once leading / trailing
slashes are stripped. A rule is *reversed* when ``about`` and both scopes
match a planted habit but ``habit`` differs, and *extra* when no planted
habit has its ``about`` and scopes.

Prints: recovered k/n, reversed and extra rule counts, then one line per
planted habit and per rule that matched nothing (the planted vault is made
up, so its folder names may be printed).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.relations.guide.schema import load_guide  # noqa: E402


def _key(entry: dict[str, Any]) -> tuple[str, str, str]:
    return (entry["about"], entry["new_scope"].strip("/"), entry["old_scope"].strip("/"))


def load_planted(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("rules")
    if not isinstance(data, list):
        raise ValueError("planted.json must be a list of planted habits, or an object with one under 'rules'")
    for entry in data:
        if not isinstance(entry, dict) or not all(
            isinstance(entry.get(key), str) for key in ("about", "new_scope", "old_scope", "habit")
        ):
            raise ValueError("each planted habit needs string about / new_scope / old_scope / habit")
    return data


def score(guide: dict[str, Any], planted: list[dict[str, Any]]) -> dict[str, Any]:
    planted_habits: dict[tuple[str, str, str], set[str]] = {}
    for entry in planted:
        planted_habits.setdefault(_key(entry), set()).add(entry["habit"])
    matched: list[str] = []
    reversed_: list[str] = []
    extra: list[str] = []
    for rule in guide["rules"]:
        habits = planted_habits.get(_key(rule))
        if habits is None:
            extra.append(rule["id"])
        elif rule["habit"] in habits:
            matched.append(rule["id"])
        else:
            reversed_.append(rule["id"])
    rules_by_key: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for rule in guide["rules"]:
        rules_by_key.setdefault(_key(rule), []).append(rule)
    per_planted = []
    for entry in planted:
        rules = rules_by_key.get(_key(entry), [])
        found = [rule["id"] for rule in rules if rule["habit"] == entry["habit"]]
        wrong = [rule["id"] for rule in rules if rule["habit"] != entry["habit"]]
        per_planted.append({**{k: entry[k] for k in ("about", "new_scope", "old_scope", "habit")},
                            "found": found, "reversed": wrong})
    return {
        "recovered": sum(1 for row in per_planted if row["found"]),
        "planted": len(planted),
        "reversed_rules": reversed_,
        "extra_rules": extra,
        "matched_rules": matched,
        "per_planted": per_planted,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="score_guide.py", description="Score a guide against planted habits (T21b).")
    parser.add_argument("--guide", type=Path, required=True)
    parser.add_argument("--planted", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        guide = load_guide(args.guide)
        planted = load_planted(args.planted)
    except (ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    result = score(guide, planted)
    print(f"找回: {result['recovered']}/{result['planted']}")
    print(f"判反: {len(result['reversed_rules'])} 条")
    print(f"多出: {len(result['extra_rules'])} 条")
    for row in result["per_planted"]:
        state = "找回 " + ",".join(row["found"]) if row["found"] else ("判反 " + ",".join(row["reversed"]) if row["reversed"] else "没找到")
        print(f"  埋的 {row['about']}（新 {row['new_scope']} / 旧 {row['old_scope']}）{row['habit']}：{state}")
    rules = {rule["id"]: rule for rule in guide["rules"]}
    for rule_id in result["extra_rules"]:
        rule = rules[rule_id]
        print(f"  多出 {rule_id}：{rule['about']}（新 {rule['new_scope']} / 旧 {rule['old_scope']}）{rule['habit']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
