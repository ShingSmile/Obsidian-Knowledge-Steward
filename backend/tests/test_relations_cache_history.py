"""E4c：判断缓存在修改历史上的命中率（eval/relations/cache_history.py）。

临时目录里建小 git 仓库（提交自带身份 `-c user.name=test -c user.email=test@example.com`，提交时间用环境变量固定），
向量用假的（照 test_relations_pairs.py：按字符分桶的 4 维向量，`mock.patch("app.relations.snapshot.embed_texts")`），
不联网、不调对话模型。

端到端用的库（UTC）：

    05-01 00:00  新增 Lib.md（库里的一篇，一节）
    06-02 00:00  新增 N.md：甲、乙、丙三节                       → 版本 0
    06-02 01:00  N.md 只改乙的正文                                → 版本 1：甲、丙命中；乙“正文变了”
    06-02 02:00  N.md 加一节丁                                    → 版本 2：甲乙丙“目录变了”；丁“新章节”
    06-02 03:00  只改 Lib.md 的正文（离它新增 32 天，Lib 自己不算“又被改过”）
    06-02 04:00  N.md 改乙                                        → 版本 3：甲丙丁候选还是 Lib 那一节、内容变了（第 6 类）；乙正文变了
    06-02 05:00  新增 Lib2.md（一节）
    06-02 06:00  N.md 改乙                                        → 版本 4：甲丙丁的候选多了 Lib2（候选不是同一批）；乙正文变了

库里能当候选的只有 Lib、Lib2 各一节（N 自己的章节不当候选），向量通路把它们都召回，所以每节的候选是确定的。
后一版的请求 3 + 4 + 4 + 4 = 15 条，稳定格式命中 2 条；没命中的：正文 3、目录 3、新章节 1、候选内容 3、候选集合 3。
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from app.relations.timeline import build_lineage
from app.retrieval.embeddings import EmbeddingBatchResult

_SCRIPT = Path(__file__).resolve().parents[2] / "eval" / "relations" / "cache_history.py"
_spec = importlib.util.spec_from_file_location("relations_cache_history_under_test", _SCRIPT)
ch = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ch
_spec.loader.exec_module(ch)

UTC = timezone.utc
FAKE_MODEL = "fake-model"
EMBED_ENV = {
    "KS_RELATION_EMBED_PROVIDER": "fake-provider",
    "KS_RELATION_EMBED_BASE_URL": "https://embed.invalid/v1",
    "KS_RELATION_EMBED_API_KEY": "k",
    "KS_RELATION_EMBED_MODEL": FAKE_MODEL,
}


# ---------------------------------------------------------------- 假向量


def _fake_embed_vector(text: str) -> list[float]:
    buckets = [1.0, 1.0, 1.0, 1.0]
    for index, char in enumerate(text):
        buckets[index % 4] += (ord(char) % 13) + 1
    return buckets


def _fake_embed_texts(texts, *, settings, provider_targets):  # noqa: ANN001 - test double
    texts = list(texts)
    return EmbeddingBatchResult(
        embeddings=[_fake_embed_vector(text) for text in texts],
        provider_key="relation_embed",
        provider_name="fake-provider",
        model_name=FAKE_MODEL,
        usage={"prompt_tokens": sum(len(text) for text in texts) or 1},
    )


# ---------------------------------------------------------------- 临时 git 仓库


def _git(repo: Path, *args: str, date: str | None = None) -> str:
    env = dict(os.environ)
    if date is not None:
        env["GIT_AUTHOR_DATE"] = date
        env["GIT_COMMITTER_DATE"] = date
    return subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.com", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    ).stdout


def _commit(repo: Path, when: str, message: str = "commit") -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message, date=f"2026-{when}:00+0000")
    return _git(repo, "rev-parse", "HEAD").strip()


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _body(tag: str, variant: str = "", sentences: int = 40) -> str:
    """一节正文，300 字以上（不和相邻的小节合并）、1500 字以内（不切开）。"""
    return "".join(f"{tag}{variant}织女星第{i}句。" for i in range(sentences))


def _new_note(*, yi: str = "", with_ding: bool = False) -> str:
    sections = [("甲", ""), ("乙", yi), ("丙", "")] + ([("丁", "")] if with_ding else [])
    return "# 星图笔记\n\n" + "".join(f"## {name}\n\n{_body(name, variant)}\n\n" for name, variant in sections)


def _library_note(title: str, variant: str = "") -> str:
    return f"# {title}\n\n" + _body("航海", variant, sentences=12) + "\n"


def build_reason_repo(repo: Path) -> None:
    _git(repo, "init", "-q", "-b", "trunk")
    _write(repo, "Lib.md", _library_note("航海日志"))
    _commit(repo, "05-01T00:00", "lib")
    _write(repo, "N.md", _new_note())
    _commit(repo, "06-02T00:00", "add N")
    _write(repo, "N.md", _new_note(yi="一"))
    _commit(repo, "06-02T01:00", "edit yi")
    _write(repo, "N.md", _new_note(yi="一", with_ding=True))
    _commit(repo, "06-02T02:00", "add ding")
    _write(repo, "Lib.md", _library_note("航海日志", "改"))
    _commit(repo, "06-02T03:00", "edit lib")
    _write(repo, "N.md", _new_note(yi="二", with_ding=True))
    _commit(repo, "06-02T04:00", "edit yi again")
    _write(repo, "Lib2.md", _library_note("航海手册", "另"))
    _commit(repo, "06-02T05:00", "add lib2")
    _write(repo, "N.md", _new_note(yi="三", with_ding=True))
    _commit(repo, "06-02T06:00", "edit yi third")


# 端到端库里不能出现在输出和明细里的字（文件名、标题、正文）。
PRIVATE_STRINGS = ("N.md", "Lib.md", "Lib2", "星图笔记", "航海日志", "航海手册", "织女星")


class _RepoCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "vault"
        self.repo.mkdir()
        env = mock.patch.dict(os.environ, {**EMBED_ENV, "KS_REPLAY_DIR": str(self.tmp / "replay")}, clear=False)
        env.start()
        self.addCleanup(env.stop)

    def run_main(self, *args: str, work: Path | None = None) -> tuple[int, str, str]:
        work = work if work is not None else self.tmp / "work"
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("app.relations.snapshot.embed_texts", side_effect=_fake_embed_texts):
            with redirect_stdout(out), redirect_stderr(err):
                code = ch.main(["--repo", str(self.repo), "--work", str(work), *args])
        return code, out.getvalue(), err.getvalue()

    def head(self) -> tuple[str, str]:
        return (
            _git(self.repo, "rev-parse", "HEAD").strip(),
            _git(self.repo, "symbolic-ref", "-q", "--short", "HEAD").strip(),
        )


def _count_lines(stdout: str) -> list[str]:
    """输出里的计数行（去掉明细位置、用时、代码版本这三行）。"""
    return [line for line in stdout.splitlines() if not line.startswith(("明细：", "用时：", "代码版本"))]


# ---------------------------------------------------------------- 选笔记和版本


class SelectNotesTests(_RepoCase):
    """【测】新增后改过两次的笔记得到三个版本、两个版本对；批量导入的和排除目录里的不算；窗口之外的修改不算。"""

    def setUp(self) -> None:
        super().setUp()
        repo = self.repo
        _git(repo, "init", "-q", "-b", "trunk")
        _write(repo, "A.md", "A0\n" + _body("甲"))
        _commit(repo, "06-01T00:00")
        _write(repo, "A.md", "A1\n" + _body("甲"))
        _commit(repo, "06-01T01:00")
        _write(repo, "A.md", "A2\n" + _body("甲"))
        _commit(repo, "06-01T02:00")
        for i in range(1, 12):
            _write(repo, f"bulk/b{i:02d}.md", f"B{i}\n" + _body("批"))
        _commit(repo, "06-01T03:00", "bulk import")
        _write(repo, "bulk/b01.md", "B1 changed\n" + _body("批"))
        _commit(repo, "06-01T04:00")
        _write(repo, "模板/T.md", "T0\n" + _body("模"))
        _commit(repo, "06-01T05:00")
        _write(repo, "模板/T.md", "T1\n" + _body("模"))
        _commit(repo, "06-01T06:00")
        _write(repo, "C.md", "C0\n" + _body("丙"))
        _commit(repo, "06-01T07:00")
        _write(repo, "D.md", "D0\n" + _body("丁"))
        _commit(repo, "06-01T08:00")
        _write(repo, ".hidden/H.md", "H0\n" + _body("隐"))
        _commit(repo, "06-01T09:00")
        _write(repo, ".hidden/H.md", "H1\n" + _body("隐"))
        _commit(repo, "06-01T10:00")
        _write(repo, "E.md", "E0\n" + _body("戊"))
        _commit(repo, "06-01T11:00")
        _git(repo, "mv", "E.md", "E2.md")
        _commit(repo, "06-01T12:00", "pure rename")
        _write(repo, "C.md", "C1\n" + _body("丙"))
        _commit(repo, "06-03T00:00")
        _write(repo, "C.md", "C2\n" + _body("丙"))
        _commit(repo, "06-12T00:00", "outside the window")
        _write(repo, "D.md", "D1\n" + _body("丁"))
        _commit(repo, "06-15T00:00", "outside the window")
        self.lineages = build_lineage(repo)
        self.key = {lineage.first_path: key for key, lineage in self.lineages.items()}

    def select(self, **overrides):  # noqa: ANN201
        kwargs = dict(
            exclude_dirs=["模板"], since=None, window=timedelta(days=7), max_versions=10, max_notes=None
        )
        kwargs.update(overrides)
        return ch.select_notes(self.lineages, **kwargs)

    def test_versions_pairs_and_exclusions(self) -> None:
        selection = self.select()
        # 窗口内又改过：A、C、.hidden/H（批量导入的 b01、排除目录里的 T、只在窗口外改的 D、纯改名的 E 都不算）
        self.assertEqual(selection.edited, 3)
        self.assertEqual(selection.dot_dir, 1)
        by_path = {note.lineage.first_path: note for note in selection.notes}
        self.assertEqual(list(by_path), ["A.md", "C.md"])  # 按新增时间
        self.assertEqual(len(by_path["A.md"].versions), 3)
        self.assertEqual(len(by_path["C.md"].versions), 2)  # 06-12 那次在 7 天之外
        self.assertEqual(sum(len(note.versions) - 1 for note in selection.notes), 3)
        self.assertEqual([version.time.hour for version in by_path["A.md"].versions], [0, 1, 2])
        self.assertTrue(all(note.cut == 0 for note in selection.notes))

    def test_same_edits_as_history_stats(self) -> None:
        window = timedelta(days=7)
        for lineage in self.lineages.values():
            in_window = [
                t for t in ch._history_stats.content_edit_times(lineage) if t - lineage.first_add_time <= window
            ]
            self.assertEqual(len(ch.window_versions(lineage, window)) - 1, len(in_window))

    def test_without_config_the_excluded_dir_counts(self) -> None:
        self.assertEqual(self.select(exclude_dirs=[]).edited, 4)

    def test_wider_window_takes_the_later_edit(self) -> None:
        selection = self.select(window=timedelta(days=11))
        by_path = {note.lineage.first_path: note for note in selection.notes}
        self.assertEqual(len(by_path["C.md"].versions), 3)

    def test_max_versions_max_notes_since(self) -> None:
        selection = self.select(max_versions=2)
        a = next(note for note in selection.notes if note.lineage.first_path == "A.md")
        self.assertEqual((len(a.versions), a.cut), (2, 1))
        self.assertEqual([n.lineage.first_path for n in self.select(max_notes=1).notes], ["A.md"])
        since = datetime(2026, 6, 2, tzinfo=UTC)
        self.assertEqual(self.select(since=since).edited, 0)


# ---------------------------------------------------------------- 造请求、命中和原因


class ReasonTests(_RepoCase):
    """【测】只改一节正文时其余章节的请求命中、这一节记“正文变了”；加一节时别的章节记“目录变了”；库里另一篇笔记的改动
    让候选变了时记到候选那几类；旧格式和稳定格式的差别只在召回原因。"""

    def setUp(self) -> None:
        super().setUp()
        build_reason_repo(self.repo)

    def test_counts_and_reasons(self) -> None:
        spy = mock.Mock(side_effect=ch.request_hash)
        before = self.head()
        with mock.patch.object(ch, "request_hash", spy):
            code, stdout, stderr = self.run_main()
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.head(), before)

        selection = ch.select_notes(
            build_lineage(self.repo), exclude_dirs=[], since=None, window=timedelta(days=7), max_versions=10,
            max_notes=None,
        )
        report = ch.summarize(selection, ch.read_records(self.tmp / "work" / ch.DETAILS_FILENAME))
        self.assertEqual((report["notes"], report["versions"], report["version_pairs"]), (1, 5, 4))
        self.assertEqual(report["requests"], 15)
        self.assertEqual(report["hits"][ch.STABLE_FORMAT], 2)
        self.assertEqual(
            report["reasons"],
            {
                ch.REASON_NEW_SECTION: 1,
                ch.REASON_BODY: 3,
                ch.REASON_OUTLINE: 3,
                ch.REASON_CANDIDATE_SET: 3,
                ch.REASON_CANDIDATE_ORDER: 0,
                ch.REASON_OTHER: 3,
            },
        )
        self.assertEqual(report["other"][ch.OTHER_CANDIDATE], 3)
        self.assertEqual(report["note_hit_rate_median"], 2 / 15)
        self.assertLessEqual(report["hits"][ch.OLD_FORMAT], report["hits"][ch.STABLE_FORMAT])
        self.assertIn("稳定格式（b_v3）命中：2 / 15 = 13.33%", stdout)
        self.assertIn("  2. 章节正文变了：3", stdout)

        # 每条请求先算稳定格式、再算旧格式；两条消息只差“召回原因”那几行。
        calls = [call.args for call in spy.call_args_list]
        self.assertEqual(len(calls), 2 * report["all_versions_requests"])
        saw_ranked = False
        for (version_a, system_a, user_a), (version_b, system_b, user_b) in zip(calls[::2], calls[1::2]):
            self.assertEqual((version_a, version_b), (ch.STABLE_FORMAT, ch.OLD_FORMAT))
            self.assertEqual(system_a, system_b)  # b_v3 和 b_v2 是同一个提示词文件

            def strip(message: str) -> list[str]:
                return [line for line in message.splitlines() if not line.startswith("- 召回原因：")]

            self.assertEqual(strip(user_a), strip(user_b))
            reasons_a = [line for line in user_a.splitlines() if line.startswith("- 召回原因：")]
            reasons_b = [line for line in user_b.splitlines() if line.startswith("- 召回原因：")]
            self.assertEqual(len(reasons_a), len(reasons_b))
            self.assertTrue(all("第" not in line and "分数" not in line for line in reasons_a))
            saw_ranked = saw_ranked or any("第1名" in line for line in reasons_b)
        self.assertTrue(saw_ranked)

    def test_output_and_details_have_no_note_text(self) -> None:
        code, stdout, stderr = self.run_main()
        self.assertEqual(code, 0, stderr)
        details = (self.tmp / "work" / ch.DETAILS_FILENAME).read_text(encoding="utf-8")
        meta = (self.tmp / "work" / ch.META_FILENAME).read_text(encoding="utf-8")
        for text in (stdout, stderr, details, meta):
            for private in PRIVATE_STRINGS:
                self.assertNotIn(private, text)
        for line in details.splitlines():
            record = json.loads(line)
            self.assertEqual(
                set(record),
                {"note", "version", "commit", "meta", "outline", "sections", "eligible", "over_limit", "dropped",
                 "requests"},
            )
            self.assertTrue(record["note"].startswith("n_"))


# ---------------------------------------------------------------- 接着跑、切回、拒绝


class ResumeAndRestoreTests(_RepoCase):
    """【测】跑到一半中断后再跑，结果和一次跑完相同；正常结束和出错时都切回。"""

    def setUp(self) -> None:
        super().setUp()
        build_reason_repo(self.repo)

    def test_interrupted_run_resumes_to_the_same_counts(self) -> None:
        before = self.head()
        code, full_stdout, stderr = self.run_main(work=self.tmp / "full")
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.head(), before)

        real = ch.build_version_record
        calls = {"n": 0}

        def flaky(**kwargs):  # noqa: ANN003, ANN202
            calls["n"] += 1
            if calls["n"] == 3:
                raise RuntimeError("simulated crash with a private path /vault/N.md")
            return real(**kwargs)

        work = self.tmp / "resumed"
        with mock.patch.object(ch, "build_version_record", side_effect=flaky):
            code, stdout, stderr = self.run_main(work=work)
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("RuntimeError", stderr)
        self.assertNotIn("N.md", stderr)
        self.assertEqual(self.head(), before)  # 出错也切回原来的分支
        details = work / ch.DETAILS_FILENAME
        self.assertEqual(len(details.read_text(encoding="utf-8").splitlines()), 2)
        with details.open("ab") as handle:  # 模拟写了一半的最后一行
            handle.write(b'{"note": "n_')

        code, stdout, stderr = self.run_main(work=work)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(self.head(), before)
        self.assertIn("这次新算 3 个版本，接着用了已算好的 2 个", stdout)
        self.assertEqual(_count_lines(stdout), _count_lines(full_stdout))
        self.assertEqual(len(details.read_text(encoding="utf-8").splitlines()), 5)

        # 全部算完后再跑：一个都不重算，数一样。
        code, again, stderr = self.run_main(work=work)
        self.assertEqual(code, 0, stderr)
        self.assertIn("这次新算 0 个版本，接着用了已算好的 5 个", again)
        self.assertEqual(_count_lines(again), _count_lines(full_stdout))

    def test_detached_head_is_restored(self) -> None:
        first = _git(self.repo, "rev-list", "--max-parents=0", "HEAD").strip()
        tip = _git(self.repo, "rev-parse", "HEAD").strip()
        _git(self.repo, "checkout", "-q", "--detach", tip)
        code, _stdout, stderr = self.run_main()
        self.assertEqual(code, 0, stderr)
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD").strip(), tip)
        self.assertNotEqual(first, tip)

    def test_changed_conditions_refuse_the_same_work_dir(self) -> None:
        code, _stdout, stderr = self.run_main()
        self.assertEqual(code, 0, stderr)
        config = self.tmp / "replay_config.json"
        config.write_text(json.dumps({"exclude_dirs": ["模板"]}), encoding="utf-8")
        code, stdout, stderr = self.run_main("--config", str(config))
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("exclude_dirs", stderr)

    def test_dirty_worktree_is_refused(self) -> None:
        before = self.head()
        _write(self.repo, "scratch.txt", "not committed")
        code, stdout, stderr = self.run_main()
        self.assertEqual(code, 2)
        self.assertEqual(stdout, "")
        self.assertIn("不干净", stderr)
        self.assertEqual(self.head(), before)
        self.assertFalse((self.tmp / "work").exists())

    def test_ignored_markdown_is_refused(self) -> None:
        _write(self.repo, ".gitignore", "drafts/\n")
        _commit(self.repo, "06-03T00:00", "ignore drafts")
        _write(self.repo, "drafts/x.md", "# 草稿\n\n" + _body("草"))
        code, _stdout, stderr = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("1 个被 .gitignore 忽略", stderr)


if __name__ == "__main__":
    unittest.main()
