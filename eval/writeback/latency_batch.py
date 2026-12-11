"""E0 批量延迟运行：同一批笔记一篇一篇走正式的分析任务，结果落在任务表里，供用量报表读。

    # 1. 一份固定的库副本（每个 .md 的修改时间设成它第一次入库的时间）
    backend/.venv/bin/python eval/writeback/latency_batch.py prepare-vault \\
        --source <库的 git 仓库> --commit <提交> --dest <目录>
    # 2. 挑一批笔记（回放里的合格新笔记，库副本里还在、至少有一个合格章节）
    backend/.venv/bin/python eval/writeback/latency_batch.py pick \\
        --source <库的 git 仓库> --vault <库副本> --config <回放配置> [--n 110] [--seed 20261210] --out <名单文件>
    # 3. 一篇一篇走分析任务（对话和向量的配置从环境变量来）
    set -a; source backend/.env; set +a
    backend/.venv/bin/python eval/writeback/latency_batch.py run \\
        --vault <库副本> --notes <名单文件> --out <运行目录> --config <回放配置> \\
        [--seed-embed-cache <已有的向量缓存>] [--limit K] [--label 文字] [--guide <guide.json>]
    # 4. 报表
    backend/.venv/bin/python eval/writeback/usage_report.py --db <运行目录>/product.sqlite3
    # 5. （可选）把跑完的运行目录复制一份，在副本里把名单前 K 篇已完成的笔记原样再提交一遍
    backend/.venv/bin/python eval/writeback/latency_batch.py rerun \\
        --from <跑完的运行目录> --out <新目录> --vault <库副本> --notes <名单文件> --config <回放配置> [--first 20]

规则照 E0 卡“任务方案”第 3 节。几处要先知道的：

- 只打印计数、耗时、哈希和输出文件的位置；不打印笔记的路径、标题、正文和文件夹名（排除目录名也不打印）。
- `prepare-vault`：线上给模型看的“入库时间”取文件的创建时间，Linux 没有时退回修改时间
  （`analyze.first_add_time_of`）；刚克隆出来的库所有文件的修改时间都是克隆那一刻，所以按谱系
  （`timeline.build_lineage(源仓库)` + `snapshot.path_index_at(谱系, 该提交的时间)`）把每个 `.md` 的修改时间
  设成它第一次入库的时间。对不上谱系的文件不动、计数。
- `pick`：候选 = 回放的合格新笔记（`build_hard_set.eligible_new_notes`，窗口和正文字数是 `build_pool.py` 的默认值），
  再要求在库副本里还在（按库副本提交那一刻的路径）、过得了线上的入口检查（`analyze.check_note_path`，排除目录
  = 回放配置的 `exclude_dirs` + 库里点开头的目录，同 `analyze.live_exclude_dirs`）、按线上的规则至少有一个合格章节
  （输入的造法照 `analyze._Run._recall` 的前几行）。候选按路径排序后 `random.Random(seed).sample` 抽，不够就全取；
  名单一行一个库内相对路径，顺序就是抽出来的顺序（也是运行的顺序）。
- `run`：运行目录里是 `product.sqlite3`（产品库，任务表在这）、`live/`（线上数据目录）、`manifest.json`、
  `run_state.json`。先同步一次索引（预热，向量调用记到 `live/runs/_warmup/ledger.jsonl`），再用正式的
  `AnalysisJobRunner` 一篇一篇提交、等它结束再提交下一篇（任务耗时里没有排队）。可以接着跑：已经 `done` 的笔记跳过，
  上次留下的排队中、执行中的任务先标成中断再重新提交；名单的哈希、库副本的提交号、代码版本和 `run_state.json`
  里记的不一样时拒绝。连续 3 个任务以 `chat_unavailable` / `embedding_unavailable` 失败时停下（退出码 2）。

卡里没写、这里补定的：
- `prepare-vault` 先在源仓库里确认 `--commit` 是一个提交，再克隆（`git clone --no-checkout`）、检出；中途失败时删掉
  这次新建的 `--dest`。
- `pick` 一个候选都没有时不写名单，退出码 1；`--out` 已存在时覆盖（名单变了，用它的运行目录会因为哈希不同拒绝接着跑）。
  读不出来的笔记（不是 UTF-8 等）不算候选、单独计数。合格章节数的统计是抽中的那些笔记的。
- `run` 的运行目录不是空的、又没有 `run_state.json` 时拒绝（防止指错目录写进别的库）。预热失败时不提交任何任务：
  向量服务不可用退出码 2，别的原因退出码 1。停下时也写 `manifest.json` 和汇总（`config.stopped` 记原因短名），
  最后一行照样是 `done UTC ...`。`manifest.json` 每次运行都重写（`config.resumed` 记是不是接着跑的）。

- `run --guide <guide.json>`：新建运行目录时把这份规范装成这次运行的生效规范（`live/guide/guide.json` 和同目录的
  `guide.md`，线上分析从那里读，等价于 `approve` 写的）；读不了或 `validate_guide` 不过就拒绝（退出码 2、不建运行目录）。
  文件的 sha256 记进 `run_state.json` 的 `guide_sha256` 和清单 `config.guide_sha256`；接着跑时要对得上。不带时这个键是
  null；旧的 `run_state.json` 没有这个键按“没带规范”。接着跑时 `--guide` 只用来核对，不再写进运行目录。
  开跑打印一行：规则几条、sha256 前 12 位（不打印规则内容）。
- `rerun`：`--out` 必须不存在；先按 `run` 的规则核对 `--from` 的 `run_state.json`（名单哈希、库副本提交号、代码版本），
  再把 `--from` 整个复制到 `--out`，之后只动副本。取名单前 `--first` 篇（默认 20）里已经 done 的，一篇一篇原样再提交
  （不预热、不改笔记、不清缓存）。每篇一行：状态、耗时、真发出去的对话调用数（`usage.chat_calls`）、命中缓存数
  （`counts.chat_cache_hits`，没有按 0）、新增待审条目（`counts.items_pending`，没有按 0）；最后汇总和 `done UTC ...`；
  清单写 `--out/rerun_manifest.json`。

卡里没写、这里补定的（E0c）：
- `--guide` 的 sha256 是文件原字节的哈希；装进去的 `guide.json` 是 `validate_guide` 后重新序列化的（内容一致）。
- 接着跑时规范哈希不一致也走“运行目录里记的…和这次的不一样”的拒绝；旧运行目录加 `--guide` 也算不一样。
- `rerun` 同 `run` 要求对话和向量的环境变量已配置（分析会用），缺了在复制前拒绝；`--from` 没有 `run_state.json` 拒绝；
  `--first` 至少是 1；前 `--first` 篇里一篇都没完成就拒绝（不建 `--out`）。`--from` 里残留的排队中任务不动。
  再跑的某篇失败照记、继续（不做连续失败停下）；退出码 0，拒绝 2。
- 费用合计只加有费用记录的任务；没有的数个数写在后面。

退出码：0 跑完（有失败的任务也是 0）；1 预热失败、`pick` 没有候选；2 拒绝运行、连续失败停下。
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import lru_cache
import importlib.util
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import time
from types import ModuleType
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import get_settings  # noqa: E402
from app.contracts.writeback import AnalysisJob, AnalysisJobStatus  # noqa: E402
from app.indexing.store import connect_sqlite  # noqa: E402
from app.relations.candidates import parse_new_note_stable  # noqa: E402
from app.relations.guide.live import active_guide_path, guide_dir, load_active_guide  # noqa: E402
from app.relations.guide.schema import render_guide, validate_guide  # noqa: E402
from app.relations.ledger import Ledger  # noqa: E402
from app.relations.live_inputs import eligible_sections, note_version_from_raw  # noqa: E402
from app.relations.llm import load_chat_config  # noqa: E402
from app.relations.manifest import finish_manifest, new_run_id, sha256_file, start_manifest  # noqa: E402
from app.relations.snapshot import (  # noqa: E402
    CachedEmbedder,
    EmbedCache,
    EmbeddingConfig,
    checkout,
    commit_time_of,
    load_embedding_config,
    path_index_at,
    sync_index,
)
from app.relations.timeline import build_lineage  # noqa: E402
from app.writeback.analyze import (  # noqa: E402
    DEFAULT_MAX_SECTIONS_PER_NOTE,
    EMBED_CACHE_FILENAME,
    ENV_EXCLUDE_DIRS,
    FAIL_CHAT_UNAVAILABLE,
    FAIL_EMBEDDING_UNAVAILABLE,
    INDEX_DB_FILENAME,
    LEDGER_FILENAME,
    RUNS_DIRNAME,
    AnalyzeRejected,
    _parse_root,
    check_note_path,
    first_add_time_of,
    live_exclude_dirs,
    load_default_prices,
    usage_from_ledger,
)
from app.writeback.fingerprint import read_note_text  # noqa: E402
from app.writeback.jobs import AnalysisJobRunner, AnalyzeFn, git_code_version, ledger_path  # noqa: E402

DEFAULT_N = 110
DEFAULT_SEED = 20261210
DEFAULT_POLL_SECONDS = 0.5
PRODUCT_DB_FILENAME = "product.sqlite3"
LIVE_DIRNAME = "live"
MANIFEST_FILENAME = "manifest.json"
STATE_FILENAME = "run_state.json"
# 预热（不属于任何任务）的账本：`live/runs/_warmup/ledger.jsonl`。任务号是 `job_` 开头的，不会撞上。
WARMUP_RUN_ID = "_warmup"
# 连续这么多个任务因为这几种原因失败就停下：模型服务或余额的问题，接着跑只会白跑。
STOP_AFTER_CONSECUTIVE = 3
STOP_CODES = frozenset({FAIL_CHAT_UNAVAILABLE, FAIL_EMBEDDING_UNAVAILABLE})
STATE_LABELS = {
    "notes_sha256": "名单文件的哈希",
    "vault_commit": "库副本的提交号",
    "code_version": "代码版本",
    "guide_sha256": "规范的哈希",
}
RERUN_MANIFEST_FILENAME = "rerun_manifest.json"
DEFAULT_RERUN_FIRST = 20
_STOP_TIMEOUT_SECONDS = 5.0

_CONFIG_HINTS = {
    "chat": "对话模型没有配置：设 KS_RELATION_BASE_URL / KS_RELATION_MODEL（或 KS_CLOUD_*）",
    "embedding": "向量模型没有配置：设 KS_RELATION_EMBED_BASE_URL / KS_RELATION_EMBED_MODEL",
}


class BatchRefused(Exception):
    """拒绝运行。消息里只有原因和输出文件的位置，没有笔记路径。"""


# ---------------------------------------------------------------- 小工具


@lru_cache(maxsize=None)
def _sibling(relative_path: str, module_name: str) -> ModuleType:
    """按文件路径加载 `eval/` 下的另一个脚本（它们不是包），和 `build_hard_set._load_sibling` 一样。"""
    path = ROOT_DIR / "eval" / relative_path
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module  # dataclass 要在 sys.modules 里找得到它的模块
    spec.loader.exec_module(module)
    return module


def _build_pool() -> ModuleType:
    return _sibling("relations/build_pool.py", "latency_batch_build_pool")


def _build_hard_set() -> ModuleType:
    return _sibling("relations/build_hard_set.py", "latency_batch_build_hard_set")


def _usage_report() -> ModuleType:
    return _sibling("writeback/usage_report.py", "latency_batch_usage_report")


def load_exclude_dirs(config_path: Path) -> list[str]:
    """回放配置的 `exclude_dirs`（`build_pool._load_exclude_dirs`）。"""
    return _build_pool()._load_exclude_dirs(Path(config_path))


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    """跑一条 git 命令，不检查退出码（调用方看）。git 的输出可能带文件名，不往外打印。"""
    return subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8", check=False)


def vault_head(vault: Path) -> str | None:
    """库副本的提交号（完整的）。`vault` 自己是 git 仓库的顶层时才有，不往上找别的仓库（同 `jobs.git_code_version`）。"""
    try:
        completed = subprocess.run(
            ["git", "-C", str(vault), "rev-parse", "--show-toplevel", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    if completed.returncode != 0 or len(lines) != 2:
        return None
    toplevel, head = lines
    try:
        if Path(toplevel).resolve() != Path(vault).resolve():
            return None
    except OSError:
        return None
    return head


def _utc_now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _seconds(value: float) -> str:
    return f"{value:.1f} 秒"


def _tally(counter: Mapping[str, int]) -> str:
    return "、".join(f"{key} ×{count}" for key, count in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0])))


@contextmanager
def _env_set(name: str, value: str) -> Iterator[None]:
    """这次运行期间设一个环境变量，结束后还原（分析函数从 `os.environ` 读配置）。"""
    previous = os.environ.get(name)
    os.environ[name] = value
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = previous


# ---------------------------------------------------------------- prepare-vault


@dataclass(frozen=True)
class PreparedVault:
    commit: str
    markdown_files: int
    timed: int
    unmatched: int


def prepare_vault(source: Path, commit: str, dest: Path) -> PreparedVault:
    """克隆 `source` 到 `dest`、检出 `commit`，再把每个 `.md` 的修改时间设成它第一次入库的时间。"""
    source = Path(source).expanduser().resolve()
    dest = Path(dest).expanduser()
    if dest.exists():
        raise BatchRefused(f"--dest 已经存在，不覆盖：{dest}")
    resolved = _git("-C", str(source), "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}")
    if resolved.returncode != 0:
        raise BatchRefused("--source 不是 git 仓库，或者 --commit 在里面找不到")
    full_commit = resolved.stdout.strip()
    try:
        cloned = _git("clone", "-q", "--no-checkout", str(source), str(dest))
        if cloned.returncode != 0:
            raise BatchRefused(f"git clone 失败（退出码 {cloned.returncode}）")
        checkout(dest, full_commit)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)  # 只删这次新建的（开头确认过它原来不存在）
        raise
    dest = dest.resolve()

    lineages = build_lineage(source)
    path_index = path_index_at(lineages, commit_time_of(source, full_commit))
    markdown = timed = unmatched = 0
    for path in sorted(dest.rglob("*.md")):
        relative = path.relative_to(dest)
        if relative.parts[0] == ".git" or not path.is_file():
            continue
        markdown += 1
        note_key = path_index.get(relative.as_posix())
        if note_key is None:
            unmatched += 1
            continue
        moment = lineages[note_key].first_add_time.timestamp()
        os.utime(path, (moment, moment))
        timed += 1
    return PreparedVault(commit=full_commit, markdown_files=markdown, timed=timed, unmatched=unmatched)


def cmd_prepare_vault(args: argparse.Namespace) -> int:
    result = prepare_vault(args.source, args.commit, args.dest)
    print(f"库副本：{Path(args.dest).expanduser().resolve()}")
    print(f"库副本的提交号：{result.commit}")
    print(
        f".md 文件 {result.markdown_files} 个：修改时间设成首次入库时间的 {result.timed} 个，"
        f"对不上谱系、没动的 {result.unmatched} 个"
    )
    return 0


# ---------------------------------------------------------------- pick


@dataclass(frozen=True)
class PickResult:
    eligible: int
    skipped: dict[str, int]
    candidates: int
    picked: list[str]
    picked_sections: list[int]
    vault_commit: str


def eligible_section_count(vault: Path, note_path: str) -> int:
    """按线上的规则数一篇笔记的合格章节（不封顶），输入的造法照 `analyze._Run._recall` 的前几行。
    调用方要先用 `analyze._parse_root` 把解析新笔记的临时目录指开（不然落在回放目录里）。"""
    resolved = vault / note_path
    raw_text = read_note_text(resolved)
    new_note = note_version_from_raw(
        note_key=note_path, path=note_path, commit="", first_add_time=first_add_time_of(resolved.stat()),
        raw_text=raw_text,
    )
    return len(eligible_sections(parse_new_note_stable(new_note).sections_v2))


def pick_notes(source: Path, vault: Path, config: Path, *, n: int, seed: int) -> PickResult:
    source = Path(source).expanduser().resolve()
    vault = Path(vault).expanduser().resolve()
    if not vault.is_dir():
        raise BatchRefused("--vault 不是目录")
    if not Path(config).expanduser().is_file():
        raise BatchRefused("--config 不是文件")
    commit = vault_head(vault)
    if commit is None:
        raise BatchRefused("--vault 不是 git 仓库（先用 prepare-vault 准备）")
    exclude_dirs = load_exclude_dirs(Path(config).expanduser())
    lineages = build_lineage(source)
    eligible = _build_hard_set().eligible_new_notes(lineages, source, exclude_dirs=exclude_dirs)

    path_by_key = {key: path for path, key in path_index_at(lineages, commit_time_of(vault, commit)).items()}
    live_excluded = live_exclude_dirs(vault, {ENV_EXCLUDE_DIRS: ",".join(exclude_dirs)})
    skipped: Counter[str] = Counter()
    candidates: list[tuple[str, int]] = []
    with tempfile.TemporaryDirectory() as parse_dir, _parse_root(Path(parse_dir)):
        for item in eligible:
            path = path_by_key.get(item.lineage.note_key)
            if path is None:
                skipped["不在库副本里"] += 1
                continue
            try:
                check_note_path(path, vault_dir=vault, exclude_dirs=live_excluded)
            except AnalyzeRejected as exc:
                skipped[f"入口检查不过（{exc.reason}）"] += 1
                continue
            try:
                sections = eligible_section_count(vault, path)
            except (OSError, ValueError):
                skipped["读不出来"] += 1
                continue
            if sections == 0:
                skipped["没有合格章节"] += 1
                continue
            candidates.append((path, sections))

    candidates.sort(key=lambda candidate: candidate[0])
    picked = random.Random(seed).sample(candidates, min(n, len(candidates)))
    return PickResult(
        eligible=len(eligible),
        skipped=dict(skipped),
        candidates=len(candidates),
        picked=[path for path, _sections in picked],
        picked_sections=[min(sections, DEFAULT_MAX_SECTIONS_PER_NOTE) for _path, sections in picked],
        vault_commit=commit,
    )


def cmd_pick(args: argparse.Namespace) -> int:
    if args.n < 1:
        raise BatchRefused("--n 至少是 1")
    result = pick_notes(args.source, args.vault, args.config, n=args.n, seed=args.seed)
    skipped = f"；去掉的：{_tally(result.skipped)}" if result.skipped else ""
    print(f"回放的合格新笔记 {result.eligible} 篇{skipped}")
    print(f"候选 {result.candidates} 篇；抽了 {len(result.picked)} 篇（种子 {args.seed}）")
    if not result.picked:
        print("没有候选，没有写名单。")
        return 1
    out = Path(args.out).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(f"{path}\n" for path in result.picked), encoding="utf-8")
    nearest_rank = _usage_report().nearest_rank
    sections = sorted(result.picked_sections)
    print(
        f"抽中的笔记每篇合格章节数（封顶 {DEFAULT_MAX_SECTIONS_PER_NOTE}）：中位数 {nearest_rank(sections, 50)}，"
        f"第 90 百分位 {nearest_rank(sections, 90)}，最大 {sections[-1]}（分位数取最近秩）"
    )
    print(f"库副本的提交号：{result.vault_commit}")
    print(f"名单：{out.resolve()}")
    print(f"名单 sha256：{sha256_file(out)}")
    return 0


# ---------------------------------------------------------------- run


@dataclass(frozen=True)
class WarmUp:
    notes: int
    embedded: int
    cached: int
    seconds: float
    embedding_calls: int
    cost: float
    unpriced_calls: int


def warmup_ledger(live_dir: Path) -> Ledger:
    return Ledger(live_dir / RUNS_DIRNAME / WARMUP_RUN_ID / LEDGER_FILENAME)


def warm_up(*, vault: Path, live_dir: Path, embed_config: EmbeddingConfig, prices: Mapping[str, Any]) -> WarmUp:
    """开跑前同步一次索引，参数照 `analyze._Run._index`；向量调用记到 `live/runs/_warmup/ledger.jsonl`
    （接着跑时往后追加，用量只算这次追加的行）。"""
    started = time.monotonic()
    ledger = warmup_ledger(live_dir)
    before = len(ledger.records())
    cache = EmbedCache(live_dir / EMBED_CACHE_FILENAME)
    try:
        embedder = CachedEmbedder(embed_config, cache, ledger, WARMUP_RUN_ID)
        stats = sync_index(
            live_dir / INDEX_DB_FILENAME, vault, exclude_dirs=live_exclude_dirs(vault, os.environ), embedder=embedder
        )
    finally:
        cache.close()
    usage = usage_from_ledger(ledger.records()[before:], prices=prices).total
    return WarmUp(
        notes=stats.scanned_notes,
        embedded=stats.embedded_segment_count,
        cached=stats.cached_segment_count,
        seconds=time.monotonic() - started,
        embedding_calls=usage.calls,
        cost=usage.cost,
        unpriced_calls=usage.unpriced_calls,
    )


def _warm_up_failure(live_dir: Path, rows_before: int) -> str:
    """预热失败的原因短名：这次追加的最后一行向量账本是失败的就是 `embedding_unavailable`
    （同 `analyze._Run._failure_reason`），否则为空。"""
    records = warmup_ledger(live_dir).records()[rows_before:]
    if records and records[-1].status == "failed":
        return FAIL_EMBEDDING_UNAVAILABLE
    return ""


def _done_note_paths(db_path: Path) -> set[str]:
    connection = connect_sqlite(db_path)
    try:
        rows = connection.execute(
            "SELECT DISTINCT note_path FROM analysis_job WHERE status = ?;", (AnalysisJobStatus.DONE.value,)
        ).fetchall()
    finally:
        connection.close()
    return {row[0] for row in rows}


def _wait_for(runner: AnalysisJobRunner, job_id: str, poll_seconds: float) -> AnalysisJob:
    while True:
        job = runner.get(job_id)
        if job is not None and job.status in (AnalysisJobStatus.DONE, AnalysisJobStatus.FAILED):
            return job
        time.sleep(poll_seconds)


def _read_state(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BatchRefused(f"读不了 {path}（{type(exc).__name__}）") from exc
    return value if isinstance(value, dict) else {}


@dataclass
class _Tally:
    """这次运行提交的任务的合计：次数和费用取任务表（和报表一样），对话失败的次数从各任务的账本数。"""

    submitted: int = 0
    done: int = 0
    failed: Counter[str] = field(default_factory=Counter)
    chat_calls: int = 0
    chat_failed: int = 0
    embedding_calls: int = 0
    cost: float = 0.0
    currency: str | None = None
    unpriced_calls: int = 0
    jobs_without_cost: int = 0

    def add(self, job: AnalysisJob, chat_failed: int) -> None:
        self.submitted += 1
        if job.status == AnalysisJobStatus.DONE:
            self.done += 1
        else:
            self.failed[job.error_code or "unknown"] += 1
        self.chat_calls += job.usage.chat_calls
        self.chat_failed += chat_failed
        self.embedding_calls += job.usage.embedding_calls
        self.unpriced_calls += job.usage.unpriced_calls
        if job.usage.cost is None:
            self.jobs_without_cost += 1
        else:
            self.cost += job.usage.cost
        self.currency = self.currency or job.usage.cost_currency


def _install_guide(live_dir: Path, guide: dict[str, Any]) -> None:
    """把规范装成生效的规范：写法同 `guide.live.approve_rules`（`guide.json` 加同目录的 `guide.md`）。"""
    guide_dir(live_dir).mkdir(parents=True, exist_ok=True)
    active = active_guide_path(live_dir)
    active.with_suffix(".md").write_text(render_guide(guide), encoding="utf-8")
    active.write_text(json.dumps(guide, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if load_active_guide(live_dir) != guide:
        raise RuntimeError("装进去的规范读出来和原文件不一致")


def run_batch(
    args: argparse.Namespace,
    *,
    argv: list[str],
    analyze: AnalyzeFn | None = None,
    code_version: Callable[[], str | None] | None = None,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
) -> int:
    started = time.monotonic()
    code_version_fn = code_version if code_version is not None else git_code_version

    # ---- 检查（不写任何东西）
    vault = Path(args.vault).expanduser().resolve()
    notes_file = Path(args.notes).expanduser().resolve()
    config_path = Path(args.config).expanduser().resolve()
    out_dir = Path(args.out).expanduser().resolve()
    seed_cache = Path(args.seed_embed_cache).expanduser().resolve() if args.seed_embed_cache else None
    if not vault.is_dir():
        raise BatchRefused("--vault 不是目录")
    if not notes_file.is_file():
        raise BatchRefused("--notes 不是文件")
    if not config_path.is_file():
        raise BatchRefused("--config 不是文件")
    if seed_cache is not None and not seed_cache.is_file():
        raise BatchRefused("--seed-embed-cache 不是文件")
    if args.limit is not None and args.limit < 1:
        raise BatchRefused("--limit 至少是 1")
    chat_config = load_chat_config(os.environ)
    if not (chat_config.base_url and chat_config.model):
        raise BatchRefused(f"{_CONFIG_HINTS['chat']}；先 `set -a; source backend/.env; set +a` 再运行")
    embed_config = load_embedding_config(os.environ)
    if not (embed_config.base_url and embed_config.model):
        raise BatchRefused(f"{_CONFIG_HINTS['embedding']}；先 `set -a; source backend/.env; set +a` 再运行")
    exclude_dirs = load_exclude_dirs(config_path)
    notes = [line for line in notes_file.read_text(encoding="utf-8").splitlines() if line]
    if not notes:
        raise BatchRefused("名单是空的")
    selected = notes[: args.limit] if args.limit is not None else notes
    vault_commit = vault_head(vault)
    if vault_commit is None:
        raise BatchRefused("--vault 不是 git 仓库（先用 prepare-vault 准备）")
    guide: dict[str, Any] | None = None
    guide_sha: str | None = None
    if args.guide is not None:
        guide_file = Path(args.guide).expanduser().resolve()
        if not guide_file.is_file():
            raise BatchRefused("--guide 不是文件")
        try:
            guide = validate_guide(json.loads(guide_file.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:  # JSON 解析错误也是 ValueError；只报异常类名
            raise BatchRefused(f"--guide 读不了或不是合格的规范（{type(exc).__name__}）") from exc
        guide_sha = sha256_file(guide_file)
    state = {
        "notes_sha256": sha256_file(notes_file),
        "vault_commit": vault_commit,
        "code_version": code_version_fn(),
        "guide_sha256": guide_sha,
    }

    # ---- 运行目录：第一次运行记下三样，接着跑时三样都要对得上
    state_path = out_dir / STATE_FILENAME
    resumed = state_path.exists()
    if resumed:
        recorded = _read_state(state_path)
        different = [label for key, label in STATE_LABELS.items() if recorded.get(key) != state[key]]
        if different:
            raise BatchRefused(
                f"运行目录里记的{'、'.join(different)}和这次的不一样，不能接着跑；换一个新的运行目录：{out_dir}"
            )
    else:
        if out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir())):
            raise BatchRefused(f"运行目录不是空的、也没有 {STATE_FILENAME}，不往里写：{out_dir}")
        out_dir.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if guide is not None:
            _install_guide(out_dir / LIVE_DIRNAME, guide)

    live_dir = out_dir / LIVE_DIRNAME
    product_db = out_dir / PRODUCT_DB_FILENAME
    manifest_path = out_dir / MANIFEST_FILENAME
    seeded = False
    if seed_cache is not None and not (live_dir / EMBED_CACHE_FILENAME).exists():
        live_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(seed_cache, live_dir / EMBED_CACHE_FILENAME)
        seeded = True
    settings = replace(get_settings(), vault_dir=vault, relation_live_dir=live_dir, index_db_path=product_db)
    prices = load_default_prices()

    print(f"运行目录：{out_dir}（{'接着上次跑' if resumed else '新建'}）", flush=True)
    print(f"库副本的提交号：{vault_commit}；名单 sha256：{state['notes_sha256']}", flush=True)
    if seeded:
        print("向量缓存：从 --seed-embed-cache 复制了一份", flush=True)
    if guide is not None and guide_sha is not None:
        print(f"规范：带了，规则 {len(guide['rules'])} 条，sha256 {guide_sha[:12]}", flush=True)
    else:
        print("规范：没带", flush=True)

    with _env_set(ENV_EXCLUDE_DIRS, ",".join(exclude_dirs)):
        manifest = start_manifest(
            new_run_id("latency"),
            argv,
            inputs=[notes_file, config_path],
            config={
                "vault_commit": vault_commit,
                "label": args.label,
                "notes_in_list": len(notes),
                "notes_this_run": len(selected),
                "limit": args.limit,
                "chat_model": chat_config.model,
                "embed_model": embed_config.model,
                "code_version": state["code_version"],
                "resumed": resumed,
                "seeded_embed_cache": seeded,
                "guide_sha256": guide_sha,
            },
        )

        # ---- 预热：同步一次索引，不属于任何任务
        warmup_rows_before = len(warmup_ledger(live_dir).records())
        try:
            warm = warm_up(vault=vault, live_dir=live_dir, embed_config=embed_config, prices=prices)
        except Exception as exc:  # noqa: BLE001 - 只报原因短名或异常类名，不报消息（可能带原文）
            reason = _warm_up_failure(live_dir, warmup_rows_before)
            print(f"预热（同步索引）失败：{reason or type(exc).__name__}；没有提交任何任务", file=sys.stderr)
            return 2 if reason else 1
        print(
            f"预热（同步索引，不属于任何任务）：笔记 {warm.notes} 篇，新算向量的段落 {warm.embedded} 个，"
            f"命中缓存的段落 {warm.cached} 个，向量调用 {warm.embedding_calls} 次，用时 {_seconds(warm.seconds)}",
            flush=True,
        )

        # ---- 一篇一篇走正式的分析任务
        runner = AnalysisJobRunner(settings=settings, analyze=analyze, code_version=code_version_fn)
        tally = _Tally()
        stopped: str | None = None
        try:
            interrupted = runner.mark_interrupted()
            done_before = _done_note_paths(product_db)
            todo = [(index, note) for index, note in enumerate(selected, start=1) if note not in done_before]
            print(
                f"名单 {len(notes)} 篇，这次跑前 {len(selected)} 篇：已经完成、跳过 {len(selected) - len(todo)} 篇，"
                f"要提交 {len(todo)} 篇；上次留下、标成中断的任务 {len(interrupted)} 个",
                flush=True,
            )
            width = len(str(len(selected)))
            consecutive = 0
            for index, note in todo:
                job = _wait_for(runner, runner.submit(note).job_id, poll_seconds)
                records = Ledger(ledger_path(settings, job.job_id)).records()
                chat_failed = sum(1 for record in records if record.kind == "chat" and record.status == "failed")
                tally.add(job, chat_failed)
                seconds = (job.finished_at - job.requested_at).total_seconds() if job.finished_at else 0.0
                status = job.status.value if job.status == AnalysisJobStatus.DONE else f"failed {job.error_code}"
                print(
                    f"[{index:>{width}}/{len(selected)}] {status} {_seconds(seconds)}；"
                    f"对话 {job.usage.chat_calls} 次（失败 {chat_failed}），向量 {job.usage.embedding_calls} 次",
                    flush=True,
                )
                failed_for_service = job.status == AnalysisJobStatus.FAILED and job.error_code in STOP_CODES
                consecutive = consecutive + 1 if failed_for_service else 0
                if consecutive >= STOP_AFTER_CONSECUTIVE:
                    stopped = job.error_code
                    break
        finally:
            runner.stop(timeout=_STOP_TIMEOUT_SECONDS)

        done_total = len(_done_note_paths(product_db) & set(notes))
        manifest = manifest.model_copy(update={"config": {**manifest.config, "stopped": stopped}})
        finish_manifest(manifest, outputs=[product_db], write_to=manifest_path)

    if stopped is not None:
        print(
            f"停下：连续 {STOP_AFTER_CONSECUTIVE} 个任务以 {stopped} 失败（模型服务或余额的问题，接着跑只会白跑）",
            flush=True,
        )
    cost = tally.cost + warm.cost
    currency = tally.currency or (prices.get("currency") if isinstance(prices.get("currency"), str) else None)
    cost_notes = []
    if tally.unpriced_calls or warm.unpriced_calls:
        cost_notes.append(f"没有价格的调用 {tally.unpriced_calls + warm.unpriced_calls} 次，未计入")
    if tally.jobs_without_cost:
        cost_notes.append(f"{tally.jobs_without_cost} 个任务没有费用记录")
    failed = sum(tally.failed.values())
    failed_text = f"（{_tally(tally.failed)}）" if tally.failed else ""
    print("汇总：")
    print(f"  本次提交 {tally.submitted} 篇：完成 {tally.done}，失败 {failed}{failed_text}")
    print(f"  运行目录累计完成 {done_total} 篇（名单 {len(notes)} 篇）")
    print(f"  总用时 {_seconds(time.monotonic() - started)}（其中预热 {_seconds(warm.seconds)}）")
    print(
        f"  对话调用 {tally.chat_calls} 次，失败 {tally.chat_failed} 次；"
        f"向量调用 {tally.embedding_calls} 次（另有预热 {warm.embedding_calls} 次）"
    )
    print(
        f"  费用合计 {cost:.6f}{f' {currency}' if currency else ''}（本次的任务 + 预热）"
        + (f"；{'；'.join(cost_notes)}" if cost_notes else "")
    )
    print(f"  产品库：{product_db}")
    print(f"  清单：{manifest_path}")
    print(f"done UTC {_utc_now_text()}", flush=True)
    return 2 if stopped is not None else 0


# ---------------------------------------------------------------- rerun


def rerun_batch(
    args: argparse.Namespace,
    *,
    argv: list[str],
    analyze: AnalyzeFn | None = None,
    code_version: Callable[[], str | None] | None = None,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
) -> int:
    started = time.monotonic()
    code_version_fn = code_version if code_version is not None else git_code_version
    source_dir = Path(args.source_run).expanduser().resolve()
    out_dir = Path(args.out).expanduser().resolve()
    vault = Path(args.vault).expanduser().resolve()
    notes_file = Path(args.notes).expanduser().resolve()
    config_path = Path(args.config).expanduser().resolve()

    # ---- 检查（不写任何东西）
    if out_dir.exists():
        raise BatchRefused(f"--out 已经存在，不覆盖：{out_dir}")
    if not (source_dir / STATE_FILENAME).is_file():
        raise BatchRefused(f"--from 不是跑过的运行目录（没有 {STATE_FILENAME}）")
    if not vault.is_dir():
        raise BatchRefused("--vault 不是目录")
    if not notes_file.is_file():
        raise BatchRefused("--notes 不是文件")
    if not config_path.is_file():
        raise BatchRefused("--config 不是文件")
    if args.first < 1:
        raise BatchRefused("--first 至少是 1")
    chat_config = load_chat_config(os.environ)
    if not (chat_config.base_url and chat_config.model):
        raise BatchRefused(f"{_CONFIG_HINTS['chat']}；先 `set -a; source backend/.env; set +a` 再运行")
    embed_config = load_embedding_config(os.environ)
    if not (embed_config.base_url and embed_config.model):
        raise BatchRefused(f"{_CONFIG_HINTS['embedding']}；先 `set -a; source backend/.env; set +a` 再运行")
    exclude_dirs = load_exclude_dirs(config_path)
    notes = [line for line in notes_file.read_text(encoding="utf-8").splitlines() if line]
    if not notes:
        raise BatchRefused("名单是空的")
    vault_commit = vault_head(vault)
    if vault_commit is None:
        raise BatchRefused("--vault 不是 git 仓库（先用 prepare-vault 准备）")
    recorded = _read_state(source_dir / STATE_FILENAME)
    current = {"notes_sha256": sha256_file(notes_file), "vault_commit": vault_commit, "code_version": code_version_fn()}
    different = [label for key, label in STATE_LABELS.items() if key in current and recorded.get(key) != current[key]]
    if different:
        raise BatchRefused(f"--from 里记的{'、'.join(different)}和这次的不一样，不能再跑")
    source_db = source_dir / PRODUCT_DB_FILENAME
    if not source_db.is_file():
        raise BatchRefused("--from 里没有产品库")
    done_in_source = _done_note_paths(source_db)
    targets = [note for note in notes[: args.first] if note in done_in_source]
    if not targets:
        raise BatchRefused("名单前 --first 篇里没有已经完成的笔记，没有可再跑的")

    # ---- 复制一份，之后只动副本
    shutil.copytree(source_dir, out_dir)
    live_dir = out_dir / LIVE_DIRNAME
    product_db = out_dir / PRODUCT_DB_FILENAME
    manifest_path = out_dir / RERUN_MANIFEST_FILENAME
    settings = replace(get_settings(), vault_dir=vault, relation_live_dir=live_dir, index_db_path=product_db)
    print(f"副本：{out_dir}（从 --from 整个复制，--from 不动）", flush=True)
    print(f"库副本的提交号：{vault_commit}；名单 sha256：{current['notes_sha256']}", flush=True)
    print(f"名单前 {args.first} 篇里已经完成的 {len(targets)} 篇，原样再提交一遍（不预热、不清缓存）", flush=True)

    totals = {
        "resubmitted": 0, "done": 0, "failed": 0, "chat_calls": 0, "chat_cache_hits": 0,
        "no_call_notes": 0, "items_pending": 0, "cost": 0.0, "jobs_without_cost": 0,
    }
    currency: str | None = None
    with _env_set(ENV_EXCLUDE_DIRS, ",".join(exclude_dirs)):
        manifest = start_manifest(
            new_run_id("rerun"),
            argv,
            inputs=[notes_file, config_path],
            config={
                "vault_commit": vault_commit,
                "code_version": current["code_version"],
                "first": args.first,
                "guide_sha256": recorded.get("guide_sha256"),
            },
        )
        runner = AnalysisJobRunner(settings=settings, analyze=analyze, code_version=code_version_fn)
        try:
            width = len(str(len(targets)))
            for index, note in enumerate(targets, start=1):
                job = _wait_for(runner, runner.submit(note).job_id, poll_seconds)
                seconds = (job.finished_at - job.requested_at).total_seconds() if job.finished_at else 0.0
                hits = job.counts.get("chat_cache_hits", 0)
                pending = job.counts.get("items_pending", 0)
                status = job.status.value if job.status == AnalysisJobStatus.DONE else f"failed {job.error_code}"
                print(
                    f"[{index:>{width}}/{len(targets)}] {status} {_seconds(seconds)}；"
                    f"真发出去的对话调用 {job.usage.chat_calls} 次，命中缓存 {hits} 次，新增待审条目 {pending} 个",
                    flush=True,
                )
                totals["resubmitted"] += 1
                totals["done" if job.status == AnalysisJobStatus.DONE else "failed"] += 1
                totals["chat_calls"] += job.usage.chat_calls
                totals["chat_cache_hits"] += hits
                totals["no_call_notes"] += 1 if job.usage.chat_calls == 0 else 0
                totals["items_pending"] += pending
                if job.usage.cost is None:
                    totals["jobs_without_cost"] += 1
                else:
                    totals["cost"] += job.usage.cost
                currency = currency or job.usage.cost_currency
        finally:
            runner.stop(timeout=_STOP_TIMEOUT_SECONDS)
        manifest = manifest.model_copy(update={"config": {**manifest.config, "totals": totals}})
        finish_manifest(manifest, outputs=[product_db], write_to=manifest_path)

    print("汇总：")
    print(f"  再提交 {totals['resubmitted']} 篇：完成 {totals['done']}，失败 {totals['failed']}")
    print(f"  真发出去的对话调用合计 {totals['chat_calls']} 次；命中缓存合计 {totals['chat_cache_hits']} 次")
    print(f"  一次对话调用都没发的 {totals['no_call_notes']} 篇；新增待审条目合计 {totals['items_pending']} 个")
    print(
        f"  费用合计 {totals['cost']:.6f}{f' {currency}' if currency else ''}"
        + (f"（{totals['jobs_without_cost']} 个任务没有费用记录）" if totals["jobs_without_cost"] else "")
    )
    print(f"  总用时 {_seconds(time.monotonic() - started)}")
    print(f"  产品库：{product_db}")
    print(f"  清单：{manifest_path}")
    print(f"done UTC {_utc_now_text()}", flush=True)
    return 0


# ---------------------------------------------------------------- 命令行


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="latency_batch.py",
        description=(
            "E0 批量延迟运行：准备库副本、挑一批笔记、一篇一篇走正式的分析任务（结果在任务表里，用 usage_report.py 看）。"
            "只打印计数、耗时、哈希和输出文件的位置。"
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="{prepare-vault,pick,run,rerun}")

    prepare = commands.add_parser(
        "prepare-vault",
        help="克隆库并检出一个提交，每个 .md 的修改时间设成它第一次入库的时间。",
        description="克隆 --source 到 --dest（已存在就拒绝）并检出 --commit；每个 .md 的修改时间设成它第一次入库的时间。",
    )
    prepare.add_argument("--source", type=Path, required=True, help="库的 git 仓库（本地路径，比如回放的克隆）。")
    prepare.add_argument("--commit", required=True, help="要检出的提交。")
    prepare.add_argument("--dest", type=Path, required=True, help="库副本放哪（不能已存在）。")

    pick = commands.add_parser(
        "pick",
        help="从回放的合格新笔记里挑一批，写名单文件。",
        description=(
            "候选 = 回放的合格新笔记里、库副本里还在、过得了线上入口检查、至少有一个合格章节的；"
            "按路径排序后用种子抽 --n 篇（不够就全取）。名单一行一个库内相对路径。"
        ),
    )
    pick.add_argument("--source", type=Path, required=True, help="库的 git 仓库（谱系和回放规则都从它算）。")
    pick.add_argument("--vault", type=Path, required=True, help="prepare-vault 准备的库副本。")
    pick.add_argument("--config", type=Path, required=True, help="回放配置（replay_config.json，读 exclude_dirs）。")
    pick.add_argument("--n", type=int, default=DEFAULT_N, help=f"抽几篇（默认 {DEFAULT_N}）。")
    pick.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"抽样种子（默认 {DEFAULT_SEED}）。")
    pick.add_argument("--out", type=Path, required=True, help="名单文件（已存在就覆盖）。")

    run = commands.add_parser(
        "run",
        help="名单里的笔记一篇一篇走正式的分析任务（可以接着跑）。",
        description=(
            "先同步一次索引，再用正式的分析任务执行器一篇一篇提交、等它结束再提交下一篇。"
            "对话和向量的配置从环境变量来（先 set -a; source backend/.env; set +a）。"
        ),
    )
    run.add_argument("--vault", type=Path, required=True, help="prepare-vault 准备的库副本。")
    run.add_argument("--notes", type=Path, required=True, help="pick 写的名单文件。")
    run.add_argument("--out", type=Path, required=True, help="运行目录（新的空目录，或者上次的运行目录接着跑）。")
    run.add_argument("--config", type=Path, required=True, help="回放配置（replay_config.json，读 exclude_dirs）。")
    run.add_argument(
        "--seed-embed-cache",
        type=Path,
        default=None,
        help="已有的向量缓存：运行目录里还没有向量缓存时先复制一份过去（省掉重新算向量的钱）。",
    )
    run.add_argument("--limit", type=int, default=None, help="只跑名单的前 K 篇（小批量验证用；manifest 里记着）。")
    run.add_argument("--label", default=None, help="记进 manifest 的一句说明（比如“改之前”）。")
    run.add_argument(
        "--guide",
        type=Path,
        default=None,
        help="一份规范（guide.json）：新建运行目录时装成这次运行的生效规范；接着跑时必须和第一次的是同一份。",
    )

    rerun = commands.add_parser(
        "rerun",
        help="复制一份跑完的运行目录，在副本里把名单前 K 篇已完成的笔记原样再提交一遍。",
        description=(
            "把 --from 整个复制到 --out（--from 不动），在副本里把名单前 --first 篇里已经完成的笔记一篇一篇原样再提交，"
            "报每篇真发出去的对话调用数和命中缓存的次数。对话和向量的配置从环境变量来。"
        ),
    )
    rerun.add_argument("--from", dest="source_run", type=Path, required=True, help="跑完的运行目录（不会被改动）。")
    rerun.add_argument("--out", type=Path, required=True, help="副本放哪（不能已存在）。")
    rerun.add_argument("--vault", type=Path, required=True, help="第一次运行用的库副本。")
    rerun.add_argument("--notes", type=Path, required=True, help="第一次运行用的名单文件。")
    rerun.add_argument("--config", type=Path, required=True, help="回放配置（replay_config.json，读 exclude_dirs）。")
    rerun.add_argument(
        "--first", type=int, default=DEFAULT_RERUN_FIRST, help=f"名单的前几篇（默认 {DEFAULT_RERUN_FIRST}），其中已完成的再提交。"
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    analyze: AnalyzeFn | None = None,
    code_version: Callable[[], str | None] | None = None,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
) -> int:
    """`analyze` / `code_version` / `poll_seconds` 只给测试换（默认是正式的 `analyze_note`、`git_code_version`）。"""
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    args = _build_arg_parser().parse_args(raw_argv)
    try:
        if args.command == "prepare-vault":
            return cmd_prepare_vault(args)
        if args.command == "pick":
            return cmd_pick(args)
        if args.command == "rerun":
            return rerun_batch(
                args, argv=raw_argv, analyze=analyze, code_version=code_version, poll_seconds=poll_seconds
            )
        return run_batch(args, argv=raw_argv, analyze=analyze, code_version=code_version, poll_seconds=poll_seconds)
    except BatchRefused as exc:
        print(f"拒绝：{exc}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as exc:
        # 读谱系、检出等 git 命令失败：只报退出码（命令行和 git 的输出里可能有文件名）。
        print(f"拒绝：git 命令失败（退出码 {exc.returncode}）", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
