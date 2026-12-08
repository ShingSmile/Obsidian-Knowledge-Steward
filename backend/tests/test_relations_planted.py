"""Tests for T20a: the planted-habit vault generator (backend/app/relations/planted.py).

Every world here is made up in code: the helpers below write Chinese text that
meets the README's rules (body 200-500 characters, ``new`` sharing at least
half its sentences with ``old``, values only on their own side, no giveaway
words), with a tag per unit so that no two units share a sentence. Every
build goes into a temp dir; the generator itself fixes git identity, dates
and branch name, so nothing depends on the machine's git configuration.
"""
from __future__ import annotations

import copy
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from app.relations.guide.scan import split_sentences
from app.relations.planted import (
    AUTHOR_EMAIL,
    AUTHOR_NAME,
    BRANCH,
    GAP_DAYS,
    MAX_COMMITS_PER_DAY,
    MERGE_GAP_DAYS,
    NoteText,
    build_planted_vault,
    check_world,
    commit_message,
    history_units,
    make_plan,
    merged_body,
    record_body,
    render_note,
    self_check,
)

_CLI = Path(__file__).resolve().parents[2] / "eval" / "relations" / "build_planted_vault.py"
_SLOT_CHARS = "甲乙丙丁戊己庚辛壬癸"
_UNIT_CHARS = "子丑寅卯辰巳午未申酉戌亥"
_ORD = "一二三四五六七八九十"


# ---------------------------------------------------------------------------
# Made-up worlds
# ---------------------------------------------------------------------------


def _s(tag: str, i: int) -> str:
    """One made-up sentence (30 characters, no digits), unique per (tag, i)."""
    return f"{tag}事项的第{_ORD[i]}段描述只是编造的测试文字，用来凑足正文的长度。"


def _extra(tag: str, i: int) -> str:
    return f"{tag}事项另外补充的第{_ORD[i]}点说明也是编造的，只在这一篇里出现。"


def _note(title: str, heading: str, sentences: list[str]) -> dict:
    return {"title": title, "heading": heading, "body": "".join(sentences)}


def dup_unit(tag: str) -> dict:
    """Old: 8 sentences; new: 6 of them plus 2 of its own (overlap 0.75); same numbers."""
    count = f"{tag}事项一共涉及 12 台机器，两边记的都是这个数。"
    old = [_s(tag, i) for i in range(7)] + [count]
    new = [_s(tag, i) for i in range(5)] + [count, _extra(tag, 0), _extra(tag, 1)]
    return {"old": _note(f"{tag}事项底稿", "经过", old), "new": _note(f"{tag}事项摘录", "摘要", new)}


def version_unit(tag: str) -> dict:
    """Old and new share 7 of 8 sentences; the eighth carries the value (5 秒 / 8 秒)."""
    shared = [_s(tag, i) for i in range(7)]
    return {
        "item": f"{tag}服务",
        "old": _note(f"{tag}服务参数甲", "参数", shared + [f"{tag}服务的等待时间设为 5 秒，照这个数执行。"]),
        "new": _note(f"{tag}服务参数乙", "参数", shared + [f"{tag}服务的等待时间设为 8 秒，照这个数执行。"]),
        "old_values": ["5 秒"],
        "new_values": ["8 秒"],
    }


def evidence_unit(tag: str) -> dict:
    unit = version_unit(tag)
    tail = (
        f"背景见 {{old_link}}。这条记录由{tag}小组整理，内容全是编造的测试文字。"
        "参加讨论的人都同意照这个结论执行，后面有变化会另外记一笔。"
        "如果有人对这条结论有疑问，可以在下次周会上再提出来讨论。"
    )
    unit["record_replace"] = {
        "title": f"{tag}服务会议纪要",
        "heading": "结论",
        "body": f"会上确认{tag}服务的等待时间从 5 秒换成 8 秒，5 秒这个值以后不再使用。" + tail,
    }
    unit["record_parallel"] = {
        "title": f"{tag}服务决定记录",
        "heading": "结论",
        "body": f"会上确认{tag}服务的 5 秒和 8 秒各管一段范围，两个值同时有效，谁也不替换谁。" + tail,
    }
    return unit


