"""Tests for T23's four read-only verification actions (backend/app/relations/verify_tools.py).

Every test runs on a throwaway git repository built here; all note text is
invented. The repository's history (dates fixed):

    c1 2026-01-01  notes/指标.md (学习率 0.1), notes/记录.md links [[指标]],
                   notes/长.md (one very long section), notes/重复.md (10 lines with 重复词),
                   模板/模板.md and .obsidian/隐藏.md (both mention 学习率 and link [[指标]])
    c2 2026-01-02  指标.md: 学习率 0.05
    c3 2026-01-03  指标.md: 学习率 0.01, 批大小 64      <- the snapshot
    c4 2026-01-04  指标.md: 学习率 0.001 and a new section; notes/未来.md links [[指标]]
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from app.relations.verify_tools import (
    HISTORY_VERSIONS,
    SEARCH_LIMIT,
    SECTION_CHARS,
    LiveVault,
    SnapshotMissing,
    VaultSnapshot,
    build_tools,
    heading_path_at_line,
    overlap,
    parse_note,
)
from app.relations.guide.scan import split_sentences

V1 = "# 指标\n\n## 学习率\n学习率设为 0.1。批大小是 32。训练跑了十轮。\n\n## 其它\n这一节和学习率无关，只是一段别的话。\n"
V2 = V1.replace("学习率设为 0.1。", "学习率设为 0.05。")
V3 = "# 指标\n\n## 学习率\n学习率设为 0.01。批大小是 64。训练跑了二十轮。\n\n## 其它\n这一节和学习率无关，只是一段别的话。\n"
V4 = (
    "# 指标\n\n## 学习率\n学习率设为 0.001。这是快照之后才写的。\n\n## 其它\n这一节和学习率无关，只是一段别的话。\n"
    "\n## 新节\n快照之后才加的一节。\n"
)
NEW_SECTION = "## 学习率\n学习率设为 0.1。批大小是 32。训练跑了十轮。"  # = the old section's first version


def git(repo: Path, *args: str, date: str | None = None) -> str:
    env = dict(os.environ)
    env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@example.com")
    if date is not None:
        env.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


def write(repo: Path, path: str, text: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def commit(repo: Path, message: str, date: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message, date=date)
    return git(repo, "rev-parse", "HEAD")


def build_repo(root: Path) -> dict[str, str]:
    repo = root / "vault"
    repo.mkdir()
    git(repo, "init", "-q")
    write(repo, "notes/指标.md", V1)
    write(repo, "notes/记录.md", "# 记录\n\n## 说明\n见 [[指标]] 里的学习率。\n另一处提到指标这个词但没有链接。\n")
    write(repo, "notes/引用.md", "---\ntags: [x]\n---\n# 引用\n\n## 出处\n参考 [[notes/指标#学习率|那篇指标]]。\n")
    write(repo, "notes/长.md", "# 长\n\n## 很长的一节\n" + "很长的句子写在这里。" * 400 + "\n")
    write(repo, "notes/大节.md", "# 大节\n\n## 第一节\n" + "第一节的内容。" * 60 + "\n\n## 第二节\n" + "第二节的内容。" * 60 + "\n")
    write(repo, "notes/重复.md", "# 重复\n\n## 列表\n" + "".join(f"第 {i} 行有重复词。\n" for i in range(10)))
    write(repo, "模板/模板.md", "学习率模板 [[指标]]\n")
    write(repo, ".obsidian/隐藏.md", "学习率隐藏 [[指标]]\n")
    c1 = commit(repo, "c1", "2026-01-01T10:00:00+08:00")
    write(repo, "notes/指标.md", V2)
    c2 = commit(repo, "c2", "2026-01-02T10:00:00+08:00")
    write(repo, "notes/指标.md", V3)
    c3 = commit(repo, "c3", "2026-01-03T10:00:00+08:00")
    write(repo, "notes/指标.md", V4)
    write(repo, "notes/未来.md", "# 未来\n\n## 交代\n[[指标]] 未来才有的说明：学习率换成了 0.001。\n")
    c4 = commit(repo, "c4", "2026-01-04T10:00:00+08:00")
    return {"repo": str(repo), "c1": c1, "c2": c2, "c3": c3, "c4": c4}


class _RepoCase(unittest.TestCase):
    tmp: tempfile.TemporaryDirectory
    info: dict[str, str]

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.info = build_repo(Path(cls.tmp.name))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def tools(self, commit: str | None = None, new_section: str = NEW_SECTION) -> dict:
        snapshot = VaultSnapshot(self.info["repo"], commit or self.info["c3"], ["模板"])
        return build_tools(snapshot, new_section)


class ReadSectionTests(_RepoCase):
    def test_reads_a_section_by_heading_path_or_by_its_last_heading(self) -> None:
        tools = self.tools()
        full = tools["read_section"](path="notes/指标.md", heading_path="指标 > 学习率")
        self.assertEqual(full["path"], "notes/指标.md")
        self.assertEqual(full["heading_path"], "指标 > 学习率")
        self.assertIn("学习率设为 0.01。批大小是 64。", full["text"])
        by_leaf = tools["read_section"](path="notes/指标.md", heading_path="学习率")
        self.assertEqual(by_leaf, full)

    def test_a_section_is_what_the_section_parser_calls_one(self) -> None:
        tools = self.tools()
        # Two short sibling sections are one section to the parser (and in the pair data) ...
        merged = tools["read_section"](path="notes/指标.md", heading_path="其它")["text"]
        self.assertIn("学习率设为 0.01", merged)
        self.assertIn("只是一段别的话", merged)
        # ... long ones are separate, and an H1 reads to the next heading of its level.
        first = tools["read_section"](path="notes/大节.md", heading_path="大节 > 第一节")["text"]
        self.assertTrue(first.endswith("第一节的内容。"))
        self.assertNotIn("第二节", first)
        whole = tools["read_section"](path="notes/大节.md", heading_path="大节")["text"]
        self.assertIn("第一节的内容。", whole)
        self.assertIn("第二节的内容。", whole)

    def test_a_heading_containing_the_separator_is_still_found(self) -> None:
        note = parse_note("# 甲\n\n## 输入->输出\n这一节讲输入到输出的映射关系。\n", "甲.md")
        self.assertEqual(note.find_section("甲 > 输入->输出")[0], "甲 > 输入->输出")
        self.assertEqual(note.find_section("## 输入->输出 ")[0], "甲 > 输入->输出")  # by its last heading

    def test_without_a_heading_gives_the_outline_and_the_opening(self) -> None:
        result = self.tools()["read_section"](path="notes/指标.md")
        self.assertEqual(result["title"], "指标")
        self.assertEqual(result["outline"], ["指标", "指标 > 学习率", "指标 > 其它"])
        self.assertEqual(result["opening"], "学习率设为 0.01。批大小是 64。训练跑了二十轮。")

    def test_path_may_omit_md_or_the_folder(self) -> None:
        tools = self.tools()
        for path in ("notes/指标", "指标", "指标.md", "/notes/指标.md"):
            self.assertEqual(tools["read_section"](path=path)["path"], "notes/指标.md", path)

    def test_errors_come_back_as_one_sentence_not_an_exception(self) -> None:
        tools = self.tools()
        missing = tools["read_section"](path="notes/没有.md")
        self.assertIn("没有这篇笔记", missing["error"])
        heading = tools["read_section"](path="notes/指标.md", heading_path="不存在的标题")
        self.assertIn("找不到标题", heading["error"])
        self.assertIn("指标 > 学习率", heading["error"])  # lists the headings there are
        self.assertIn("error", tools["read_section"](path=123))
        self.assertIn("error", tools["read_section"](path="notes/指标.md", heading_path=["x"]))

    def test_long_section_is_cut_and_says_so(self) -> None:
        text = self.tools()["read_section"](path="notes/长.md", heading_path="很长的一节")["text"]
        self.assertIn("已截断", text)
        self.assertLess(len(text), SECTION_CHARS + 100)

    def test_excluded_and_dot_folders_are_invisible(self) -> None:
        tools = self.tools()
        self.assertIn("error", tools["read_section"](path="模板/模板.md"))
        self.assertIn("error", tools["read_section"](path=".obsidian/隐藏.md"))


class SearchTests(_RepoCase):
    def test_literal_search_gives_path_heading_path_and_line(self) -> None:
        result = self.tools()["search"](text="批大小")
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["hits"], [
            {"path": "notes/指标.md", "heading_path": "指标 > 学习率", "line": "学习率设为 0.01。批大小是 64。训练跑了二十轮。"}
        ])

    def test_heading_path_skips_frontmatter_and_excluded_notes_never_match(self) -> None:
        result = self.tools()["search"](text="那篇指标")
        self.assertEqual([(h["path"], h["heading_path"]) for h in result["hits"]], [("notes/引用.md", "引用 > 出处")])
        paths = {hit["path"] for hit in self.tools()["search"](text="学习率")["hits"]}
        self.assertFalse({"模板/模板.md", ".obsidian/隐藏.md"} & paths)

    def test_at_most_eight_places_with_the_total(self) -> None:
        result = self.tools()["search"](text="重复词")
        self.assertEqual((result["total"], result["shown"], len(result["hits"])), (10, SEARCH_LIMIT, SEARCH_LIMIT))

    def test_no_match_and_bad_queries(self) -> None:
        tools = self.tools()
        self.assertEqual(tools["search"](text="库里没有这几个字")["total"], 0)
        self.assertIn("error", tools["search"](text="两行\n文字"))
        self.assertIn("error", tools["search"](text="  "))


class BacklinksTests(_RepoCase):
    def test_finds_wikilinks_by_file_name_in_any_form_but_not_plain_mentions(self) -> None:
        result = self.tools()["backlinks"](path="notes/指标.md")
        self.assertEqual(result["path"], "notes/指标.md")
        self.assertEqual(
            [(link["path"], link["heading_path"]) for link in result["links"]],
            [("notes/引用.md", "引用 > 出处"), ("notes/记录.md", "记录 > 说明")],
        )
        self.assertEqual(result["total"], 2)  # not 模板/ (excluded), .obsidian/ (hidden) or the plain mention

    def test_unknown_note(self) -> None:
        self.assertIn("error", self.tools()["backlinks"](path="没有这篇"))


class SectionHistoryTests(_RepoCase):
    def test_versions_newest_first_with_how_much_of_the_new_section_each_holds(self) -> None:
        result = self.tools()["section_history"](path="notes/指标.md", heading_path="指标 > 学习率")
        self.assertEqual(result["edits_before_snapshot"], 2)
        self.assertEqual(result["first_seen"], "2026-01-01 10:00")
        self.assertEqual(result["current"]["since"], "2026-01-03 10:00")
        self.assertEqual(result["current"]["new_section_overlap"], 0.0)
        self.assertEqual(
            [(v["date"], v["new_section_overlap"]) for v in result["earlier_versions"]],
            [("2026-01-02 10:00", 0.67), ("2026-01-01 10:00", 1.0)],
        )
        self.assertEqual(result["earlier_versions_total"], 2)

    def test_at_most_five_earlier_versions_and_renames_are_followed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            git(repo, "init", "-q")
            for day in range(1, 8):
                write(repo, "a/旧名.md", f"# 笔记\n\n## 数值\n第 {day} 版的数值写在这里。另一句固定不变的话。\n")
                commit(repo, f"v{day}", f"2026-02-0{day}T09:00:00+00:00")
            (repo / "b").mkdir()
            git(repo, "mv", "a/旧名.md", "b/新名.md")
            head = commit(repo, "rename", "2026-02-08T09:00:00+00:00")
            tools = build_tools(VaultSnapshot(repo, head), "## 数值\n第 1 版的数值写在这里。另一句固定不变的话。")
            result = tools["section_history"](path="b/新名.md", heading_path="数值")
        self.assertEqual(result["edits_before_snapshot"], 6)
        self.assertEqual(result["earlier_versions_total"], 6)
        self.assertEqual(len(result["earlier_versions"]), HISTORY_VERSIONS)
        self.assertEqual(result["earlier_versions"][0]["date"], "2026-02-06 09:00")
        self.assertEqual(result["current"]["new_section_overlap"], 0.5)
        self.assertEqual(result["first_seen"], "2026-02-01 09:00")  # from before the rename

    def test_a_section_without_a_heading_is_given_by_an_empty_heading_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            git(repo, "init", "-q")
            for day, value in ((1, "0.3"), (2, "0.4")):
                write(repo, "随手记.md", f"阈值定为 {value}。这条笔记没有标题。\n")
                head = commit(repo, f"v{day}", f"2026-04-0{day}T09:00:00+00:00")
            tools = build_tools(VaultSnapshot(repo, head), "阈值定为 0.3。这条笔记没有标题。")
            history = tools["section_history"](path="随手记.md", heading_path="")
            read = tools["read_section"](path="随手记.md")
        self.assertEqual(history["heading_path"], "")
        self.assertEqual(history["edits_before_snapshot"], 1)
        self.assertEqual(history["current"]["new_section_overlap"], 0.5)
        self.assertEqual(history["earlier_versions"][0]["new_section_overlap"], 1.0)
        self.assertEqual((read["outline"], read["text"]), ([], "阈值定为 0.4。这条笔记没有标题。"))

    def test_errors(self) -> None:
        tools = self.tools()
        self.assertIn("error", tools["section_history"](path="notes/指标.md", heading_path="没有这节"))
        self.assertIn("error", tools["section_history"](path="notes/没有.md", heading_path="学习率"))
        self.assertIn("error", tools["section_history"](path="notes/指标.md", heading_path=""))


class SnapshotBoundaryTests(_RepoCase):
    """【测】what commits after the snapshot added or changed is invisible to all four actions."""

    def test_nothing_after_the_snapshot_is_visible(self) -> None:
        tools = self.tools(self.info["c3"])
        section = tools["read_section"](path="notes/指标.md", heading_path="学习率")
        self.assertIn("0.01", section["text"])
        self.assertNotIn("0.001", section["text"])
        self.assertNotIn("指标 > 新节", tools["read_section"](path="notes/指标.md")["outline"])
        self.assertIn("error", tools["read_section"](path="notes/指标.md", heading_path="新节"))
        self.assertIn("error", tools["read_section"](path="notes/未来.md"))
        for text in ("未来才有", "0.001", "快照之后"):
            self.assertEqual(tools["search"](text=text)["total"], 0, text)
        self.assertNotIn("notes/未来.md", {link["path"] for link in tools["backlinks"](path="指标")["links"]})
        history = tools["section_history"](path="notes/指标.md", heading_path="学习率")
        self.assertEqual(history["edits_before_snapshot"], 2)
        self.assertNotIn("2026-01-04", str(history))
        self.assertIn("error", tools["section_history"](path="notes/未来.md", heading_path="交代"))

    def test_the_same_actions_at_the_later_commit_do_see_it(self) -> None:
        tools = self.tools(self.info["c4"])
        self.assertIn("0.001", tools["read_section"](path="notes/指标.md", heading_path="学习率")["text"])
        self.assertEqual(tools["search"](text="未来才有")["total"], 1)
        self.assertIn("notes/未来.md", {link["path"] for link in tools["backlinks"](path="指标")["links"]})
        self.assertEqual(tools["section_history"](path="notes/指标.md", heading_path="学习率")["edits_before_snapshot"], 3)

    def test_an_earlier_snapshot_sees_only_its_own_past(self) -> None:
        history = self.tools(self.info["c1"])["section_history"](path="notes/指标.md", heading_path="学习率")
        self.assertEqual((history["edits_before_snapshot"], history["current"]["new_section_overlap"]), (0, 1.0))

    def test_actions_never_touch_the_working_tree_or_head(self) -> None:
        repo = Path(self.info["repo"])
        before = (git(repo, "rev-parse", "HEAD"), git(repo, "status", "--porcelain"))
        tools = self.tools(self.info["c1"])
        tools["read_section"](path="指标", heading_path="学习率")
        tools["search"](text="学习率")
        tools["backlinks"](path="指标")
        tools["section_history"](path="指标", heading_path="学习率")
        self.assertEqual((git(repo, "rev-parse", "HEAD"), git(repo, "status", "--porcelain")), before)
        self.assertEqual(before[0], self.info["c4"])

    def test_missing_snapshot_commit_raises_snapshot_missing(self) -> None:
        with self.assertRaises(SnapshotMissing):
            VaultSnapshot(self.info["repo"], "f" * 40)
        with self.assertRaises(SnapshotMissing):
            VaultSnapshot(self.info["repo"], "")
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SnapshotMissing):
            VaultSnapshot(tmp, self.info["c3"])  # not a git repository at all


# ---------------------------------------------------------------------------
# E3b1: the vault as it is on disk now (LiveVault)
#
#   l1 2026-03-01  notes/指标.md (学习率 0.1), notes/记录.md links [[指标]],
#                  模板/模板.md, 深/模板/更深.md (excluded at any depth), .obsidian/隐藏.md
#   l2 2026-03-02  notes/指标.md: 学习率 0.01; inbox/新笔记.md (the note being analysed,
#                  already committed by an automatic backup; links [[指标]])
#   on disk only   notes/指标.md: 学习率 0.001 and a line only there; notes/草稿.md (never added)
# ---------------------------------------------------------------------------

L1 = "# 指标\n\n## 学习率\n学习率设为 0.1。批大小是 32。训练跑了十轮。\n"
L2 = "# 指标\n\n## 学习率\n学习率设为 0.01。批大小是 64。训练跑了二十轮。\n"
L_DISK = "# 指标\n\n## 学习率\n学习率设为 0.001。只在磁盘上的一行。\n"
RECORD = "# 记录\n\n## 说明\n见 [[指标]] 里的学习率。\n"
NEW_NOTE = "# 新笔记\n\n## 学习率\n新笔记独有的一句话。见 [[指标]]。\n"
LIVE_NEW_SECTION = "## 学习率\n学习率设为 0.1。批大小是 32。训练跑了十轮。"  # = the first committed version


def write_live_notes(vault: Path) -> None:
    write(vault, "notes/指标.md", L1)
    write(vault, "notes/记录.md", RECORD)
    write(vault, "模板/模板.md", "学习率模板独有 [[指标]]\n")
    write(vault, "深/模板/更深.md", "学习率更深独有 [[指标]]\n")
    write(vault, ".obsidian/隐藏.md", "学习率隐藏独有 [[指标]]\n")


def build_live_vault(root: Path) -> Path:
    vault = root / "vault"
    vault.mkdir()
    git(vault, "init", "-q")
    write_live_notes(vault)
    commit(vault, "l1", "2026-03-01T10:00:00+08:00")
    write(vault, "notes/指标.md", L2)
    write(vault, "inbox/新笔记.md", NEW_NOTE)
    commit(vault, "l2", "2026-03-02T10:00:00+08:00")
    write(vault, "notes/指标.md", L_DISK)
    write(vault, "notes/草稿.md", "# 草稿\n\n未提交的草稿，提到学习率。\n")
    return vault


def live_tools(vault: Path, new_section: str = LIVE_NEW_SECTION) -> tuple[LiveVault, dict]:
    view = LiveVault(vault, ["模板"], hidden_paths=["inbox/新笔记.md"])
    return view, build_tools(view, new_section)


class LiveVaultTests(unittest.TestCase):
    """【测】the actions read the files on disk now; the analysed note is invisible."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.vault = build_live_vault(Path(cls.tmp.name))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_read_section_and_search_read_the_disk_not_git(self) -> None:
        view, tools = live_tools(self.vault)
        self.assertTrue(view.history_available)
        section = tools["read_section"](path="notes/指标.md", heading_path="学习率")
        self.assertIn("学习率设为 0.001。只在磁盘上的一行。", section["text"])
        self.assertNotIn("0.01。", section["text"])
        found = tools["search"](text="只在磁盘上")
        self.assertEqual(found["hits"], [{"path": "notes/指标.md", "heading_path": "指标 > 学习率",
                                          "line": "学习率设为 0.001。只在磁盘上的一行。"}])
        self.assertEqual(tools["search"](text="批大小是 64")["total"], 0)  # only in the last commit, not on disk
        draft = tools["search"](text="未提交的草稿")  # a file git has never seen
        self.assertEqual([hit["path"] for hit in draft["hits"]], ["notes/草稿.md"])
        self.assertEqual(tools["read_section"](path="草稿")["path"], "notes/草稿.md")

    def test_search_is_literal_any_case_one_line_sorted_by_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            write(vault, "b.md", "# B\n\n这里有 Learning Rate。\n")
            write(vault, "a/z.md", "# Z\n\n第一行 learning rate\n第二行 LEARNING RATE\n")
            write(vault, "a.md", "# A\n\nlearning\nrate 分在两行\n")
            write(vault, "c.md", "learning rate 在一个 [不是正则的] 括号里\n")
            tools = build_tools(LiveVault(vault), "无关")
            hits = tools["search"](text="Learning RATE")["hits"]
            self.assertEqual([(hit["path"], hit["line"]) for hit in hits], [
                ("a/z.md", "第一行 learning rate"), ("a/z.md", "第二行 LEARNING RATE"),
                ("b.md", "这里有 Learning Rate。"), ("c.md", "learning rate 在一个 [不是正则的] 括号里"),
            ])
            self.assertEqual(tools["search"](text="[不是正则的]")["total"], 1)

    def test_the_hidden_note_is_invisible_to_every_action(self) -> None:
        view, tools = live_tools(self.vault)
        self.assertNotIn("inbox/新笔记.md", view.blobs())
        for path in ("inbox/新笔记.md", "inbox/新笔记", "新笔记"):
            self.assertIn("没有这篇笔记", tools["read_section"](path=path)["error"], path)
            self.assertIn("没有这篇笔记", tools["section_history"](path=path, heading_path="学习率")["error"], path)
            self.assertIn("没有这篇笔记", tools["backlinks"](path=path)["error"], path)
        self.assertEqual(tools["search"](text="新笔记独有")["total"], 0)
        links = tools["backlinks"](path="指标")["links"]
        self.assertEqual([link["path"] for link in links], ["notes/记录.md"])
        # Without hidden_paths the same note is there (it is committed and on disk).
        self.assertEqual(build_tools(LiveVault(self.vault, ["模板"]), "x")["search"](text="新笔记独有")["total"], 1)

    def test_section_history_current_is_the_disk_and_earlier_versions_come_from_commits(self) -> None:
        _, tools = live_tools(self.vault)
        history = tools["section_history"](path="notes/指标.md", heading_path="学习率")
        self.assertEqual(history["current"]["since"], None)  # not committed yet
        self.assertEqual(history["current"]["new_section_overlap"], 0.0)
        self.assertEqual(
            [(v["date"], v["new_section_overlap"]) for v in history["earlier_versions"]],
            [("2026-03-02 10:00", 0.0), ("2026-03-01 10:00", 1.0)],
        )
        self.assertEqual((history["edits_before_snapshot"], history["first_seen"]), (2, "2026-03-01 10:00"))
        # A note whose disk text is its last commit: no extra version.
        unchanged = tools["section_history"](path="notes/记录.md", heading_path="说明")
        self.assertEqual((unchanged["current"]["since"], unchanged["earlier_versions_total"]), ("2026-03-01 10:00", 0))
        # A note git has never seen: only the current version.
        draft = tools["section_history"](path="notes/草稿.md", heading_path="草稿")
        self.assertEqual((draft["earlier_versions_total"], draft["current"]["since"]), (0, None))

    def test_excluded_and_dot_folders_are_invisible(self) -> None:
        view, tools = live_tools(self.vault)
        self.assertEqual(sorted(view.blobs()), ["notes/指标.md", "notes/草稿.md", "notes/记录.md"])
        for path in ("模板/模板.md", "深/模板/更深.md", ".obsidian/隐藏.md"):
            self.assertIn("error", tools["read_section"](path=path), path)
        for text in ("模板独有", "更深独有", "隐藏独有"):
            self.assertEqual(tools["search"](text=text)["total"], 0, text)

    def test_reading_never_touches_the_repository(self) -> None:
        before = (git(self.vault, "rev-parse", "HEAD"), git(self.vault, "status", "--porcelain"))
        _, tools = live_tools(self.vault)
        tools["read_section"](path="指标", heading_path="学习率")
        tools["search"](text="学习率")
        tools["backlinks"](path="指标")
        tools["section_history"](path="指标", heading_path="学习率")
        self.assertEqual((git(self.vault, "rev-parse", "HEAD"), git(self.vault, "status", "--porcelain")), before)

    def test_one_view_shared_by_threads_gives_the_same_answers(self) -> None:
        def ask(tools: dict) -> list:
            return [
                tools["search"](text="学习率"),
                tools["backlinks"](path="指标"),
                tools["read_section"](path="notes/指标.md", heading_path="学习率"),
                tools["section_history"](path="notes/指标.md", heading_path="学习率"),
            ]

        expected = ask(live_tools(self.vault)[1])
        _, shared = live_tools(self.vault)  # fresh caches, filled concurrently
        with ThreadPoolExecutor(max_workers=4) as pool:
            answers = list(pool.map(lambda _: ask(shared), range(8)))
        self.assertTrue(all(answer == expected for answer in answers))

    def test_a_missing_vault_directory_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            LiveVault(Path(self.tmp.name) / "没有这个目录")


