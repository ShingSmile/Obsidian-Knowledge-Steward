"""E0：批量延迟运行 `eval/writeback/latency_batch.py` 的三个子命令。

不联网、不调真实模型：库是临时目录里新建的 git 仓库（自带身份和提交时间），笔记的文件夹名、文件名、标题、正文和
排除目录名里都放着探针字符串，命令的输出里一个都不能有。`run` 的分析函数换成假的（照 `test_writeback_jobs.py`
的做法注入：回调四个阶段、往这个任务自己的账本里写几行），预热时的向量调用换掉 `app.relations.snapshot.embed_texts`。
用例名后面的【测】注释对应 E0 卡“任务方案”第 3 节标了【测】的那一条。
"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import dataclasses
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import random
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from app.config import ROOT_DIR
from app.indexing.store import connect_sqlite
from app.relations.guide.live import load_active_guide
from app.relations.ledger import Ledger
from app.relations.snapshot import EmbedCache
from app.retrieval.embeddings import EmbeddingBatchResult
from app.writeback.analyze import ENV_EXCLUDE_DIRS, PHASES, AnalyzeFailed
from app.writeback.jobs import insert_job, ledger_path, new_job_id
from tests.test_writeback_jobs import CHAT_MODEL, fake_result, usage_record, write_standard_ledger


def _load_batch_module():
    name = "e0_latency_batch_under_test"
    spec = importlib.util.spec_from_file_location(name, ROOT_DIR / "eval" / "writeback" / "latency_batch.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclass 要在 sys.modules 里找得到它的模块
    spec.loader.exec_module(module)
    return module


lb = _load_batch_module()

UTC = timezone.utc
GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}
# 探针：文件夹名、文件名、标题、正文、排除目录名都带着它们。
INBOX = "私密收件箱-kiwi-4410"
EXCLUDED = "私密模板-plum-5512"
DOT_DIR = ".私密隐藏-durian-2207"
PROBES = ("kiwi-4410", "plum-5512", "durian-2207", "papaya-0093", "mango-7781", "私密", "秘密")
MODEL_ENV = {
    "KS_RELATION_BASE_URL": "http://127.0.0.1:9/never-called",
    "KS_RELATION_MODEL": "fake-chat",
    "KS_RELATION_EMBED_BASE_URL": "http://127.0.0.1:9/never-called",
    "KS_RELATION_EMBED_MODEL": "fake-embed",
}
CODE_VERSION = "abc1234"


def note_path(index: int) -> str:
    return f"{INBOX}/秘密笔记-papaya-0093-{index:02d}.md"


def paragraph(tag: str, chars: int) -> str:
    unit = "这是编造的段落文字只用来凑够字数"
    return (unit * (chars // len(unit) + 1))[:chars] + tag


def note_text(tag: str, sections: int = 1) -> str:
    """`sections` 个合格章节（每节 320 字：同级小节不足 300 字时解析器会把它们并成一节）。"""
    body = "".join(f"## 小节{k}\n\n{paragraph(f'{tag}-{k}', 320)}\n\n" for k in range(sections))
    return f"# 秘密标题-mango-7781-{tag}\n\n{body}"


def no_section_text(tag: str) -> str:
    """正文（连标题行）超过 200 字，但去掉标题行和空白后只有 140 多字：没有合格章节（要 150 字）。"""
    headings = "".join(f"## 空小节标题{k:02d}\n\n" for k in range(10))
    return f"# 秘密标题-mango-7781-{tag}\n\n{paragraph(tag, 140)}\n\n{headings}"


def git(repo: Path, *args: str, when: datetime | None = None) -> str:
    env = {**os.environ, **GIT_IDENTITY}
    if when is not None:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = when.isoformat()
    return subprocess.run(
        ["git", "-C", str(repo), *args], env=env, capture_output=True, text=True, check=True
    ).stdout


class Repo:
    """临时目录里的一个 git 仓库，提交时间由测试指定。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir(parents=True)
        git(path, "init", "-q", "-b", "main")

    def commit(
        self,
        when: datetime,
        *,
        write: dict[str, str] | None = None,
        delete: tuple[str, ...] = (),
        rename: dict[str, str] | None = None,
    ) -> str:
        for relative, text in (write or {}).items():
            target = self.path / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        for relative in delete:
            git(self.path, "rm", "-q", relative)
        for old, new in (rename or {}).items():
            (self.path / new).parent.mkdir(parents=True, exist_ok=True)
            git(self.path, "mv", old, new)
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "-m", f"commit at {when.isoformat()}", when=when)
        return git(self.path, "rev-parse", "HEAD").strip()


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.outputs: list[str] = []

    def cli(self, *argv: str, **options) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = lb.main(list(argv), **options)
        self.outputs += [stdout.getvalue(), stderr.getvalue()]
        return code, stdout.getvalue(), stderr.getvalue()

    def assert_private(self) -> None:
        """这个用例里所有命令的输出都没有探针（路径、文件夹名、标题、正文、排除目录名）。"""
        for output in self.outputs:
            for probe in PROBES:
                self.assertNotIn(probe, output)

    def write_config(self) -> Path:
        path = self.root / "replay_config.json"
        path.write_text(json.dumps({"exclude_dirs": [EXCLUDED]}, ensure_ascii=False), encoding="utf-8")
        return path