def world_data(
    *,
    vault_id: str = "testvault",
    dup_slots: int = 2,
    version_slots: int = 2,
    units_per_slot: int = 6,
    evidence_units: int = 4,
) -> dict:
    """A valid world as ``{"world": world.json content, "units": {slot id: units}}``."""
    tags = iter(_SLOT_CHARS)
    kinds = [{"id": "DO", "folder": "底稿", "about": "原始记录"}]
    dups, versions, units = [], [], {}
    for i in range(dup_slots):
        kinds.append({"id": f"DN{i + 1}", "folder": f"摘录{_ORD[i]}", "about": "摘出来的内容"})
        dups.append({"id": f"D{i + 1}", "new_kind": f"DN{i + 1}", "old_kind": "DO"})
        tag = next(tags)
        units[f"D{i + 1}"] = [dup_unit(tag + _UNIT_CHARS[j]) for j in range(units_per_slot)]
    for i in range(version_slots):
        kinds.append({"id": f"VK{i + 1}", "folder": f"参数{_ORD[i]}", "about": "各个服务的参数"})
        versions.append({"id": f"V{i + 1}", "kind": f"VK{i + 1}"})
        tag = next(tags)
        units[f"V{i + 1}"] = [version_unit(tag + _UNIT_CHARS[j]) for j in range(units_per_slot)]
    kinds += [
        {"id": "EK", "folder": "服务", "about": "服务的说明"},
        {"id": "ER", "folder": "纪要", "about": "会议纪要和决定"},
    ]
    tag = next(tags)
    units["E1"] = [evidence_unit(tag + _UNIT_CHARS[j]) for j in range(evidence_units)]
    tag = next(tags)
    background = [
        {"kind": kind["id"], **_note(f"{tag}{_UNIT_CHARS[j]}杂记", "随手记", [_s(tag + _UNIT_CHARS[j], i) for i in range(8)])}
        for j, kind in enumerate(kinds)
    ]
    world = {
        "vault_id": vault_id,
        "domain": "一个编造的测试库，记的是几个编造的服务",
        "kinds": kinds,
        "dup_slots": dups,
        "version_slots": versions,
        "evidence_slot": {"id": "E1", "kind": "EK", "record_kind": "ER"},
        "link_marker": "> 这一页不再维护，请看 {link}",
        "background": background,
    }
    return {"world": world, "units": units}


def write_world(parent: Path | str, data: dict) -> Path:
    """Write ``data`` as ``<parent>/<vault_id>/world.json`` + ``units/<slot>.json``; return the world dir."""
    root = Path(parent) / data["world"]["vault_id"]
    (root / "units").mkdir(parents=True)
    (root / "world.json").write_text(json.dumps(data["world"], ensure_ascii=False, indent=2), encoding="utf-8")
    for slot_id, units in data["units"].items():
        (root / "units" / f"{slot_id}.json").write_text(json.dumps(units, ensure_ascii=False, indent=2), encoding="utf-8")
    return root


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotepath=false", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout


def _history(vault: Path) -> list[dict]:
    """Every commit, oldest first: sha, dates, identity, message, and its set of (status, path)."""
    commits = []
    sep, start = "\x1f", "\x1e"
    log = _git(
        vault, "log", "--reverse", "--no-renames", "--name-status",
        f"--format={start}%H{sep}%aI{sep}%cI{sep}%an{sep}%ae{sep}%cn{sep}%ce{sep}%B{sep}",
    )
    for chunk in log.split(start)[1:]:
        sha, author_date, committer_date, an, ae, cn, ce, message, rest = chunk.split(sep)
        changes = {tuple(line.split("\t", 1)) for line in rest.splitlines() if line.strip()}
        commits.append(
            {
                "sha": sha,
                "author_date": datetime.fromisoformat(author_date),
                "committer_date": datetime.fromisoformat(committer_date),
                "identity": (an, ae, cn, ce),
                "message": message,
                "changes": changes,
            }
        )
    return commits


def _cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(_CLI), *args], capture_output=True, text=True, encoding="utf-8"
    )


class _TempDirCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def check(self, data: dict, *, history_per_slot: int = 4):
        return check_world(write_world(self.tmp, data), history_per_slot=history_per_slot)


# ---------------------------------------------------------------------------
# Small pieces
# ---------------------------------------------------------------------------


class NoteTextTests(unittest.TestCase):
    def test_render_layout(self) -> None:
        note = NoteText("标题", "小节", "  正文第一句写在这里。\n")
        self.assertEqual(render_note(note), "# 标题\n\n## 小节\n\n正文第一句写在这里。\n")
        self.assertEqual(
            render_note(note, marker="> 看 [[别处]]"), "# 标题\n\n> 看 [[别处]]\n\n## 小节\n\n正文第一句写在这里。\n"
        )
        record = NoteText("纪要", "结论", "依据见 {old_link}。")
        self.assertEqual(record_body(record, note), "依据见 [[标题]]。")

    def test_merged_body_appends_only_missing_sentences_in_order(self) -> None:
        old = "第一句话写在这里。第二句话写在这里。"
        new = "第三句话放在前面？第一句话写在这里。English sentence here. 第四句话放在最后！"
        merged = merged_body(old, new)
        self.assertEqual(merged, old + "\n\n第三句话放在前面？English sentence here. 第四句话放在最后！")
        self.assertEqual(split_sentences(merged), split_sentences(old) | split_sentences(new))
        self.assertEqual(merged_body(old, "第二句话写在这里。第一句话写在这里。"), old)