class LiveVaultWithoutHistoryTests(unittest.TestCase):
    """【测】not a git repository, or the vault is a subdirectory of one: no history, the rest as usual."""

    def check_no_history(self, vault: Path) -> None:
        view, tools = live_tools(vault)
        self.assertFalse(view.history_available)
        history = tools["section_history"](path="notes/指标.md", heading_path="学习率")
        self.assertEqual((history["earlier_versions_total"], history["earlier_versions"]), (0, []))
        self.assertEqual((history["edits_before_snapshot"], history["first_seen"]), (0, None))
        self.assertEqual(history["current"]["new_section_overlap"], 1.0)  # the disk holds L1 here
        self.assertIn("学习率设为 0.1", tools["read_section"](path="指标", heading_path="学习率")["text"])
        self.assertEqual(tools["search"](text="批大小是 32")["total"], 1)
        self.assertEqual([link["path"] for link in tools["backlinks"](path="指标")["links"]], ["notes/记录.md"])
        self.assertEqual(tools["search"](text="模板独有")["total"], 0)

    def test_a_plain_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            write_live_notes(vault)
            self.check_no_history(vault)

    def test_a_vault_inside_a_larger_repository(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            git(repo, "init", "-q")
            write_live_notes(repo / "vault")
            commit(repo, "c1", "2026-03-01T10:00:00+08:00")
            write(repo / "vault", "notes/指标.md", L2)
            commit(repo, "c2", "2026-03-02T10:00:00+08:00")
            write(repo / "vault", "notes/指标.md", L1)
            self.check_no_history(repo / "vault")

    def test_a_repository_without_commits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            write_live_notes(vault)
            git(vault, "init", "-q")
            self.check_no_history(vault)


class HelperTests(unittest.TestCase):
    def test_overlap_counts_distinct_sentences_of_the_new_section(self) -> None:
        new = split_sentences("学习率设为 0.1。批大小是 32。批大小是 32。")
        self.assertEqual(overlap(new, "## 节\n批大小是 32。别的一句话在这里。"), 0.5)
        self.assertIsNone(overlap(frozenset(), "任何内容都可以"))

    def test_heading_path_at_line(self) -> None:
        raw = "---\ntitle: x\n---\n# 甲\n正文\n## 乙\n第一行\n### 丙\n第二行\n## 丁\n第三行\n"
        self.assertEqual(heading_path_at_line(raw, 5), "甲")
        self.assertEqual(heading_path_at_line(raw, 7), "甲 > 乙")
        self.assertEqual(heading_path_at_line(raw, 9), "甲 > 乙 > 丙")
        self.assertEqual(heading_path_at_line(raw, 11), "甲 > 丁")


if __name__ == "__main__":
    unittest.main()
