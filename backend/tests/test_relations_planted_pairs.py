"""Tests for T20c: backend/app/relations/planted_pairs.py and
eval/relations/build_planted_pairs.py (the planted vault's exam cases as
``planted-v1`` section pairs).

One small made-up planted vault is built once per module with the T20a
generator (world helpers from ``test_relations_planted``: 2 duplicate slots,
2 version slots, 4 evidence units -> 12 exam cases); every test works on its
own copy. Vectors come from an offline fake (hashed character trigrams, so
similar text gets similar vectors) patched in for ``embed_texts``; nothing
touches the network. Every test also points ``KS_REPLAY_DIR`` at a throwaway
"real" replay root holding sentinel files, so even a broken isolation could
never reach the repository's ``data/private/replay``.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock
import zlib

from app.relations import planted_pairs
from app.relations.contracts import CandidatePair, LabelRecord, Relation
from app.relations.jsonl import read_jsonl
from app.relations.ledger import Ledger
from app.relations.manifest import sha256_file
from app.relations.planted import build_planted_vault, check_world
from app.relations.planted_pairs import (
    CHECK_RULES,
    DATASET_VERSION,
    PlantedPairsError,
    category_order,
    check_planted_set,
    planted_note_key,
    program_label,
)
from app.retrieval.embeddings import EmbeddingBatchResult
from tests.test_relations_planted import world_data, write_world

_ROOT = Path(__file__).resolve().parents[2]
_CLI_PATH = _ROOT / "eval" / "relations" / "build_planted_pairs.py"


def _load_cli() -> object:
    spec = importlib.util.spec_from_file_location("relations_build_planted_pairs_cli", _CLI_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load {_CLI_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_CLI = _load_cli()
make_pair_id_v2 = _CLI.make_pair_id_v2  # type: ignore[attr-defined]

# ---------------------------------------------------------------------------
# Fake vectors and environment
# ---------------------------------------------------------------------------

_FAKE_MODEL = "fake-trigram"
_DIM = 64
_EMBED_ENV = {
    "KS_RELATION_EMBED_PROVIDER": "fake-provider",
    "KS_RELATION_EMBED_BASE_URL": "https://fake.example/v1",
    "KS_RELATION_EMBED_MODEL": _FAKE_MODEL,
    "KS_RELATION_EMBED_API_KEY": "k",
}


def _fake_vector(text: str) -> list[float]:
    vector = [0.0] * _DIM
    vector[0] = 1e-3
    for index in range(len(text) - 2):
        vector[zlib.crc32(text[index : index + 3].encode("utf-8")) % _DIM] += 1.0
    return vector


def _fake_embed_texts(texts, *, settings, provider_targets):  # noqa: ANN001 - test double
    texts = list(texts)
    return EmbeddingBatchResult(
        embeddings=[_fake_vector(text) for text in texts],
        provider_key="relation_embed",
        provider_name="fake-provider",
        model_name=_FAKE_MODEL,
        usage={"prompt_tokens": sum(len(text) for text in texts) or 1},
    )


_SEED = 11
_TEMPLATE: tempfile.TemporaryDirectory | None = None
_TEMPLATE_OUT: Path | None = None


def _test_world() -> dict:
    """``world_data()`` with each unit's headings prefixed by its tag (the first
    two characters of its titles).

    ``world_data()`` gives every unit of a slot the same headings and sentences
    that differ only in the tag, so the history notes of a duplicate slot (same
    heading as the exam's new note) would crowd the exam's own old note out of
    the top 3 in recall -- a quirk of that fixture, not something this file
    tests. Recall itself is the replay's code and is tested elsewhere.
    """
    data = world_data()
    for units in data["units"].values():
        for unit in units:
            tag = unit["old"]["title"][:2]
            for side in ("old", "new"):
                unit[side]["heading"] = tag + unit[side]["heading"]
    return data


def setUpModule() -> None:  # noqa: N802 - unittest hook
    global _TEMPLATE, _TEMPLATE_OUT
    _TEMPLATE = tempfile.TemporaryDirectory(prefix="planted-pairs-template-")
    world, problems = check_world(write_world(_TEMPLATE.name, _test_world()))
    assert world is not None and not problems, problems
    _TEMPLATE_OUT = Path(_TEMPLATE.name) / "out"
    result = build_planted_vault(world, _TEMPLATE_OUT, seed=_SEED)
    assert not result.violations, result.violations


def tearDownModule() -> None:  # noqa: N802 - unittest hook
    if _TEMPLATE is not None:
        _TEMPLATE.cleanup()


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", check=True, env=env
    ).stdout


def _tree_state(root: Path) -> dict[str, object]:
    """Every entry under ``root``: files with their bytes and mtime, directories by name."""
    state: dict[str, object] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_dir():
            state[rel + "/"] = path.stat().st_mtime_ns
        else:
            state[rel] = (path.read_bytes(), path.stat().st_mtime_ns)
    state["."] = root.stat().st_mtime_ns
    return state


class _Env:
    """A copy of the template vault, a throwaway "real" replay root, the fake
    embedder and the embedding env vars; ``close()`` undoes all of it."""

    def __init__(self) -> None:
        assert _TEMPLATE_OUT is not None
        self._tmp = tempfile.TemporaryDirectory(prefix="planted-pairs-test-")
        self.tmp = Path(self._tmp.name)
        self.vault_dir = self.tmp / "planted"
        shutil.copytree(_TEMPLATE_OUT, self.vault_dir, symlinks=True)
        self.real_root = self.tmp / "real-replay"
        (self.real_root / "shared").mkdir(parents=True)
        (self.real_root / "shared" / "embed_cache.sqlite3").write_bytes(b"real cache sentinel")
        (self.real_root / "shared" / "snapshot.sqlite3").write_bytes(b"real index sentinel")
        (self.real_root / "v2").mkdir()
        (self.real_root / "v2" / "pool.jsonl").write_text("{}\n", encoding="utf-8")
        self._locked: list[Path] = []
        self._patchers = [
            mock.patch.dict(os.environ, {"KS_REPLAY_DIR": str(self.real_root), **_EMBED_ENV}, clear=False),
            mock.patch("app.relations.snapshot.embed_texts", side_effect=_fake_embed_texts),
        ]
        for patcher in self._patchers:
            patcher.start()

    def lock(self, path: Path) -> None:
        """No read, write or listing inside ``path`` until :meth:`unlock`."""
        os.chmod(path, 0)
        self._locked.append(path)

    def unlock(self) -> None:
        while self._locked:
            os.chmod(self._locked.pop(), 0o755)

    def close(self) -> None:
        self.unlock()
        for patcher in reversed(self._patchers):
            patcher.stop()
        self._tmp.cleanup()

    # -- helpers -------------------------------------------------------------

    def main(self, *argv: str) -> tuple[int, str]:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = _CLI.main(list(argv))  # type: ignore[attr-defined]
        return code, buffer.getvalue()

    def build(self, *extra: str, vault_dir: Path | None = None) -> tuple[int, str]:
        return self.main("--vault-dir", str(vault_dir or self.vault_dir), "--split", "dev", *extra)

    def cases_json(self) -> dict:
        return json.loads((self.vault_dir / "cases.json").read_text(encoding="utf-8"))

    def write_cases_json(self, data: dict) -> None:
        (self.vault_dir / "cases.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def pairs(self) -> list[CandidatePair]:
        return list(read_jsonl(self.vault_dir / "pairs.jsonl", CandidatePair))  # type: ignore[arg-type]

    def labels(self) -> list[LabelRecord]:
        return list(read_jsonl(self.vault_dir / "labels.program.jsonl", LabelRecord))  # type: ignore[arg-type]

    def in_memory_build(self) -> tuple[planted_pairs.PlantedBuild, planted_pairs.PlantedCases]:
        layout = _CLI._Layout(self.vault_dir.resolve())  # type: ignore[attr-defined]
        cases = planted_pairs.load_cases(layout.cases)
        build = _CLI.run_build(  # type: ignore[attr-defined]
            layout, cases, split="dev", ledger=Ledger(self.tmp / "ledger.jsonl"), run_id="test-run"
        )
        return build, cases


class _EnvCase(unittest.TestCase):
    def setUp(self) -> None:
        self.env = _Env()
        self.addCleanup(self.env.close)


# ---------------------------------------------------------------------------
# Small pieces
# ---------------------------------------------------------------------------


class SmallPieceTests(unittest.TestCase):
    def test_program_label_takes_the_first_accepted_but_none_for_link_or_none(self) -> None:
        self.assertEqual(program_label([Relation.LINK, Relation.NONE]), Relation.NONE)
        self.assertEqual(program_label([Relation.MERGE]), Relation.MERGE)
        self.assertEqual(program_label([Relation.SUPERSEDE]), Relation.SUPERSEDE)
        self.assertEqual(program_label([Relation.MERGE, Relation.SUPERSEDE]), Relation.MERGE)

    def test_note_key_is_recomputable(self) -> None:
        self.assertEqual(planted_note_key("dev", "dev-c001"), "planted:dev:dev-c001")
        self.assertNotEqual(planted_note_key("dev", "dev-c001"), planted_note_key("dev", "dev-c002"))

    def test_category_order_is_the_generators_then_extras(self) -> None:
        order = category_order(["zzz.extra", "planted.dup.merge"])
        self.assertEqual(order[:6], list(planted_pairs.CATEGORY_ORDER))
        self.assertEqual(order[6:], ["zzz.extra"])

    def test_isolated_replay_root_moves_shared_dir_and_temp_dir_and_restores_both(self) -> None:
        from app.relations.paths import shared_dir

        with tempfile.TemporaryDirectory() as tmp:
            vault_dir = Path(tmp) / "v"
            system_temp = tempfile.gettempdir()
            for before in (str(Path(tmp) / "elsewhere"), None):
                env = {} if before is None else {"KS_REPLAY_DIR": before}
                with mock.patch.dict(os.environ, env, clear=False):
                    if before is None:
                        os.environ.pop("KS_REPLAY_DIR", None)
                    with planted_pairs.isolated_replay_root(vault_dir) as shared:
                        self.assertEqual(shared, vault_dir.resolve() / "shared")
                        self.assertEqual(shared_dir(), shared)
                        self.assertEqual(tempfile.gettempdir(), str(shared / "tmp"))
                        with tempfile.TemporaryDirectory() as inner:
                            self.assertTrue(Path(inner).is_relative_to(shared))
                    self.assertEqual(os.environ.get("KS_REPLAY_DIR"), before)
                    self.assertEqual(tempfile.gettempdir(), system_temp)
                    self.assertFalse((shared / "tmp").exists())  # removed again when empty


# ---------------------------------------------------------------------------
# One build, read many ways
# ---------------------------------------------------------------------------


class BuildTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.env = _Env()
        cls.real_before = _tree_state(cls.env.real_root)
        cls.code, cls.out = cls.env.build()
        cls.cases = cls.env.cases_json()
        cls.pairs = cls.env.pairs()
        cls.labels = cls.env.labels()
        cls.head = cls.cases["head_commit"]
        cls.case_by_key = {planted_note_key(cls.cases["vault_id"], c["case_id"]): c for c in cls.cases["cases"]}

    @classmethod
    def tearDownClass(cls) -> None:
        cls.env.close()

    def test_exit_and_stdout_counts(self) -> None:
        self.assertEqual(self.code, 0, self.out)
        n_cases = len(self.cases["cases"])
        self.assertEqual(n_cases, 12)
        for line in (
            f"考题数: {n_cases}",
            f"成对的新章节数: {n_cases}",
            "丢掉（召回前 3 里没有指定的旧笔记）: 0",
            f"章节对总数: {len(self.pairs)}",
            f"带标签的对数: {n_cases}",
            f"pairs.jsonl sha256: {sha256_file(self.env.vault_dir / 'pairs.jsonl')}",
            f"labels.program.jsonl sha256: {sha256_file(self.env.vault_dir / 'labels.program.jsonl')}",
            "自检：违反 0 条",
        ):
            self.assertIn(line, self.out)
        per_category: dict[str, int] = {}
        for case in self.cases["cases"]:
            per_category[case["category"]] = per_category.get(case["category"], 0) + 1
        for category, count in per_category.items():
            self.assertIn(f"  {category}: {count} / {count} / 0", self.out)

    def test_pairs_have_the_replay_v2_shape(self) -> None:
        by_section: dict[tuple[str, str], list[CandidatePair]] = {}
        for pair in self.pairs:
            self.assertEqual(pair.dataset_version, DATASET_VERSION)
            self.assertEqual(pair.source, "planted")
            self.assertEqual(pair.split, "dev")
            self.assertEqual(pair.snapshot_commit, self.head)
            assert pair.new_section is not None and pair.candidate_section is not None
            case = self.case_by_key[pair.new_note.note_key]
            self.assertEqual(pair.new_note.path, case["new"]["path"])
            self.assertEqual(pair.new_note.title, case["new"]["title"])
            self.assertEqual(pair.new_note.content, case["new"]["text"].strip())
            self.assertEqual(pair.new_note.commit, "")
            self.assertEqual(pair.new_note.first_add_time, datetime.fromisoformat(case["new"]["arrived_at"]))
            self.assertLess(pair.candidate.first_add_time, pair.new_note.first_add_time)
            self.assertIn(pair.new_section.text, case["new"]["text"])
            self.assertTrue(pair.recall.channels)
            self.assertTrue(pair.materials.new_outline and pair.materials.candidate_summary)
            self.assertEqual(len(pair.materials.candidate_segments), 1)
            self.assertEqual(
                pair.pair_id,
                make_pair_id_v2(
                    pair.new_note.note_key,
                    pair.new_section.section_id,
                    pair.candidate.note_key,
                    pair.candidate_section.section_id,
                    self.head,
                ),
            )
            by_section.setdefault((pair.new_note.note_key, pair.new_section.section_id), []).append(pair)
        self.assertEqual(len(by_section), len(self.cases["cases"]))
        self.assertEqual({key for key, _ in by_section}, set(self.case_by_key))
        for group in by_section.values():
            self.assertLessEqual(len(group), 3)
            self.assertEqual([pair.recall.fused_rank for pair in group], list(range(1, len(group) + 1)))

    def test_one_program_label_per_case_on_its_old_note(self) -> None:
        head_time = datetime.fromisoformat(self.cases["head_time"])
        pair_by_id = {pair.pair_id: pair for pair in self.pairs}
        expected_label = {
            "planted.dup.keep_both": "none",
            "planted.dup.merge": "merge",
            "planted.version.replace": "supersede",
            "planted.version.keep_both": "none",
            "planted.evidence.replace": "supersede",
            "planted.evidence.parallel": "none",
        }
        self.assertEqual(len(self.labels), len(self.cases["cases"]))
        seen = set()
        for label in self.labels:
            pair = pair_by_id[label.pair_id]
            case = self.case_by_key[pair.new_note.note_key]
            seen.add(case["case_id"])
            assert pair.candidate_section is not None
            self.assertEqual(pair.candidate.path, case["old"]["path"])
            self.assertTrue(pair.candidate_section.heading_path.endswith(" > " + case["old"]["heading"]))
            self.assertEqual(label.annotator, "program")
            self.assertEqual([relation.value for relation in label.accepted or []], case["accepted"])
            self.assertEqual(label.category, case["category"])
            self.assertEqual(label.label.value, expected_label[case["category"]])
            self.assertTrue(label.sure)
            self.assertEqual(label.guideline_version, "planted-v1")
            self.assertEqual(label.tool_version, "build_planted_pairs.py")
            self.assertEqual(label.labeled_at, head_time)
        self.assertEqual(seen, {case["case_id"] for case in self.cases["cases"]})
        # cases.json order, so the labels file reads like the exam
        order = [self.case_by_key[pair_by_id[label.pair_id].new_note.note_key]["case_id"] for label in self.labels]
        self.assertEqual(order, [case["case_id"] for case in self.cases["cases"]])

    def test_hash_files_stats_and_manifest(self) -> None:
        vault_dir = self.env.vault_dir
        for name, hash_name in (("pairs.jsonl", "pairs.sha256"), ("labels.program.jsonl", "labels.sha256")):
            self.assertEqual((vault_dir / hash_name).read_text(encoding="utf-8"), f"{sha256_file(vault_dir / name)}  {name}\n")
        stats = json.loads((vault_dir / "pairs_stats.json").read_text(encoding="utf-8"))
        self.assertEqual(stats["dataset_version"], "planted-v1")
        self.assertEqual(stats["split"], "dev")
        self.assertEqual(stats["head_commit"], self.head)
        self.assertEqual(
            stats["parameters"],
            {
                "k_recall": 10,
                "k_eval": 3,
                "max_per_old_note": 2,
                "min_candidate_body_chars": 10,
                "min_new_section_body_chars": 150,
            },
        )
        self.assertEqual(
            stats["counts"],
            {"cases": 12, "new_sections": 12, "dropped_not_in_top_k": 0, "pairs": len(self.pairs), "labeled_pairs": 12},
        )
        self.assertEqual(sum(row["cases"] for row in stats["by_category"].values()), 12)
        self.assertEqual(stats["sha256"]["pairs.jsonl"], sha256_file(vault_dir / "pairs.jsonl"))
        manifests = list((vault_dir / "runs").glob("planted-pairs-*/manifest.json"))
        self.assertEqual(len(manifests), 1)
        manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
        self.assertEqual(
            {Path(path).name for path in manifest["outputs"]},
            {"pairs.jsonl", "pairs.sha256", "labels.program.jsonl", "labels.sha256", "pairs_stats.json"},
        )
        self.assertEqual(manifest["config"]["split"], "dev")
        self.assertEqual(manifest["config"]["dataset_version"], "planted-v1")
        for path in [*manifest["inputs"], *manifest["outputs"]]:
            self.assertTrue(Path(path).resolve().is_relative_to(vault_dir.resolve()), path)

    def test_index_cache_and_scratch_files_stay_in_the_vault_dir(self) -> None:
        shared = self.env.vault_dir / "shared"
        self.assertTrue((shared / "snapshot.sqlite3").is_file())
        connection = sqlite3.connect(shared / "embed_cache.sqlite3")
        try:
            rows = connection.execute("SELECT COUNT(*) FROM embedding_cache;").fetchone()[0]
        finally:
            connection.close()
        self.assertGreater(rows, 0)
        self.assertEqual([p for p in (shared / "newnote-parse").rglob("*") if p.is_file()], [])
        self.assertFalse((shared / "tmp").exists())  # the build's temp dir, removed again once empty
        self.assertEqual(_tree_state(self.env.real_root), self.real_before)
        self.assertEqual(os.environ.get("KS_REPLAY_DIR"), str(self.env.real_root))

    def test_self_check_counts_every_rule(self) -> None:
        self.assertIn("自检（每条规则的违反数）:", self.out)
        for index, rule in enumerate(CHECK_RULES, 1):
            self.assertIn(f"  {index}. {rule}: 0", self.out)


# ---------------------------------------------------------------------------
# Isolation from the real replay directory
# ---------------------------------------------------------------------------


@unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores directory permissions")
class IsolationTests(_EnvCase):
    """The real replay root is made unreadable and unwritable (mode 000) while
    the build runs, so any read, write or listing inside it would fail the
    build; afterwards every entry in it must be exactly as before."""

    def _build_with_locked(self, root: Path) -> None:
        before = _tree_state(root)
        self.env.lock(root)
        try:
            code, out = self.env.build()
        finally:
            self.env.unlock()
        self.assertEqual(code, 0, out)
        self.assertIn("自检：违反 0 条", out)
        self.assertEqual(_tree_state(root), before)
        self.assertTrue((self.env.vault_dir / "shared" / "embed_cache.sqlite3").is_file())
        self.assertTrue((self.env.vault_dir / "shared" / "snapshot.sqlite3").is_file())

    def test_replay_root_named_by_ks_replay_dir_is_never_opened(self) -> None:
        self._build_with_locked(self.env.real_root)
        self.assertEqual(os.environ.get("KS_REPLAY_DIR"), str(self.env.real_root))

    def test_default_replay_root_is_never_opened(self) -> None:
        os.environ.pop("KS_REPLAY_DIR", None)  # restored by the env's patch.dict
        with mock.patch("app.relations.paths._DEFAULT_REPLAY_ROOT", self.env.real_root):
            from app.relations.paths import shared_dir

            self.assertEqual(shared_dir(), self.env.real_root / "shared")
            self._build_with_locked(self.env.real_root)
        self.assertNotIn("KS_REPLAY_DIR", os.environ)

    def test_vault_dir_inside_the_replay_root_is_refused(self) -> None:
        inside = self.env.real_root / "planted"
        shutil.copytree(self.env.vault_dir, inside, symlinks=True)
        before = _tree_state(inside)
        code, out = self.env.build(vault_dir=inside)
        self.assertEqual(code, 1)
        self.assertIn("STOP:", out)
        self.assertIn("回放目录", out)
        self.assertEqual(_tree_state(inside), before)


# ---------------------------------------------------------------------------
# Input errors stop the build
# ---------------------------------------------------------------------------


class InputErrorTests(_EnvCase):
    def assertStopped(self, code: int, out: str, fragment: str) -> None:
        self.assertEqual(code, 1, out)
        self.assertIn("STOP:", out)
        self.assertIn(fragment, out)
        self.assertFalse((self.env.vault_dir / "pairs.jsonl").exists())
        self.assertFalse((self.env.vault_dir / "labels.program.jsonl").exists())

    def test_vault_head_moved_past_cases_json(self) -> None:
        vault = self.env.vault_dir / "vault"
        (vault / "多出来的.md").write_text("# 多出来的\n\n多出来的一篇。\n", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t.invalid", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@t.invalid")
        _git(vault, "add", "-A", env=env)
        _git(vault, "commit", "-q", "-m", "x", env=env)
        code, out = self.env.build()
        self.assertStopped(code, out, "HEAD")
        self.assertFalse((self.env.vault_dir / "shared").exists())

    def test_head_commit_in_cases_json_differs(self) -> None:
        data = self.env.cases_json()
        data["head_commit"] = "0" * 40
        self.env.write_cases_json(data)
        code, out = self.env.build()
        self.assertStopped(code, out, "head_commit")

    def test_dirty_work_tree(self) -> None:
        (self.env.vault_dir / "vault" / "没提交的.md").write_text("# 没提交的\n", encoding="utf-8")
        code, out = self.env.build()
        self.assertStopped(code, out, "工作区")

    def test_new_note_must_have_exactly_one_eligible_section(self) -> None:
        original = self.env.cases_json()
        first = original["cases"][0]
        title_line, heading_line, body = first["new"]["text"].split("\n\n", 2)
        for text, count in (
            (f"{title_line}\n\n{heading_line}\n\n太短了。\n", 0),
            # each section long enough that the parser does not fold one into the other
            (f"{title_line}\n\n{heading_line}\n\n{body}{body}\n## 补充\n\n{body}{body}", 2),
        ):
            data = json.loads(json.dumps(original))
            data["cases"][0]["new"]["text"] = text
            self.env.write_cases_json(data)
            code, out = self.env.build()
            self.assertStopped(code, out, f"{first['case_id']}: 新笔记的合格章节有 {count} 个，要恰好 1 个")


# ---------------------------------------------------------------------------
# A case whose old note is not recalled is dropped and counted
# ---------------------------------------------------------------------------


class DropTests(_EnvCase):
    def test_case_without_its_old_note_in_the_top_three_is_dropped_whole(self) -> None:
        cases = self.env.cases_json()
        target = cases["cases"][0]
        target_key = planted_note_key(cases["vault_id"], target["case_id"])
        old_title = Path(target["old"]["path"]).stem
        real_recall = planted_pairs.recall_sections

        def without_old_note(db, new_section, new_note, **kwargs):  # noqa: ANN001 - test double
            hits = real_recall(db, new_section, new_note, **kwargs)
            if new_note.note_key != target_key:
                return hits
            return [hit for hit in hits if not hit.heading_path.startswith(old_title + " > ")]

        with mock.patch.object(planted_pairs, "recall_sections", side_effect=without_old_note):
            code, out = self.env.build()
        self.assertEqual(code, 0, out)
        self.assertIn("丢掉（召回前 3 里没有指定的旧笔记）: 1", out)
        self.assertIn("成对的新章节数: 11", out)
        self.assertIn("自检：违反 0 条", out)
        pairs, labels = self.env.pairs(), self.env.labels()
        self.assertNotIn(target_key, {pair.new_note.note_key for pair in pairs})
        self.assertEqual(len(labels), 11)
        stats = json.loads((self.env.vault_dir / "pairs_stats.json").read_text(encoding="utf-8"))
        row = stats["by_category"][target["category"]]
        self.assertEqual(row["dropped"], 1)
        self.assertEqual(row["kept"] + row["dropped"], row["cases"])
        self.assertEqual(stats["counts"]["dropped_not_in_top_k"], 1)
        self.assertEqual(stats["counts"]["labeled_pairs"], 11)


# ---------------------------------------------------------------------------
# Freeze and --check
# ---------------------------------------------------------------------------


class CheckAndFreezeTests(_EnvCase):
    def test_check_rebuilds_the_same_hashes_and_catches_tampering(self) -> None:
        self.assertEqual(self.env.build()[0], 0)
        frozen = {name: (self.env.vault_dir / name).read_bytes() for name in ("pairs.jsonl", "labels.program.jsonl")}

        code, out = self.env.build("--check")
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count("哈希相同"), 2)
        self.assertNotIn("不一致", out)
        self.assertIn("自检：违反 0 条", out)
        self.assertTrue(out.rstrip().endswith("OK"))
        self.assertEqual([p.name for p in (self.env.vault_dir / "shared").iterdir() if p.name.startswith("check-")], [])

        code, out = self.env.build()  # frozen: a plain rebuild is refused and changes nothing
        self.assertEqual(code, 1)
        self.assertIn("已有冻结文件", out)
        for name, data in frozen.items():
            self.assertEqual((self.env.vault_dir / name).read_bytes(), data)

        labels = self.env.labels()
        labels[0] = labels[0].model_copy(update={"sure": False})
        (self.env.vault_dir / "labels.program.jsonl").write_text(
            "".join(label.model_dump_json() + "\n" for label in labels), encoding="utf-8"
        )
        code, out = self.env.build("--check")
        self.assertEqual(code, 1)
        self.assertIn("labels.sha256 与 labels.program.jsonl: 不一致（文件被改过）", out)
        self.assertIn(f"  3. {CHECK_RULES[2]}: 1", out)
        self.assertIn("重建的 labels.program.jsonl 与已有的: 哈希不同", out)
        self.assertIn("重建的 pairs.jsonl 与已有的: 哈希相同", out)
        self.assertIn("STOP:", out)

    def test_check_without_frozen_files_stops(self) -> None:
        code, out = self.env.build("--check")
        self.assertEqual(code, 1)
        self.assertIn("缺少", out)


# ---------------------------------------------------------------------------
# Self-check: each rule catches its own kind of break
# ---------------------------------------------------------------------------


class SelfCheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.env = _Env()
        cls.build, cls.cases = cls.env.in_memory_build()
        labeled = {label.pair_id for label in cls.build.labels}
        cls.unlabeled = next(i for i, pair in enumerate(cls.build.pairs) if pair.pair_id not in labeled)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.env.close()

    def check(self, pairs=None, labels=None, *, split: str = "dev", dropped=None) -> list[int]:  # noqa: ANN001
        return check_planted_set(
            self.build.pairs if pairs is None else pairs,
            self.build.labels if labels is None else labels,
            self.cases,
            split=split,
            head_paths=self.build.head_paths,
            dropped_by_category=self.build.dropped_by_category() if dropped is None else dropped,
            make_pair_id=make_pair_id_v2,
        )

    def with_pair(self, index: int, **update) -> list[CandidatePair]:  # noqa: ANN003
        pairs = list(self.build.pairs)
        pairs[index] = pairs[index].model_copy(update=update)
        return pairs

    def with_label(self, index: int, **update) -> list[LabelRecord]:  # noqa: ANN003
        labels = list(self.build.labels)
        labels[index] = labels[index].model_copy(update=update)
        return labels

    def test_clean_build_passes(self) -> None:
        self.assertEqual(self.check(), [0, 0, 0, 0, 0])
        self.assertEqual(len(CHECK_RULES), 5)

    def test_rule_1_version_source_sections_and_pair_id(self) -> None:
        i = self.unlabeled
        self.assertEqual(self.check(self.with_pair(i, dataset_version="replay-v2")), [1, 0, 0, 0, 0])
        self.assertEqual(self.check(self.with_pair(i, source="revision")), [1, 0, 0, 0, 0])
        self.assertEqual(self.check(self.with_pair(i, pair_id="p_000000000000")), [1, 0, 0, 0, 0])
        self.assertEqual(self.check(self.with_pair(i, candidate_section=None)), [1, 0, 0, 0, 0])
        duplicated = list(self.build.pairs) + [self.build.pairs[i]]
        self.assertEqual(self.check(duplicated)[0], 2)

    def test_rule_2_one_label_per_section_on_the_old_note(self) -> None:
        pair_by_id = {pair.pair_id: pair for pair in self.build.pairs}
        for index, label in enumerate(self.build.labels):
            labeled = pair_by_id[label.pair_id]
            sibling = next(
                (
                    pair
                    for pair in self.build.pairs
                    if pair.new_note.note_key == labeled.new_note.note_key and pair.candidate.path != labeled.candidate.path
                ),
                None,
            )
            if sibling is not None:
                break
        else:
            self.fail("no new section with a second candidate")
        self.assertEqual(self.check(labels=self.with_label(index, pair_id=sibling.pair_id)), [0, 1, 0, 0, 0])
        self.assertEqual(self.check(labels=self.build.labels[1:]), [0, 1, 1, 0, 0])
        orphan = self.with_label(0, pair_id="p_ffffffffffff")
        self.assertEqual(self.check(labels=orphan)[1], 2)  # the orphan label + its section left unlabeled

    def test_rule_3_label_content_and_category_counts(self) -> None:
        none_index = next(i for i, label in enumerate(self.build.labels) if label.accepted == [Relation.LINK, Relation.NONE])
        swapped = self.with_label(none_index, accepted=[Relation.NONE, Relation.LINK])
        self.assertEqual(self.check(labels=swapped), [0, 0, 1, 0, 0])
        self.assertEqual(self.check(labels=self.with_label(0, sure=False)), [0, 0, 1, 0, 0])
        self.assertEqual(self.check(labels=self.with_label(0, guideline_version="x")), [0, 0, 1, 0, 0])
        later = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(self.check(labels=self.with_label(0, labeled_at=later)), [0, 0, 1, 0, 0])
        dropped = self.build.dropped_by_category()
        first_category = next(iter(dropped))
        dropped[first_category] += 1
        self.assertEqual(self.check(dropped=dropped), [0, 0, 1, 0, 0])

    def test_rule_4_candidate_is_not_the_new_note_and_is_at_head(self) -> None:
        i = self.unlabeled
        pair = self.build.pairs[i]
        itself = pair.candidate.model_copy(update={"path": pair.new_note.path})
        self.assertEqual(self.check(self.with_pair(i, candidate=itself)), [0, 0, 0, 1, 0])
        missing = pair.candidate.model_copy(update={"path": "别处/不在库里.md"})
        self.assertEqual(self.check(self.with_pair(i, candidate=missing)), [0, 0, 0, 1, 0])

    def test_rule_5_split_is_the_command_lines(self) -> None:
        self.assertEqual(self.check(split="test"), [0, 0, 0, 0, len(self.build.pairs)])

    def test_input_errors_are_planted_pairs_errors(self) -> None:
        self.assertTrue(issubclass(PlantedPairsError, ValueError))
        with self.assertRaises(PlantedPairsError):
            planted_pairs.parse_cases({"vault_id": "x", "head_commit": "y", "head_time": "2025-01-01T00:00:00+08:00"})
        data = self.env.cases_json()
        data["cases"].append(data["cases"][0])
        with self.assertRaises(PlantedPairsError):
            planted_pairs.parse_cases(data)


if __name__ == "__main__":
    unittest.main()