# ---------------------------------------------------------------------------
# Rule checks (task card section 4): at least one breaking example per rule
# ---------------------------------------------------------------------------


class CheckWorldTests(_TempDirCase):
    def assertRule(self, problems, rule: int, where: str, fragment: str = "") -> None:
        hits = [p for p in problems if p.rule == rule and where in p.where and fragment in p.message]
        self.assertTrue(hits, f"no rule-{rule} violation at {where!r} with {fragment!r}; got: {[str(p) for p in problems]}")

    def test_clean_world_has_no_violations(self) -> None:
        world, problems = self.check(world_data())
        self.assertEqual([str(p) for p in problems], [])
        self.assertIsNotNone(world)
        self.assertEqual([len(world.units[s]) for s in ("D1", "D2", "V1", "V2", "E1")], [6, 6, 6, 6, 4])

    def test_rule_1_structure(self) -> None:
        data = world_data()
        world = data["world"]
        del world["domain"]
        world["dup_slots"][1]["old_kind"] = "ZZ"
        world["dup_slots"].append({"id": "D3", "new_kind": "DN1", "old_kind": "DO"})
        world["version_slots"][1]["kind"] = "EK"
        world["kinds"][1]["folder"] = ".隐藏"
        world["link_marker"] = "> 这一页不再维护"
        data["units"]["D3"] = data["units"]["D1"]
        data["units"]["X9"] = []
        del data["units"]["V1"]
        world_obj, problems = self.check(data)
        self.assertIsNone(world_obj)
        self.assertRule(problems, 1, "world.json", "domain")
        self.assertRule(problems, 1, "dup_slots 第 2 个", "ZZ")
        self.assertRule(problems, 1, "world.json dup_slots", "重复")
        self.assertRule(problems, 1, "version_slots 第 2 个", "说明槽")
        self.assertRule(problems, 1, "kinds 第 2 个", "以点开头")
        self.assertRule(problems, 1, "world.json", "{link}")
        self.assertRule(problems, 1, "units/V1.json", "不存在")
        self.assertRule(problems, 1, "units/X9.json", "没有这个槽号")

    def test_rule_1_unit_shape(self) -> None:
        data = world_data()
        del data["units"]["V2"][2]["new_values"]
        data["units"]["E1"][0]["record_parallel"] = {"title": "只有标题"}
        _, problems = self.check(data)
        self.assertRule(problems, 1, "units/V2.json 第 3 个单元", "new_values")
        self.assertRule(problems, 1, "units/E1.json 第 1 个单元", "record_parallel")

    def test_rule_2_counts(self) -> None:
        data = world_data(units_per_slot=4, evidence_units=1)
        _, problems = self.check(data, history_per_slot=4)
        for slot in ("D1", "D2", "V1", "V2", "E1"):
            self.assertRule(problems, 2, f"units/{slot}.json")
        _, problems = self.check(world_data(vault_id="other", units_per_slot=4), history_per_slot=3)
        self.assertEqual([p for p in problems if p.rule == 2], [])

    def test_rule_3_titles(self) -> None:
        data = world_data()
        data["units"]["D2"][0]["new"]["title"] = data["units"]["D1"][0]["old"]["title"]
        data["units"]["V1"][1]["old"]["title"] = "参数:超时"
        data["world"]["background"][0]["title"] = data["units"]["E1"][0]["record_parallel"]["title"]
        _, problems = self.check(data)
        self.assertRule(problems, 3, "units/D1.json 第 1 个单元 old", "重名")
        self.assertRule(problems, 3, "units/V1.json 第 2 个单元 old", "':'")
        self.assertRule(problems, 3, "world.json background 第 1 篇", "重名")

    def test_rule_4_body_length(self) -> None:
        data = world_data()
        data["units"]["D1"][2]["old"]["body"] += "".join(_extra("超长", i % 10) + _s("超长", i % 10) for i in range(9))
        data["units"]["E1"][1]["record_replace"]["body"] = "太短了，只有一句话，{old_link}。"
        _, problems = self.check(data)
        self.assertRule(problems, 4, "units/D1.json 第 3 个单元", "old 的正文")
        self.assertRule(problems, 4, "units/E1.json 第 2 个单元", "record_replace")

    def test_rule_5_overlap_uses_the_scan_splitter(self) -> None:
        data = world_data()
        unit = data["units"]["D2"][1]
        old_sentences = split_sentences(unit["old"]["body"])
        tag = "改写"
        # one shared sentence, the number sentence kept so rule 6 still holds
        number_sentence = next(s for s in old_sentences if "12" in s)
        unit["new"]["body"] = number_sentence + "。" + "".join(_s(tag, i) for i in range(7))
        _, problems = self.check(data)
        self.assertRule(problems, 5, "units/D2.json 第 2 个单元", "共同的句子 1 句")
        self.assertEqual([p for p in problems if p.rule == 6], [])

    def test_rule_6_duplicate_numbers(self) -> None:
        data = world_data()
        unit = data["units"]["D1"][3]
        unit["new"]["body"] = unit["new"]["body"].replace("12 台", "13 台")
        _, problems = self.check(data)
        self.assertRule(problems, 6, "units/D1.json 第 4 个单元", "13")

    def test_rule_7_values(self) -> None:
        data = world_data()
        data["units"]["V1"][1]["new"]["body"] += "以前也试过 5 秒，后来没有沿用。"
        data["units"]["V2"][0]["old_values"] = ["6 秒"]
        unit = data["units"]["E1"][2]
        unit["new"]["body"] = unit["new"]["body"].replace("8 秒", "5 分")
        unit["new_values"] = ["5 分"]
        _, problems = self.check(data)
        self.assertRule(problems, 7, "units/V1.json 第 2 个单元", "也出现在 new")
        self.assertRule(problems, 7, "units/V2.json 第 1 个单元", "不在 old")
        self.assertRule(problems, 7, "units/E1.json 第 3 个单元", "数字集合相同")

    def test_rule_8_giveaway_words_and_links(self) -> None:
        data = world_data()
        data["units"]["V1"][0]["new"]["heading"] = "参数（更新）"
        data["units"]["V2"][3]["old"]["body"] += "这一套是 V2 的写法。"
        unit = data["units"]["E1"][0]
        unit["new"]["body"] += f"另见 [[{unit['old']['title']}]]。"
        _, problems = self.check(data)
        self.assertRule(problems, 8, "units/V1.json 第 1 个单元", "更新")
        self.assertRule(problems, 8, "units/V2.json 第 4 个单元", "v2")
        self.assertRule(problems, 8, "units/E1.json 第 1 个单元", "链接")

    def test_rule_9_records(self) -> None:
        data = world_data()
        unit = data["units"]["E1"][1]
        unit["record_parallel"]["body"] = unit["record_parallel"]["body"].replace("{old_link}", "原来那篇")
        unit["record_replace"]["body"] = unit["record_replace"]["body"].replace("8 秒", "八秒")
        data["units"]["E1"][3]["record_parallel"]["title"] = data["units"]["E1"][3]["record_replace"]["title"]
        _, problems = self.check(data)
        self.assertRule(problems, 9, "units/E1.json 第 2 个单元", "{old_link}")
        self.assertRule(problems, 9, "units/E1.json 第 2 个单元", "8 秒")
        self.assertRule(problems, 9, "units/E1.json 第 4 个单元", "标题相同")

    def test_rule_10_one_eligible_section(self) -> None:
        data = world_data()
        unit = data["units"]["V2"][4]
        # The parser folds this short block into its sibling (still one section), but it is a heading line.
        unit["old"]["body"] = unit["old"]["body"].replace("。", "。\n\n## 另起一节\n\n", 1)
        data["world"]["background"][2]["body"] = "第一行写在这里。\n\n### 小标题\n\n第二行写在这里。"
        unit = data["units"]["D1"][1]
        unit["new"]["body"] = "".join(_s("短短", i) for i in range(4))  # 120 characters: not an eligible section
        _, problems = self.check(data)
        self.assertRule(problems, 10, "units/V2.json 第 5 个单元", "标题行：## 另起一节")
        self.assertRule(problems, 10, "world.json background 第 3 篇", "2 个章节")
        self.assertRule(problems, 10, "units/D1.json 第 2 个单元", "不是合格的章节")

    def test_cli_check_only_lists_each_violation(self) -> None:
        data = world_data()
        data["units"]["V1"][1]["new"]["body"] += "以前也试过 5 秒，后来没有沿用。"
        data["units"]["D2"][0]["new"]["title"] = "摘录:一"
        root = write_world(self.tmp, data)
        result = _cli("--world", str(root), "--check-only")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("[规则 7·数值] units/V1.json 第 2 个单元：old_values 里的 “5 秒” 也出现在 new 的正文里", result.stdout)
        self.assertIn("[规则 3·标题] units/D2.json 第 1 个单元 new", result.stdout)
        self.assertIn("原料校验：违反 2 条", result.stdout)

        clean = write_world(self.tmp / "clean", world_data())
        result = _cli("--world", str(clean), "--check-only")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("原料校验：违反 0 条", result.stdout)