# ---------------------------------------------------------------- prepare-vault


def at(month: int, day: int, year: int = 2026) -> datetime:
    return datetime(year, month, day, 10, 0, tzinfo=UTC)


class PrepareVaultTests(_Base):
    A = f"{INBOX}/甲-mango-7781.md"
    B = f"{INBOX}/乙-mango-7781.md"
    B_RENAMED = "归档-durian-2207/乙改名-mango-7781.md"
    C = "读书-plum-5512/丙-mango-7781.md"
    D = f"{INBOX}/丁-mango-7781.md"
    E = "旁支-papaya-0093/戊-mango-7781.md"

    def setUp(self) -> None:
        super().setUp()
        self.source = Repo(self.root / "source")
        self.c1 = self.source.commit(at(1, 5), write={self.A: note_text("a"), self.B: note_text("b")})
        self.c2 = self.source.commit(at(2, 10), write={self.C: note_text("c"), self.A: note_text("a2")})
        self.c3 = self.source.commit(at(3, 15), rename={self.B: self.B_RENAMED})  # 一次改名
        # 旁支上的提交：不在主线（第一父）上，它加的文件对不上谱系。
        git(self.source.path, "checkout", "-q", "-b", "side")
        self.c5 = self.source.commit(at(3, 20), write={self.E: note_text("e")})
        git(self.source.path, "checkout", "-q", "main")
        self.c4 = self.source.commit(at(4, 1), write={self.D: note_text("d")})

    def prepare(self, commit: str, dest: Path) -> tuple[int, str, str]:
        return self.cli("prepare-vault", "--source", str(self.source.path), "--commit", commit, "--dest", str(dest))

    def mtime(self, dest: Path, relative: str) -> float:
        return (dest / relative).stat().st_mtime

    def test_mtimes_are_first_add_times_across_edit_and_rename(self) -> None:  # 【测】
        dest = self.root / "vault"
        code, stdout, stderr = self.prepare(self.c3[:10], dest)
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(git(dest, "rev-parse", "HEAD").strip(), self.c3)
        self.assertEqual(self.mtime(dest, self.A), at(1, 5).timestamp())  # 第二个提交改过，仍是第一次入库的时间
        self.assertEqual(self.mtime(dest, self.B_RENAMED), at(1, 5).timestamp())  # 改过名，跟着谱系
        self.assertEqual(self.mtime(dest, self.C), at(2, 10).timestamp())
        self.assertFalse((dest / self.D).exists())  # 之后的提交加的不在副本里
        self.assertIn(f"库副本的提交号：{self.c3}", stdout)
        self.assertIn(".md 文件 3 个：修改时间设成首次入库时间的 3 个，对不上谱系、没动的 0 个", stdout)
        self.assert_private()

    def test_files_off_the_lineage_are_left_alone_and_counted(self) -> None:
        dest = self.root / "vault"
        before = datetime.now(UTC).timestamp() - 5
        code, stdout, _stderr = self.prepare(self.c5, dest)
        self.assertEqual(code, 0)
        self.assertIn(".md 文件 4 个：修改时间设成首次入库时间的 3 个，对不上谱系、没动的 1 个", stdout)
        self.assertGreater(self.mtime(dest, self.E), before)  # 没动：还是克隆那一刻
        self.assertEqual(self.mtime(dest, self.B_RENAMED), at(1, 5).timestamp())
        self.assert_private()

    def test_existing_dest_is_refused_and_left_untouched(self) -> None:
        dest = self.root / "vault"
        dest.mkdir()
        (dest / "keep.txt").write_text("x", encoding="utf-8")
        code, stdout, stderr = self.prepare(self.c3, dest)
        self.assertEqual((code, stdout), (2, ""))
        self.assertIn("已经存在", stderr)
        self.assertEqual(sorted(path.name for path in dest.iterdir()), ["keep.txt"])

    def test_unknown_commit_is_refused_before_cloning(self) -> None:
        dest = self.root / "vault"
        code, _stdout, stderr = self.prepare("0" * 40, dest)
        self.assertEqual(code, 2)
        self.assertIn("--commit 在里面找不到", stderr)
        self.assertFalse(dest.exists())


# ---------------------------------------------------------------- pick


