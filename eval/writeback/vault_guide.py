"""E3b0 命令行：在自己的库上提取“知识库规范”，挑出同意的规则让线上使用。

    bash scripts/vault_guide.sh extract [--vault 库目录]
    bash scripts/vault_guide.sh show
    bash scripts/vault_guide.sh approve R1 R3 …   |   approve --all   |   approve --none

    extract   读库的 git 修改历史，让强模型总结规则，整份写进 <数据目录>/guide/draft/（换掉上一次的草稿）。
              库目录、排除目录、模型配置的读法和线上分析相同（KS_VAULT_DIR、KS_RELATION_EXCLUDE_DIRS、KS_RELATION_*）。
    show      打印生效的规范，和草稿里还没同意的规则编号。
    approve   把点名的草稿规则写成生效的规范（线上只用这一份）；--none 表示一条都不同意，删掉生效的规范。

数据目录是 KS_RELATION_LIVE_DIR（默认 data/runtime/relation/）。不往库目录里写任何文件。
退出码：0 成功；1 输入或状态不对；2 提取没有得到合格的结果（原草稿不动）。
"""
from __future__ import annotations

import argparse
import json
import secrets
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Mapping

ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import Settings, get_settings  # noqa: E402
from app.relations.guide.extract import extract_guide, SYSTEM  # noqa: E402
from app.relations.guide.live import (  # noqa: E402
    active_guide_path,
    approve_rules,
    draft_dir,
    guide_dir,
    load_active_guide,
    load_draft_guide,
    replace_draft,
)
from app.relations.guide.scan import scan_history  # noqa: E402
from app.relations.guide.schema import render_guide  # noqa: E402
from app.relations.judges.base import RunContext  # noqa: E402
from app.relations.ledger import Ledger, load_prices, summarize  # noqa: E402
from app.relations.llm import load_chat_config  # noqa: E402
from app.relations.manifest import new_run_id  # noqa: E402
from app.writeback.analyze import live_exclude_dirs  # noqa: E402

PRICES_PATH = ROOT_DIR / "eval" / "relations" / "prices.json"
COMMAND = "bash scripts/vault_guide.sh"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8")