# ---------------------------------------------------------------------------
# The seeded decisions (task card section 1)
# ---------------------------------------------------------------------------


class PlanTests(_TempDirCase):
    def _world(self, data: dict, name: str = "w"):
        world, problems = check_world(write_world(self.tmp / name, data), history_per_slot=4)
        self.assertEqual([str(p) for p in problems], [])
        return world

    def test_habits_alternate_so_both_appear(self) -> None:
        world = self._world(world_data(dup_slots=4, version_slots=4))
        for seed in range(10):
            habits = make_plan(world, seed=seed, history_per_slot=4).habits
            dup = sorted(habits[f"D{i}"] for i in range(1, 5))
            version = sorted(habits[f"V{i}"] for i in range(1, 5))
            self.assertEqual(dup, ["keep_both", "keep_both", "merge", "merge"])
            self.assertEqual(version, ["keep_both", "keep_both", "replace", "replace"])

    def test_which_habit_starts_depends_on_the_seed(self) -> None:
        world = self._world(world_data(dup_slots=3, version_slots=3, units_per_slot=5))
        majorities = set()
        assignments = set()
        for seed in range(30):
            habits = make_plan(world, seed=seed, history_per_slot=4).habits
            dup = [habits[f"D{i}"] for i in range(1, 4)]
            majorities.add(max(set(dup), key=dup.count))
            assignments.add(tuple(dup))
            self.assertEqual(len(set(dup)), 2)
        self.assertEqual(majorities, {"keep_both", "merge"})
        self.assertGreater(len(assignments), 2)

    def test_habits_do_not_depend_on_names(self) -> None:
        data = world_data(dup_slots=3, version_slots=3, units_per_slot=5)
        renamed = copy.deepcopy(data)
        renamed["world"]["vault_id"] = "renamed"
        ids = {"D1": "Q7", "D2": "A0", "D3": "M2", "V1": "Z1", "V2": "B5", "V3": "K3"}
        for slot in renamed["world"]["dup_slots"] + renamed["world"]["version_slots"]:
            slot["id"] = ids[slot["id"]]
        for kind in renamed["world"]["kinds"]:
            kind["folder"] = "改名" + kind["folder"]
        renamed["units"] = {ids.get(k, k): v for k, v in renamed["units"].items()}
        a = self._world(data, "a")
        b = self._world(renamed, "b")
        for seed in (1, 2, 3, 20261207):
            plan_a = make_plan(a, seed=seed, history_per_slot=4)
            plan_b = make_plan(b, seed=seed, history_per_slot=4)
            self.assertEqual(
                [plan_a.habits[s.id] for s in a.dup_slots + a.version_slots],
                [plan_b.habits[s.id] for s in b.dup_slots + b.version_slots],
            )

    def test_history_split(self) -> None:
        world = self._world(world_data(units_per_slot=7))
        plan = make_plan(world, seed=5, history_per_slot=4)
        self.assertEqual(plan, make_plan(world, seed=5, history_per_slot=4))
        for slot in ("D1", "D2", "V1", "V2"):
            self.assertEqual(len(plan.history[slot]), 4)
            self.assertEqual(len(plan.exams[slot]), 3)
            self.assertEqual(sorted(plan.history[slot] + plan.exams[slot]), list(range(1, 8)))
        splits = {make_plan(world, seed=seed, history_per_slot=4).history["D1"] for seed in range(20)}
        self.assertGreater(len(splits), 3)
        self.assertEqual(make_plan(world, seed=5, history_per_slot=2).history["D1"].__len__(), 2)

    def test_records_alternate(self) -> None:
        world = self._world(world_data(evidence_units=5))
        seen = set()
        for seed in range(20):
            records = make_plan(world, seed=seed, history_per_slot=4).records
            self.assertEqual(sorted(records), [1, 2, 3, 4, 5])
            counts = sorted(list(records.values()).count(choice) for choice in ("replace", "parallel"))
            self.assertEqual(counts, [2, 3])
            seen.add(tuple(records.values()))
        self.assertGreater(len(seen), 3)