class PickTests(_Base):
    """回放规则的窗口是 2025-12-01 到 2026-11-26（`build_pool.py` 的默认值），正文至少 200 字。"""

    GOOD = [note_path(index) for index in range(1, 9)]
    # 合格章节数：第一篇 22 个（封顶后算 20），其余 1、2、3 轮着来。
    SECTIONS = {GOOD[0]: 22, **{path: 1 + index % 3 for index, path in enumerate(GOOD[1:])}}
    DELETED = f"{INBOX}/将被删-mango-7781.md"

    def setUp(self) -> None:
        super().setUp()
        self.config = self.write_config()
        source = Repo(self.root / "source")
        source.commit(at(6, 1, 2025), write={f"{INBOX}/窗口前-mango-7781.md": note_text("old")})
        source.commit(at(1, 5), write={path: note_text(path[-6:-3], self.SECTIONS[path]) for path in self.GOOD[:4]})
        source.commit(
            at(2, 5),
            write={
                **{path: note_text(path[-6:-3], self.SECTIONS[path]) for path in self.GOOD[4:]},
                f"{EXCLUDED}/模板-mango-7781.md": note_text("tpl"),
                f"{DOT_DIR}/隐藏-mango-7781.md": note_text("dot"),
                f"{INBOX}/太短-mango-7781.md": "# 秘密标题-mango-7781\n\n" + paragraph("short", 100),
                f"{INBOX}/无合格章节-mango-7781.md": no_section_text("none"),
            },
        )
        source.commit(at(3, 5), write={self.DELETED: note_text("del")})
        source.commit(at(4, 5), delete=(self.DELETED,))
        source.commit(at(5, 5), write={self.GOOD[1]: note_text("edited", 2)})  # 后来改过的照样是候选
        self.source = source.path
        self.vault = self.root / "vault"
        code, _stdout, _stderr = self.cli(
            "prepare-vault", "--source", str(self.source), "--commit", "HEAD", "--dest", str(self.vault)
        )
        self.assertEqual(code, 0)

    def pick(self, out: Path, *, n: int, seed: int) -> tuple[int, str, str]:
        return self.cli(
            "pick", "--source", str(self.source), "--vault", str(self.vault), "--config", str(self.config),
            "--n", str(n), "--seed", str(seed), "--out", str(out),
        )

    def test_same_input_and_seed_give_the_same_bytes_another_seed_differs(self) -> None:  # 【测】
        first, second, other = self.root / "a.txt", self.root / "b.txt", self.root / "c.txt"
        self.assertEqual(self.pick(first, n=5, seed=20261210)[0], 0)
        self.assertEqual(self.pick(second, n=5, seed=20261210)[0], 0)
        self.assertEqual(self.pick(other, n=5, seed=7)[0], 0)
        self.assertEqual(first.read_bytes(), second.read_bytes())
        self.assertNotEqual(first.read_bytes(), other.read_bytes())
        # 规则本身：候选按路径排序后 random.Random(seed).sample，名单的顺序就是抽出来的顺序。
        expected = random.Random(20261210).sample(sorted(self.GOOD), 5)
        self.assertEqual(first.read_text(encoding="utf-8"), "".join(f"{path}\n" for path in expected))
        self.assert_private()

    def test_candidates_follow_the_replay_and_live_rules(self) -> None:
        out = self.root / "list.txt"
        code, stdout, stderr = self.pick(out, n=100, seed=20261210)
        self.assertEqual((code, stderr), (0, ""))
        # 不够就全取：窗口前、排除目录、点开头目录、太短的回放规则就去掉了；删掉的不在副本里；还有一篇没有合格章节。
        self.assertEqual(sorted(out.read_text(encoding="utf-8").splitlines()), sorted(self.GOOD))
        self.assertIn("回放的合格新笔记 10 篇；去掉的：不在库副本里 ×1、没有合格章节 ×1", stdout)
        self.assertIn("候选 8 篇；抽了 8 篇（种子 20261210）", stdout)
        # 每篇合格章节数 20(封顶)、2(改过)、3、1、2、3、1、2 → 排好 1 1 2 2 2 3 3 20：第 4 个、第 8 个。
        self.assertIn("每篇合格章节数（封顶 20）：中位数 2，第 90 百分位 20，最大 20", stdout)
        self.assertIn(f"名单 sha256：{hashlib.sha256(out.read_bytes()).hexdigest()}", stdout)
        self.assertIn(f"库副本的提交号：{git(self.vault, 'rev-parse', 'HEAD').strip()}", stdout)
        self.assert_private()

    def test_parsing_does_not_leave_the_replay_dir_redirected(self) -> None:
        before = os.environ.get("KS_REPLAY_DIR")
        self.assertEqual(self.pick(self.root / "list.txt", n=3, seed=1)[0], 0)
        self.assertEqual(os.environ.get("KS_REPLAY_DIR"), before)

    def test_vault_that_is_not_a_git_repository_is_refused(self) -> None:
        plain = self.root / "plain"
        plain.mkdir()
        code, _stdout, stderr = self.cli(
            "pick", "--source", str(self.source), "--vault", str(plain), "--config", str(self.config),
            "--out", str(self.root / "list.txt"),
        )
        self.assertEqual(code, 2)
        self.assertIn("不是 git 仓库", stderr)
        self.assertFalse((self.root / "list.txt").exists())


# ---------------------------------------------------------------- run


def fake_embed_texts(texts, *, settings, provider_targets):  # noqa: ANN001, ANN201
    return EmbeddingBatchResult(
        embeddings=[[1.0, 0.0, 0.0] for _ in texts],
        provider_name="fake",
        model_name="fake-embed",
        usage={"prompt_tokens": 5 * len(texts)},
    )