def _check_git_vault(vault: Path) -> str | None:
    """Why ``vault`` cannot be mined for history, or ``None`` when it can."""
    no_history = "规范要从修改历史里总结，这个库没有 git 历史"
    if not vault.is_dir():
        return f"库目录不存在或不是文件夹：{vault}"
    top = _git(vault, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        return f"{no_history}（{vault} 不在 git 仓库里）。"
    if Path(top.stdout.strip()).resolve() != vault.resolve():
        return f"{no_history}：{vault} 不是 git 仓库的顶层目录，请把库目录指到仓库顶层。"
    if _git(vault, "rev-parse", "--verify", "--quiet", "HEAD^{commit}").returncode != 0:
        return f"{no_history}（仓库里还没有任何提交）。"
    return None


def ledger_path_of(live_dir: Path) -> Path:
    """Append-only ledger of every extraction call (never replaced with the draft)."""
    return guide_dir(live_dir) / "ledger.jsonl"


def _cost_lines(ledger_path: Path, run_id: str) -> list[str]:
    records = [r for r in Ledger(ledger_path).records() if r.run_id == run_id]
    prices = load_prices(PRICES_PATH)
    cost = summarize(records, prices)
    unpriced = f"，未定价的调用 {cost['unpriced_call_count']} 次" if cost["unpriced_call_count"] else ""
    return [
        f"模型调用: {len(records)} 次",
        "token: 输入 {}（其中命中缓存 {}），输出 {}".format(
            sum(r.input_tokens for r in records),
            sum(r.cached_input_tokens for r in records),
            sum(r.output_tokens for r in records),
        ),
        f"费用: {cost['total_cost']:.4f} {prices.get('currency', '')}{unpriced}",
    ]


def cmd_extract(settings: Settings, env: Mapping[str, str]) -> int:
    vault = Path(settings.vault_dir)
    live_dir = Path(settings.relation_live_dir)
    problem = _check_git_vault(vault)
    if problem:
        print(f"ERROR: {problem}", file=sys.stderr)
        return 1
    try:
        exclude_dirs = live_exclude_dirs(vault, env)
        scan = scan_history(vault, until="HEAD", exclude_dirs=exclude_dirs)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: 扫描修改历史失败：{exc}", file=sys.stderr)
        return 1
    chat_config = load_chat_config(env)
    if scan.events and (not chat_config.base_url or not chat_config.model):
        print(
            "ERROR: 没有配置强模型：在 backend/.env 里设 KS_RELATION_BASE_URL / KS_RELATION_MODEL"
            "（或 KS_CLOUD_*），然后用 scripts/vault_guide.sh 运行。",
            file=sys.stderr,
        )
        return 1

    root = guide_dir(live_dir)
    root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".draft-new-", dir=root))
    try:
        ledger_path = ledger_path_of(live_dir)
        run_id = f"{new_run_id(SYSTEM)}-{secrets.token_hex(2)}"  # the base id has second resolution
        (work / "scan.json").write_text(scan.to_json(), encoding="utf-8")
        ctx = RunContext(run_id=run_id, ledger=Ledger(ledger_path), chat_config=chat_config, out_dir=work)
        extraction = extract_guide(scan, vault, ctx)
        steps = extraction.agent.steps if extraction.agent is not None else []
        with (work / "trace.jsonl").open("w", encoding="utf-8") as handle:
            for step in steps:
                handle.write(json.dumps(step.to_dict(), ensure_ascii=False) + "\n")
        guide = extraction.guide
        print(f"截止提交: {scan.until_commit[:8]}，重合事件: {scan.counts.events}")
        for line in _cost_lines(ledger_path, run_id):
            print(line)
        if guide is None:
            stop = extraction.agent.stop_reason if extraction.agent is not None else "no_events"
            print(f"提取没有成功：模型没有交出合格的结果（结束原因 {stop}）。原来的草稿没动，生效的规范也没动。")
            return 2
        (work / "guide.json").write_text(json.dumps(guide, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (work / "guide.md").write_text(render_guide(guide), encoding="utf-8")
        replace_draft(live_dir, work)
        work = None  # moved into place
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)

    print(f"规则: 提出 {extraction.proposed_rules} 条，没有证据丢掉 {extraction.dropped_rules} 条，留下 {len(guide['rules'])} 条")
    print()
    print(render_guide(guide))
    ids = [rule["id"] for rule in guide["rules"]]
    if ids:
        print("规则编号: " + " ".join(ids))
        print(f"草稿在 {draft_dir(live_dir)}。这还不会影响线上判断；看完后同意的规则用下面的命令写上：")
        print(f"  {COMMAND} approve {' '.join(ids[:2])}    （点名几条；全部同意用 approve --all）")
    else:
        print("这次没有归纳出规则，不需要 approve。")
    return 0


def cmd_show(settings: Settings) -> int:
    live_dir = Path(settings.relation_live_dir)
    try:
        active = load_active_guide(live_dir)
        draft = load_draft_guide(live_dir)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if active is None:
        print("现在没有生效的规范：线上判断不带规范。")
    else:
        print(f"生效的规范（{active_guide_path(live_dir)}）：")
        print()
        print(render_guide(active))
    approved = {rule["id"] for rule in active["rules"]} if active else set()
    if draft is None:
        print(f"没有草稿；先运行 {COMMAND} extract。")
    else:
        pending = [rule["id"] for rule in draft["rules"] if rule["id"] not in approved]
        print("草稿里还没同意的规则: " + (" ".join(pending) if pending else "无"))
    return 0


def cmd_approve(settings: Settings, rule_ids: list[str], all_rules: bool, none: bool) -> int:
    live_dir = Path(settings.relation_live_dir)
    try:
        if all_rules:
            draft = load_draft_guide(live_dir)
            if draft is None:
                raise ValueError(f"没有草稿，先运行 {COMMAND} extract")
            rule_ids = [rule["id"] for rule in draft["rules"]]
            if not rule_ids:
                print("草稿里没有规则。没有改动。")
                return 0
        elif none:
            rule_ids = []
        guide = approve_rules(live_dir, rule_ids)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if guide is None:
        print("现在没有生效的规范：线上判断不带规范。")
    else:
        print("现在生效的规则: " + " ".join(rule["id"] for rule in guide["rules"]))
        print(f"（写在 {active_guide_path(live_dir)}）")
    return 0


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vault_guide.sh",
        description="在自己的库上提取知识库规范，并挑出同意的规则（E3b0）。",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="{extract,show,approve}")
    sub.add_parser("extract", help="读库的 git 历史，总结规则，写成草稿（会调用强模型，要花钱）。")
    sub.add_parser("show", help="打印生效的规范和草稿里还没同意的规则编号。")
    approve = sub.add_parser("approve", help="把同意的草稿规则写成生效的规范。")
    approve.add_argument("rule_ids", nargs="*", metavar="规则编号", help="同意的规则编号，如 R1 R3。")
    group = approve.add_mutually_exclusive_group()
    group.add_argument("--all", dest="all_rules", action="store_true", help="草稿里的规则全部同意。")
    group.add_argument("--none", action="store_true", help="一条都不同意：删掉生效的规范。")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    settings: Settings | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    env = os.environ if env is None else env
    if args.command == "approve" and sum([bool(args.rule_ids), args.all_rules, args.none]) != 1:
        parser.error("approve 要么点名规则编号，要么 --all，要么 --none（三选一）")
    settings = settings or get_settings()
    if args.command == "extract":
        return cmd_extract(settings, env)
    if args.command == "show":
        return cmd_show(settings)
    return cmd_approve(settings, args.rule_ids, args.all_rules, args.none)


if __name__ == "__main__":
    raise SystemExit(main())