# ---------------------------------------------------------------------------
# Building (task card sections 2, 3, 5)
# ---------------------------------------------------------------------------


class BuildTests(unittest.TestCase):
    SEED = 11
    START = date(2025, 3, 3)

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmp.name)
        cls.world_dir = write_world(cls.tmp, world_data())
        cls.world, problems = check_world(cls.world_dir)
        assert not problems, problems
        cls.out = cls.tmp / "out"
        cls.result = build_planted_vault(cls.world, cls.out, seed=cls.SEED, start_date=cls.START)
        cls.plan = make_plan(cls.world, seed=cls.SEED, history_per_slot=4)
        cls.vault = cls.out / "vault"
        cls.commits = _history(cls.vault)
        cls.cases = json.loads((cls.out / "cases.json").read_text(encoding="utf-8"))
        cls.planted = json.loads((cls.out / "planted.json").read_text(encoding="utf-8"))
        cls.head_files = set(_git(cls.vault, "ls-tree", "-r", "--name-only", "HEAD").splitlines())

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_all_four_habits_are_exercised(self) -> None:
        self.assertEqual(sorted(self.plan.habits[s] for s in ("D1", "D2")), ["keep_both", "merge"])
        self.assertEqual(sorted(self.plan.habits[s] for s in ("V1", "V2")), ["keep_both", "replace"])
        self.assertEqual(sorted(self.plan.records.values()), ["parallel", "parallel", "replace", "replace"])

    def test_self_check_passes(self) -> None:
        self.assertEqual(self.result.violations, [])
        self.assertEqual(self.result.stats["self_check_violations"], 0)

    def _expected_steps(self) -> list[tuple[str, list[set]]]:
        """Each unit's commits as sets of (status, path), per the task card's table."""
        world, plan = self.world, self.plan
        units: list[tuple[str, list[set]]] = []
        for bg in world.background:
            units.append((bg.where, [{("A", world.path(bg.kind, bg.note))}]))
        slots = [(s.id, s.new_kind, s.old_kind) for s in world.dup_slots]
        slots += [(s.id, s.kind, s.kind) for s in world.version_slots]
        for slot_id, new_kind, old_kind in slots:
            habit = plan.habits[slot_id]
            for unit in world.units[slot_id]:
                old = world.path(old_kind, unit.old)
                new = world.path(new_kind, unit.new)
                if unit.number in plan.exams[slot_id]:
                    steps = [{("A", old)}]
                elif habit == "merge":
                    steps = [{("A", old)}, {("A", new)}, {("M", old), ("D", new)}]
                elif habit == "replace":
                    steps = [{("A", old)}, {("A", new), ("M", old)}]
                else:
                    steps = [{("A", old)}, {("A", new)}]
                units.append((unit.where, steps))
        slot = world.evidence_slot
        for unit in world.units[slot.id]:
            record = unit.record_replace if plan.records[unit.number] == "replace" else unit.record_parallel
            units.append(
                (unit.where, [{("A", world.path(slot.kind, unit.old))}, {("A", world.path(slot.record_kind, record))}])
            )
        return units

    def test_history_follows_the_table(self) -> None:
        expected = self._expected_steps()
        all_steps = sorted(sorted(step) for _, steps in expected for step in steps)
        self.assertEqual(sorted(sorted(c["changes"]) for c in self.commits), all_steps)
        position = {frozenset(c["changes"]): i for i, c in enumerate(self.commits)}
        self.assertEqual(len(position), len(self.commits))
        for where, steps in expected:
            indices = [position[frozenset(step)] for step in steps]
            self.assertEqual(indices, sorted(indices), where)
            days = [self.commits[i]["author_date"].date() for i in indices]
            gaps = [(later - earlier).days for earlier, later in zip(days, days[1:])]
            for number, gap in enumerate(gaps):
                low, high = MERGE_GAP_DAYS if number == 1 else GAP_DAYS
                self.assertTrue(low <= gap <= high, f"{where}: gap {gap} days")
        # exam cases' new notes never enter the vault
        all_paths = {path for c in self.commits for _, path in c["changes"]}
        for case in self.cases["cases"]:
            self.assertNotIn(case["new"]["path"], all_paths)
            self.assertIn(case["old"]["path"], self.head_files)

    def test_commit_messages_identity_and_dates(self) -> None:
        per_day: dict[date, int] = {}
        previous = None
        for commit in self.commits:
            moment = commit["author_date"]
            self.assertEqual(commit["message"], commit_message(moment) + "\n")
            self.assertRegex(commit["message"], r"^vault backup: \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\n$")
            self.assertEqual(commit["committer_date"], moment)
            self.assertEqual(commit["identity"], (AUTHOR_NAME, AUTHOR_EMAIL, AUTHOR_NAME, AUTHOR_EMAIL))
            self.assertGreaterEqual(moment.date(), self.START)
            if previous is not None:
                self.assertGreater(moment, previous)
            previous = moment
            per_day[moment.date()] = per_day.get(moment.date(), 0) + 1
        self.assertLessEqual(max(per_day.values()), MAX_COMMITS_PER_DAY)
        self.assertGreater(len({count for count in per_day.values()}), 1)  # not one fixed rhythm
        self.assertEqual(_git(self.vault, "rev-parse", "--abbrev-ref", "HEAD").strip(), BRANCH)
        self.assertEqual(_git(self.vault, "status", "--porcelain"), "")

    def test_merged_and_relinked_old_notes(self) -> None:
        for item in history_units(self.world, self.plan):
            text = (self.vault / item.old_path).read_text(encoding="utf-8")
            if item.habit == "merge":
                self.assertNotIn(item.new_path, self.head_files)
                self.assertEqual(text, render_note(item.unit.old, body=merged_body(item.unit.old.body, item.unit.new.body)))
                last_paragraph = text.rstrip("\n").rsplit("\n\n", 1)[1]
                self.assertEqual(
                    split_sentences(last_paragraph),
                    split_sentences(item.unit.new.body) - split_sentences(item.unit.old.body),
                )
            elif item.habit == "replace":
                self.assertIn(item.new_path, self.head_files)
                self.assertTrue(
                    text.startswith(f"# {item.unit.old.title}\n\n> 这一页不再维护，请看 [[{item.unit.new.title}]]\n\n## ")
                )
            else:
                self.assertIn(item.new_path, self.head_files)
                self.assertEqual(text, render_note(item.unit.old))

    def test_planted_json(self) -> None:
        folders = {kind.id: kind.folder for kind in self.world.kinds}
        self.assertEqual(self.planted["vault_id"], "testvault")
        self.assertEqual(
            self.planted["rules"],
            [
                {"slot": "D1", "about": "duplicate", "new_scope": folders["DN1"], "old_scope": folders["DO"], "habit": self.plan.habits["D1"]},
                {"slot": "D2", "about": "duplicate", "new_scope": folders["DN2"], "old_scope": folders["DO"], "habit": self.plan.habits["D2"]},
                {"slot": "V1", "about": "new_version", "new_scope": folders["VK1"], "old_scope": folders["VK1"], "habit": self.plan.habits["V1"]},
                {"slot": "V2", "about": "new_version", "new_scope": folders["VK2"], "old_scope": folders["VK2"], "habit": self.plan.habits["V2"]},
            ],
        )

    def test_cases_json(self) -> None:
        table = {
            ("D", "keep_both"): (["link", "none"], "planted.dup.keep_both"),
            ("D", "merge"): (["merge"], "planted.dup.merge"),
            ("V", "replace"): (["supersede"], "planted.version.replace"),
            ("V", "keep_both"): (["link", "none"], "planted.version.keep_both"),
            ("E", "replace"): (["supersede"], "planted.evidence.replace"),
            ("E", "parallel"): (["link", "none"], "planted.evidence.parallel"),
        }
        cases = self.cases["cases"]
        self.assertEqual(self.cases["head_commit"], self.result.head)
        head_time = datetime.fromisoformat(self.cases["head_time"])
        self.assertEqual(head_time, self.commits[-1]["committer_date"])
        self.assertEqual(len(cases), 4 * 2 + 4)
        self.assertEqual(len({case["case_id"] for case in cases}), len(cases))
        for position, case in enumerate(cases, start=1):
            slot = case["slot"]
            unit = self.world.units[slot][case["unit"] - 1]
            if slot == "E1":
                habit = self.plan.records[unit.number]
            else:
                habit = self.plan.habits[slot]
                self.assertIn(unit.number, self.plan.exams[slot])
            accepted, category = table[(slot[0], habit)]
            self.assertEqual(case["accepted"], accepted)
            self.assertEqual(case["category"], category)
            self.assertEqual(case["new"]["title"], unit.new.title)
            self.assertEqual(case["new"]["text"], render_note(unit.new))
            self.assertEqual(datetime.fromisoformat(case["new"]["arrived_at"]), head_time + timedelta(minutes=position))
            self.assertEqual(case["old"]["heading"], unit.old.heading)
            old_text = (self.vault / case["old"]["path"]).read_text(encoding="utf-8")
            self.assertEqual(old_text, render_note(unit.old))
        counts = self.result.stats["cases_by_category"]
        self.assertEqual(sum(counts.values()), len(cases))
        self.assertEqual(counts["planted.evidence.replace"], 2)

    def test_build_stats_has_counts_and_hashes_only(self) -> None:
        stats = json.loads((self.out / "build_stats.json").read_text(encoding="utf-8"))
        self.assertEqual(stats, self.result.stats)
        self.assertEqual(stats["commits"], len(self.commits))
        added = {path for c in self.commits for status, path in c["changes"] if status == "A"}
        self.assertEqual(sum(stats["notes_by_kind"].values()), len(added))
        # notes ever added, so the merge slot's folder does not stand out (habit-free stdout)
        self.assertEqual(stats["notes_by_kind"]["DN1"], stats["notes_by_kind"]["DN2"])
        self.assertEqual(stats["notes_by_kind"]["VK1"], stats["notes_by_kind"]["VK2"])
        self.assertEqual(stats["slots"]["D1"], {"history_units": 4, "cases": 2})
        self.assertEqual(stats["slots"]["E1"], {"history_units": 0, "cases": 4})
        text = json.dumps(stats, ensure_ascii=False)
        for leak in ("D1\": \"", "底稿", "摘录", "事项"):
            self.assertNotIn(leak, text)

    def test_self_check_catches_an_aftermath_that_does_not_match(self) -> None:
        keep = next(item for item in history_units(self.world, self.plan) if item.habit == "keep_both")
        tampered = self.tmp / "tampered"
        shutil.copytree(self.vault, tampered)
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(
            GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t.invalid", GIT_COMMITTER_NAME="t",
            GIT_COMMITTER_EMAIL="t@t.invalid", GIT_AUTHOR_DATE="2030-01-01T00:00:00+08:00",
            GIT_COMMITTER_DATE="2030-01-01T00:00:00+08:00",
        )
        subprocess.run(["git", "-C", str(tampered), "rm", "-q", keep.new_path], check=True, env=env)
        subprocess.run(["git", "-C", str(tampered), "commit", "-q", "-m", "x"], check=True, env=env)
        head = _git(tampered, "rev-parse", "HEAD").strip()
        problems = self_check(tampered, head, history_units(self.world, self.plan))
        self.assertEqual(len(problems), 1, problems)
        self.assertIn(keep.unit.where, problems[0])
        self.assertIn("new_deleted_days=", problems[0])
        for word in ("keep", "merge", "replace"):
            self.assertNotIn(word, problems[0])