class ScriptedAnalyzer:
    """假的 `analyze_note`（同样的关键字参数）：回调四个阶段、写 `test_writeback_jobs` 的标准账本，返回它的
    `fake_result`；`fail[路径] = 原因短名` 时在 judging 阶段抛 `AnalyzeFailed`。记下调用顺序和当时的排除目录变量。"""

    def __init__(self, fail: dict[str, str] | None = None) -> None:
        self.fail = fail or {}
        self.calls: list[str] = []
        self.exclude_env: list[str | None] = []

    def __call__(self, *, note_path: str, settings, job_id: str, on_phase=None):  # noqa: ANN001, ANN204
        self.calls.append(note_path)
        self.exclude_env.append(os.environ.get(ENV_EXCLUDE_DIRS))
        for phase in PHASES:
            on_phase(phase)
            if phase == "indexing":
                write_standard_ledger(settings, job_id, note_path)
            if phase == "judging" and note_path in self.fail:
                raise AnalyzeFailed(phase, self.fail[note_path])
        return fake_result(job_id, note_path)


class _RunBase(_Base):
    NOTES = [note_path(index) for index in range(1, 8)]

    def setUp(self) -> None:
        super().setUp()
        self.config = self.write_config()
        vault = Repo(self.root / "vault")
        vault.commit(
            at(5, 1),
            write={
                **{path: note_text(path[-6:-3]) for path in self.NOTES},
                f"{EXCLUDED}/模板-mango-7781.md": note_text("tpl"),
                f"{DOT_DIR}/隐藏-mango-7781.md": note_text("dot"),
            },
        )
        self.vault = vault
        self.out = self.root / "run"
        self.code_version = CODE_VERSION
        self.write_list(self.NOTES[:3])
        env = mock.patch.dict(os.environ, MODEL_ENV)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(ENV_EXCLUDE_DIRS, None)
        embed = mock.patch("app.relations.snapshot.embed_texts", side_effect=fake_embed_texts)
        self.embed = embed.start()
        self.addCleanup(embed.stop)

    def write_list(self, paths: list[str]) -> None:
        self.notes_file = self.root / "list.txt"
        self.notes_file.write_text("".join(f"{path}\n" for path in paths), encoding="utf-8")

    def run_batch(self, analyzer: ScriptedAnalyzer, *extra: str) -> tuple[int, str, str]:
        return self.cli(
            "run", "--vault", str(self.vault.path), "--notes", str(self.notes_file), "--out", str(self.out),
            "--config", str(self.config), *extra,
            analyze=analyzer, code_version=lambda: self.code_version, poll_seconds=0.01,
        )

    def jobs(self) -> list[dict]:
        connection = connect_sqlite(self.out / "product.sqlite3")
        try:
            rows = connection.execute("SELECT * FROM analysis_job ORDER BY requested_at, job_id;").fetchall()
        finally:
            connection.close()
        return [dict(row) for row in rows]

    def manifest(self) -> dict:
        return json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))