class CliBuildTests(_TempDirCase):
    def test_build_twice_gives_the_same_bytes_and_a_new_seed_does_not(self) -> None:
        root = write_world(self.tmp, world_data(units_per_slot=5, evidence_units=2))
        runs = []
        for name, seed in (("one", None), ("two", None), ("seven", "7")):
            out = self.tmp / name
            args = ["--world", str(root), "--out", str(out)] + (["--seed", seed] if seed else [])
            result = _cli(*args)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            runs.append((result.stdout, out))
        (first, out_one), (second, out_two), (seventh, out_seven) = runs
        self.assertEqual(first, second)
        times = [[c["author_date"] for c in _history(out / "vault")] for out in (out_one, out_seven)]
        self.assertNotEqual(times[0], times[1])  # order and times come from the seed
        for name in ("planted.json", "cases.json", "build_stats.json"):
            self.assertEqual((out_one / name).read_bytes(), (out_two / name).read_bytes())
        head = re.search(r"^HEAD：([0-9a-f]{40})$", first, re.M).group(1)
        self.assertEqual(_git(out_one / "vault", "rev-parse", "HEAD").strip(), head)
        self.assertNotIn(head, seventh)
        self.assertIn("自检：违反 0 条", first)
        for line in ("笔记数（历史里新增过的，按类别）：DO 11，DN1 5，DN2 5，VK1 10，VK2 10，EK 3，ER 3", "提交数：", "各槽（进历史的单元/考题）：D1 4/1，D2 4/1，V1 4/1，V2 4/1，E1 0/2",
                     "习惯（槽数）：重复槽 keep_both 1，merge 1；数值槽 replace 1，keep_both 1",
                     "考题（按答案）：planted.dup.keep_both 1，planted.dup.merge 1，", "planted.json sha256：", "cases.json sha256："):
            self.assertIn(line, first)
        # the out directory must be empty
        result = _cli("--world", str(root), "--out", str(out_one))
        self.assertEqual(result.returncode, 2)

    def test_self_check_failure_exits_nonzero_and_lists_the_notes(self) -> None:
        data = world_data(units_per_slot=5, evidence_units=2)
        background = data["world"]["background"][0]
        background["title"] = "抄来的更新杂记"
        background["body"] = data["units"]["V1"][0]["old"]["body"]  # repeats a unit's old note
        root = write_world(self.tmp, data)
        self.assertEqual(_cli("--world", str(root), "--check-only").returncode, 0)
        out = self.tmp / "out"
        result = _cli("--world", str(root), "--out", str(out))
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        repeated = f"参数一/{data['units']['V1'][0]['old']['title']}.md"
        overlap_lines = [line for line in result.stdout.splitlines() if "不该有的重合" in line]
        self.assertEqual(len(overlap_lines), 1, result.stdout)
        self.assertIn("底稿/抄来的更新杂记.md", overlap_lines[0])
        self.assertIn(repeated, overlap_lines[0])
        self.assertIn("自检违反：文件路径 “底稿/抄来的更新杂记.md” 里有 “更新”", result.stdout)
        self.assertIn("自检：违反 2 条", result.stdout)
        self.assertTrue((out / "vault" / ".git").is_dir())  # left for inspection

    def test_invalid_world_is_not_built(self) -> None:
        data = world_data(units_per_slot=5, evidence_units=2)
        data["units"]["D1"][0]["new"]["body"] = "太短。"
        root = write_world(self.tmp, data)
        out = self.tmp / "out"
        result = _cli("--world", str(root), "--out", str(out))
        self.assertEqual(result.returncode, 1)
        self.assertIn("原料不合规，不建库。", result.stdout)
        self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