class RunTests(_RunBase):
    def test_three_notes_run_one_by_one_and_end_up_done(self) -> None:  # 【测】
        seed = self.root / "seed_cache.sqlite3"
        with EmbedCache(seed) as cache:
            cache.put_many({"seeded-key": [0.0, 1.0, 0.0]})
        analyzer = ScriptedAnalyzer()
        code, stdout, stderr = self.run_batch(analyzer, "--seed-embed-cache", str(seed), "--label", "before")
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(analyzer.calls, self.NOTES[:3])
        jobs = self.jobs()
        self.assertEqual([(job["note_path"], job["status"]) for job in jobs], [(path, "done") for path in self.NOTES[:3]])
        # 一篇做完才提交下一篇：后一个任务的提交时间不早于前一个的结束时间（任务耗时里没有排队）。
        for earlier, later in zip(jobs, jobs[1:]):
            self.assertGreaterEqual(later["requested_at"], earlier["finished_at"])
        # 排除目录只通过这次运行的环境变量给分析函数，跑完还原。
        self.assertEqual(analyzer.exclude_env, [EXCLUDED] * 3)
        self.assertIsNone(os.environ.get(ENV_EXCLUDE_DIRS))

        # 预热：同步了一次索引（排除目录和点开头的目录不进），向量调用记在 _warmup 的账本里；种子缓存复制过去了。
        live = self.out / "live"
        self.assertTrue((live / "index.sqlite3").is_file())
        self.assertIn("预热（同步索引，不属于任何任务）：笔记 7 篇，新算向量的段落 7 个，命中缓存的段落 0 个", stdout)
        warmup_rows = (live / "runs" / "_warmup" / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertTrue(warmup_rows)
        self.assertTrue(all(json.loads(row)["kind"] == "embedding" for row in warmup_rows))
        with EmbedCache(live / "embed_cache.sqlite3") as cache:
            self.assertIn("seeded-key", cache.get_many(["seeded-key"]))

        # 进度、汇总、最后一行。
        self.assertIn("[1/3] done ", stdout)
        self.assertIn("[3/3] done ", stdout)
        self.assertIn("对话 2 次（失败 0），向量 4 次", stdout)
        self.assertIn("本次提交 3 篇：完成 3，失败 0", stdout)
        self.assertIn("运行目录累计完成 3 篇（名单 3 篇）", stdout)
        self.assertIn("对话调用 6 次，失败 0 次；向量调用 12 次", stdout)
        self.assertIn(f"产品库：{(self.out / 'product.sqlite3').resolve()}", stdout)
        self.assertTrue(stdout.splitlines()[-1].startswith("done UTC "))

        manifest = self.manifest()
        self.assertEqual(manifest["config"]["label"], "before")
        self.assertEqual(manifest["config"]["vault_commit"], git(self.vault.path, "rev-parse", "HEAD").strip())
        self.assertEqual(
            {key: manifest["config"][key] for key in ("notes_in_list", "notes_this_run", "limit", "chat_model",
                                                       "embed_model", "resumed", "seeded_embed_cache", "stopped")},
            {"notes_in_list": 3, "notes_this_run": 3, "limit": None, "chat_model": "fake-chat",
             "embed_model": "fake-embed", "resumed": False, "seeded_embed_cache": True, "stopped": None},
        )
        self.assertEqual(set(manifest["inputs"]), {str(self.notes_file.resolve()), str(self.config.resolve())})
        state = json.loads((self.out / "run_state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["code_version"], CODE_VERSION)

        # 用量报表读得出来：各阶段都有 3 个样本。
        report = lb._usage_report().build_report(
            self.out / "product.sqlite3", code_version=lambda: CODE_VERSION, worktree_dirty=lambda: False
        )
        self.assertEqual(report.jobs_done, 3)
        self.assertEqual({phase: stats.count for phase, stats in report.phase_durations.items()},
                         {phase: 3 for phase in PHASES})
        self.assert_private()

    def test_second_run_skips_done_notes_and_resubmits_leftovers(self) -> None:  # 【测】
        first = ScriptedAnalyzer()
        self.assertEqual(self.run_batch(first, "--limit", "2")[0], 0)
        self.assertEqual(first.calls, self.NOTES[:2])
        self.assertEqual(self.manifest()["config"]["limit"], 2)
        # 上次进程没做完：第三篇还排着队。
        connection = connect_sqlite(self.out / "product.sqlite3")
        try:
            insert_job(connection, job_id=new_job_id(), note_path=self.NOTES[2], requested_at=datetime.now(UTC))
            connection.commit()
        finally:
            connection.close()

        second = ScriptedAnalyzer()
        code, stdout, _stderr = self.run_batch(second)
        self.assertEqual(code, 0)
        self.assertEqual(second.calls, [self.NOTES[2]])  # 已经 done 的不再提交
        statuses = [(job["note_path"], job["status"], job["error_code"]) for job in self.jobs()]
        self.assertEqual(statuses, [
            (self.NOTES[0], "done", None),
            (self.NOTES[1], "done", None),
            (self.NOTES[2], "failed", "interrupted"),
            (self.NOTES[2], "done", None),
        ])
        self.assertIn("已经完成、跳过 2 篇，要提交 1 篇；上次留下、标成中断的任务 1 个", stdout)
        self.assertIn("[3/3] done ", stdout)
        self.assertEqual((self.manifest()["config"]["resumed"], self.manifest()["config"]["limit"]), (True, None))

        third = ScriptedAnalyzer()
        self.assertEqual(self.run_batch(third)[0], 0)
        self.assertEqual(third.calls, [])
        self.assert_private()

    def test_changed_list_vault_or_code_refuses_to_resume(self) -> None:  # 【测】（名单哈希）
        self.assertEqual(self.run_batch(ScriptedAnalyzer())[0], 0)
        jobs_before = len(self.jobs())
        cases = {
            "名单文件的哈希": lambda: self.write_list(list(reversed(self.NOTES[:3]))),
            "库副本的提交号": lambda: self.vault.commit(at(6, 1), write={self.NOTES[3]: note_text("later")}),
            "代码版本": lambda: setattr(self, "code_version", "def5678"),
        }
        for label, change in cases.items():
            with self.subTest(changed=label):
                snapshot = (self.notes_file.read_bytes(), git(self.vault.path, "rev-parse", "HEAD"), self.code_version)
                change()
                analyzer = ScriptedAnalyzer()
                code, stdout, stderr = self.run_batch(analyzer)
                self.assertEqual((code, stdout), (2, ""))
                self.assertIn(f"运行目录里记的{label}和这次的不一样，不能接着跑", stderr)
                self.assertEqual(analyzer.calls, [])
                self.assertEqual(len(self.jobs()), jobs_before)
                # 还原，下一种情况只改它自己那一样。
                self.notes_file.write_bytes(snapshot[0])
                git(self.vault.path, "reset", "-q", "--hard", snapshot[1].strip())
                self.code_version = snapshot[2]
        self.assert_private()

    def test_three_consecutive_chat_unavailable_stop_with_exit_2(self) -> None:  # 【测】
        self.write_list(self.NOTES[:5])
        analyzer = ScriptedAnalyzer(fail={path: "chat_unavailable" for path in self.NOTES[:5]})
        code, stdout, stderr = self.run_batch(analyzer)
        self.assertEqual((code, stderr), (2, ""))
        self.assertEqual(analyzer.calls, self.NOTES[:3])  # 第四、五篇没有提交
        self.assertEqual([job["error_code"] for job in self.jobs()], ["chat_unavailable"] * 3)
        self.assertIn("停下：连续 3 个任务以 chat_unavailable 失败（模型服务或余额的问题，接着跑只会白跑）", stdout)
        self.assertIn("本次提交 3 篇：完成 0，失败 3（chat_unavailable ×3）", stdout)
        self.assertTrue(stdout.splitlines()[-1].startswith("done UTC "))
        self.assertEqual(self.manifest()["config"]["stopped"], "chat_unavailable")
        self.assert_private()

    def test_other_failures_reset_the_count_and_both_service_codes_count(self) -> None:
        self.write_list(self.NOTES)
        analyzer = ScriptedAnalyzer(fail={
            self.NOTES[0]: "chat_unavailable",
            self.NOTES[1]: "chat_unavailable",
            self.NOTES[2]: "new_note_unreadable",  # 别的失败照记、继续，连续数重新算
            self.NOTES[3]: "embedding_unavailable",
            self.NOTES[4]: "chat_unavailable",
            self.NOTES[5]: "chat_unavailable",
        })
        code, stdout, _stderr = self.run_batch(analyzer)
        self.assertEqual(code, 2)
        self.assertEqual(analyzer.calls, self.NOTES[:6])  # 第七篇没有提交
        self.assertEqual([job["error_code"] for job in self.jobs()], [
            "chat_unavailable", "chat_unavailable", "new_note_unreadable", "embedding_unavailable",
            "chat_unavailable", "chat_unavailable",
        ])
        self.assertIn("[6/7] failed chat_unavailable ", stdout)
        self.assertIn("停下：连续 3 个任务以 chat_unavailable 失败", stdout)
        self.assertIn("本次提交 6 篇：完成 0，失败 6（chat_unavailable ×4、embedding_unavailable ×1、new_note_unreadable ×1）", stdout)
        self.assertTrue(stdout.splitlines()[-1].startswith("done UTC "))
        self.assertEqual(self.manifest()["config"]["stopped"], "chat_unavailable")
        self.assert_private()

    def test_progress_and_summary_never_show_list_paths(self) -> None:  # 【测】
        self.write_list(self.NOTES[:4])
        analyzer = ScriptedAnalyzer(fail={self.NOTES[1]: "exception"})
        code, stdout, stderr = self.run_batch(analyzer, "--label", "label-without-probes")
        self.assertEqual(code, 0)
        self.assertIn("[2/4] failed exception ", stdout)
        for path in self.NOTES[:4]:
            self.assertNotIn(path, stdout + stderr)
            self.assertNotIn(Path(path).stem, stdout + stderr)
        self.assert_private()

    def test_warm_up_failure_submits_nothing(self) -> None:
        self.embed.side_effect = None
        self.embed.return_value = EmbeddingBatchResult(embeddings=[], disabled=True, disabled_reason="http_503")
        analyzer = ScriptedAnalyzer()
        with mock.patch("app.relations.snapshot.time.sleep"):
            code, _stdout, stderr = self.run_batch(analyzer)
        self.assertEqual(code, 2)
        self.assertIn("预热（同步索引）失败：embedding_unavailable；没有提交任何任务", stderr)
        self.assertEqual(analyzer.calls, [])
        self.assertFalse((self.out / "product.sqlite3").exists())
        self.assert_private()

    def test_missing_model_config_is_refused_before_writing_anything(self) -> None:
        blank = {key: "" for key in ("KS_RELATION_BASE_URL", "KS_RELATION_MODEL", "KS_CLOUD_BASE_URL",
                                     "KS_CLOUD_CHAT_MODEL")}
        with mock.patch.dict(os.environ, blank):
            code, stdout, stderr = self.run_batch(ScriptedAnalyzer())
        self.assertEqual((code, stdout), (2, ""))
        self.assertIn("对话模型没有配置", stderr)
        self.assertFalse(self.out.exists())

    def test_non_empty_directory_without_state_is_refused(self) -> None:
        self.out.mkdir()
        (self.out / "something.sqlite3").write_bytes(b"")
        code, stdout, stderr = self.run_batch(ScriptedAnalyzer())
        self.assertEqual((code, stdout), (2, ""))
        self.assertIn("运行目录不是空的、也没有 run_state.json", stderr)
        self.assertEqual(sorted(path.name for path in self.out.iterdir()), ["something.sqlite3"])


def good_guide(statement: str = "编造的规则文字") -> dict:
    return {
        "vault": {"until_commit": "abc", "commits_scanned": 3, "notes": 5},
        "kinds": [{"scope": "收件箱", "role": "草稿"}],
        "rules": [{
            "id": "R1", "about": "duplicate", "new_scope": "新", "old_scope": "旧", "habit": "merge",
            "statement": statement, "evidence": {"events": 3, "consistent": 3, "examples": []},
        }],
    }


class GuideTests(_RunBase):
    """E0c `run --guide`。沿用 RunTests 的库、名单和假向量（继承来的用例会再跑一遍，不带 --guide）。"""

    def write_guide(self, guide: object, name: str = "guide.json") -> Path:
        path = self.root / name
        path.write_text(json.dumps(guide, ensure_ascii=False), encoding="utf-8")
        return path

    def state(self) -> dict:
        return json.loads((self.out / "run_state.json").read_text(encoding="utf-8"))

    def test_guide_is_installed_as_the_active_guide_and_hashed(self) -> None:  # 【测】
        guide_file = self.write_guide(good_guide())
        sha = hashlib.sha256(guide_file.read_bytes()).hexdigest()
        code, stdout, stderr = self.run_batch(ScriptedAnalyzer(), "--guide", str(guide_file))
        self.assertEqual((code, stderr), (0, ""))
        live = self.out / "live"
        self.assertTrue((live / "guide" / "guide.json").is_file())
        self.assertEqual(load_active_guide(live), good_guide())
        self.assertEqual(self.state()["guide_sha256"], sha)
        self.assertEqual(self.manifest()["config"]["guide_sha256"], sha)
        self.assertIn(f"规范：带了，规则 1 条，sha256 {sha[:12]}", stdout)
        self.assertNotIn("编造的规则文字", stdout + stderr)
        # 接着跑：同一份规范可以；不再重写。
        code, _stdout, _stderr = self.run_batch(ScriptedAnalyzer(), "--guide", str(guide_file))
        self.assertEqual(code, 0)
        self.assert_private()

    def test_resuming_with_another_guide_or_none_is_refused(self) -> None:  # 【测】
        first = self.write_guide(good_guide())
        self.assertEqual(self.run_batch(ScriptedAnalyzer(), "--guide", str(first))[0], 0)
        other = self.write_guide(good_guide("另一句"), "other.json")
        for extra in (("--guide", str(other)), ()):
            with self.subTest(extra=extra):
                analyzer = ScriptedAnalyzer()
                code, stdout, stderr = self.run_batch(analyzer, *extra)
                self.assertEqual((code, stdout), (2, ""))
                self.assertIn("运行目录里记的规范的哈希和这次的不一样，不能接着跑", stderr)
                self.assertEqual(analyzer.calls, [])
        self.assertEqual(load_active_guide(self.out / "live"), good_guide())

    def test_invalid_guide_is_refused_and_no_run_dir_is_made(self) -> None:  # 【测】
        broken = good_guide()
        broken["rules"][0]["habit"] = "no-such-habit"
        not_json = self.root / "bad.json"
        not_json.write_text("{ not json", encoding="utf-8")
        for path in (self.write_guide(broken), not_json, self.root / "missing.json"):
            with self.subTest(guide=path.name):
                code, stdout, stderr = self.run_batch(ScriptedAnalyzer(), "--guide", str(path))
                self.assertEqual((code, stdout), (2, ""))
                self.assertIn("--guide", stderr)
                self.assertFalse(self.out.exists())

    def test_without_guide_nothing_is_installed_and_old_run_dirs_resume(self) -> None:  # 【测】
        code, stdout, _stderr = self.run_batch(ScriptedAnalyzer(), "--limit", "2")
        self.assertEqual(code, 0)
        self.assertIn("规范：没带", stdout)
        live = self.out / "live"
        self.assertFalse((live / "guide" / "guide.json").exists())
        self.assertIsNone(load_active_guide(live))
        self.assertIsNone(self.state()["guide_sha256"])
        self.assertIsNone(self.manifest()["config"]["guide_sha256"])
        # 旧的运行目录：run_state.json 里没有这个键。
        state = self.state()
        del state["guide_sha256"]
        (self.out / "run_state.json").write_text(json.dumps(state), encoding="utf-8")
        analyzer = ScriptedAnalyzer()
        self.assertEqual(self.run_batch(analyzer)[0], 0)
        self.assertEqual(analyzer.calls, [self.NOTES[2]])


class CacheAwareAnalyzer(ScriptedAnalyzer):
    """第一次见到一篇笔记：标准账本；再见到：不发对话（账本里只有向量），结果带 `chat_cache_hits=2`。"""

    def __init__(self) -> None:
        super().__init__()
        self.seen: set[str] = set()

    def __call__(self, *, note_path: str, settings, job_id: str, on_phase=None):  # noqa: ANN001, ANN204
        again = note_path in self.seen
        self.seen.add(note_path)
        if not again:
            return super().__call__(note_path=note_path, settings=settings, job_id=job_id, on_phase=on_phase)
        self.calls.append(note_path)
        for phase in PHASES:
            on_phase(phase)
        Ledger(ledger_path(settings, job_id)).append(
            usage_record(job_id, kind="embedding", model="fake-embed", input_tokens=10)
        )
        return dataclasses.replace(fake_result(job_id, note_path), chat_cache_hits=2)


class RerunTests(_RunBase):
    """E0c `rerun`。继承 RunTests 的库、名单和假向量。"""

    def setUp(self) -> None:
        super().setUp()
        self.copy = self.root / "rerun"
        self.write_list(self.NOTES[:4])
        self.analyzer = CacheAwareAnalyzer()
        self.assertEqual(self.run_batch(self.analyzer, "--limit", "3")[0], 0)  # 第四篇没跑

    def rerun(self, *extra: str, analyzer=None, out: Path | None = None) -> tuple[int, str, str]:  # noqa: ANN001
        return self.cli(
            "rerun", "--from", str(self.out), "--out", str(out or self.copy), "--vault", str(self.vault.path),
            "--notes", str(self.notes_file), "--config", str(self.config), *extra,
            analyze=analyzer or self.analyzer, code_version=lambda: self.code_version, poll_seconds=0.01,
        )

    def tree_hashes(self, root: Path) -> dict[str, str]:
        return {
            path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(root.rglob("*")) if path.is_file()
        }

    def test_resubmits_first_k_done_notes_in_a_copy_and_reports_totals(self) -> None:  # 【测】
        before = self.tree_hashes(self.out)
        self.analyzer.calls.clear()
        code, stdout, stderr = self.rerun("--first", "3")
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(self.tree_hashes(self.out), before)  # --from 一个字节没动
        self.assertEqual(self.analyzer.calls, self.NOTES[:3])
        self.assertIn("[1/3] done ", stdout)
        self.assertIn("真发出去的对话调用 0 次，命中缓存 2 次，新增待审条目 2 个", stdout)
        self.assertIn("再提交 3 篇：完成 3，失败 0", stdout)
        self.assertIn("真发出去的对话调用合计 0 次；命中缓存合计 6 次", stdout)
        self.assertIn("一次对话调用都没发的 3 篇；新增待审条目合计 6 个", stdout)
        self.assertTrue(stdout.splitlines()[-1].startswith("done UTC "))
        # 副本的任务表：原来 3 个 done，又多 3 个。
        connection = connect_sqlite(self.copy / "product.sqlite3")
        try:
            count = connection.execute("SELECT COUNT(*) FROM analysis_job;").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(count, 6)
        manifest = json.loads((self.copy / "rerun_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["config"]["first"], 3)
        self.assertEqual(manifest["config"]["code_version"], CODE_VERSION)
        self.assertEqual(manifest["config"]["totals"]["chat_cache_hits"], 6)
        self.assertEqual(manifest["config"]["totals"]["no_call_notes"], 3)
        self.assert_private()

    def test_only_done_notes_among_the_first_k_are_resubmitted(self) -> None:  # 【测】
        self.analyzer.calls.clear()
        code, stdout, _stderr = self.rerun("--first", "4")  # 第四篇没完成过
        self.assertEqual(code, 0)
        self.assertEqual(self.analyzer.calls, self.NOTES[:3])
        self.assertIn("再提交 3 篇", stdout)
        self.analyzer.calls.clear()
        code, stdout, _stderr = self.rerun("--first", "2", out=self.root / "rerun2")
        self.assertEqual(code, 0)
        self.assertEqual(self.analyzer.calls, self.NOTES[:2])

    def test_missing_cache_hits_key_counts_as_zero_and_real_calls_are_reported(self) -> None:  # 【测】
        plain = ScriptedAnalyzer()  # 结果里没有 chat_cache_hits，账本里有 2 次对话
        code, stdout, _stderr = self.rerun("--first", "1", analyzer=plain)
        self.assertEqual(code, 0)
        self.assertIn("真发出去的对话调用 2 次，命中缓存 0 次", stdout)
        self.assertIn("真发出去的对话调用合计 2 次；命中缓存合计 0 次", stdout)
        self.assertIn("一次对话调用都没发的 0 篇", stdout)

    def test_existing_out_is_refused_and_left_alone(self) -> None:  # 【测】
        self.copy.mkdir()
        (self.copy / "keep.txt").write_text("x", encoding="utf-8")
        code, stdout, stderr = self.rerun()
        self.assertEqual((code, stdout), (2, ""))
        self.assertIn("--out 已经存在", stderr)
        self.assertEqual(sorted(path.name for path in self.copy.iterdir()), ["keep.txt"])

    def test_mismatched_list_vault_or_code_is_refused_before_copying(self) -> None:  # 【测】（名单哈希）
        cases = {
            "名单文件的哈希": lambda: self.write_list(list(reversed(self.NOTES[:4]))),
            "库副本的提交号": lambda: self.vault.commit(at(6, 1), write={self.NOTES[4]: note_text("later")}),
            "代码版本": lambda: setattr(self, "code_version", "def5678"),
        }
        for label, change in cases.items():
            with self.subTest(changed=label):
                snapshot = (self.notes_file.read_bytes(), git(self.vault.path, "rev-parse", "HEAD").strip(), self.code_version)
                change()
                code, stdout, stderr = self.rerun()
                self.assertEqual((code, stdout), (2, ""))
                self.assertIn(f"--from 里记的{label}和这次的不一样，不能再跑", stderr)
                self.assertFalse(self.copy.exists())
                self.notes_file.write_bytes(snapshot[0])
                git(self.vault.path, "reset", "-q", "--hard", snapshot[1])
                self.code_version = snapshot[2]


class HelpTests(unittest.TestCase):
    def test_help_of_the_command_and_each_subcommand_prints(self) -> None:
        for argv in ([], ["prepare-vault"], ["pick"], ["run"], ["rerun"]):
            with self.subTest(argv=argv):
                completed = subprocess.run(
                    [sys.executable, str(ROOT_DIR / "eval" / "writeback" / "latency_batch.py"), *argv, "--help"],
                    capture_output=True, text=True, check=False, timeout=120,
                )
                self.assertEqual((completed.returncode, completed.stderr), (0, ""))
                self.assertIn("usage: latency_batch.py", completed.stdout)


if __name__ == "__main__":
    unittest.main()
