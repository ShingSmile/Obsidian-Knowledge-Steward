"""W5b 失败场景演示的夹具：编造几篇笔记，编译出一份待审的关系提案存进库里。

用法（`plugin/scripts/writebackFailureDemo.ts` 每个场景调一次；W12 的故障注入
`plugin/scripts/writebackFaultInjection.ts` 每份夹具调一次，带 `--variant`）：

    backend/.venv/bin/python eval/writeback/demo_fixture.py \\
        --vault <空目录> --db <库文件> --proposal-id <提案号> [--variant <名字>]

- 笔记全部是编造的，写进 `--vault`（必须是空目录或不存在）；不读也不写别的目录。
- 提案不手写操作：只给出“哪两节是什么关系”，调 W6a 的 `build_relation_proposal` 编译，
  再用 W3 的 `save_relation_proposal` 存进 `--db`。演示里执行的补丁就是正式编译器产生的。
- `--variant`（默认 `demo`）选哪一套笔记和关系：
    demo         演示用的那份：互链、取代、合并各一条（不带 `--variant` 时的输出和 W5b 时一样）
    links        只有互链、条目多：6 条互链，其中两条落在新笔记的同一节后面
    shared_note  几个条目改同一篇旧笔记：合并、互链、取代都落在 `项目/路线图.md`，另有一条互链
    unapproved   4 个条目，故障注入时第 2 条拒绝、第 3 条跳过（决定由调用方提交，这里只编译）
- 编译出 `failed` 的条目说明夹具写错了：报错退出（退出码 1），不存库。
- 成功时往标准输出打印一行 JSON：提案号、新笔记、各篇笔记的指纹、各条目的关系和操作编号。
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
import json
from pathlib import Path
import sys


ROOT_DIR = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.config import get_settings  # noqa: E402
from app.contracts.writeback import ItemStatus, Relation  # noqa: E402
from app.indexing.store import connect_sqlite, initialize_index_db  # noqa: E402
from app.writeback.compile import JudgedPair, SectionInput, build_relation_proposal  # noqa: E402
from app.writeback.store import save_relation_proposal  # noqa: E402


THREAD_ID = "demo_fixture"

NEW_NOTE = "收件箱/本周复盘.md"
LINK_NOTE = "项目/指标.md"
SUPERSEDE_NOTE = "项目/周报.md"
MERGE_NOTE = "流程/发布.md"

NOTE_TEXTS: dict[str, str] = {
    NEW_NOTE: (
        "# 本周复盘\n"
        "\n"
        "## 留存口径\n"
        "\n"
        "本周把留存的口径改成按自然周统计。\n"
        "旧口径按滚动 7 天，两边的数字不能直接比较。\n"
        "\n"
        "## 发布流程\n"
        "\n"
        "发布前先在预发环境跑一遍冒烟测试。\n"
        "\n"
        "需要两个人复核变更单。\n"
        "\n"
        "## 看板结论\n"
        "\n"
        "所有数据看板统一改用新口径。\n"
    ),
    LINK_NOTE: (
        "# 指标\n"
        "\n"
        "## 留存口径\n"
        "\n"
        "留存按滚动 7 天计算。\n"
        "每周一更新。\n"
        "\n"
        "## 数据来源\n"
        "\n"
        "数据来自埋点日志。\n"
    ),
    SUPERSEDE_NOTE: (
        "# 周报\n"
        "\n"
        "## 看板\n"
        "\n"
        "看板沿用旧口径，每周一截图。\n"
        "\n"
        "## 待办\n"
        "\n"
        "整理下周的发布计划。\n"
    ),
    MERGE_NOTE: (
        "# 发布\n"
        "\n"
        "## 发布检查\n"
        "\n"
        "发布前先在预发环境跑一遍冒烟测试。\n"
        "确认监控面板没有告警。\n"
        "\n"
        "## 回滚\n"
        "\n"
        "回滚按手册执行。\n"
    ),
}

# 章节的 text 是笔记里那一节的原文（含标题行），heading_path 是标题文本；编译器自己在笔记里定位。
PAIRS: list[JudgedPair] = [
    JudgedPair(
        Relation.LINK,
        SectionInput(
            NEW_NOTE,
            "## 留存口径\n\n本周把留存的口径改成按自然周统计。\n旧口径按滚动 7 天，两边的数字不能直接比较。",
            "本周复盘 > 留存口径",
            start_line=3,
        ),
        SectionInput(LINK_NOTE, "## 留存口径\n\n留存按滚动 7 天计算。\n每周一更新。", "指标 > 留存口径", start_line=3),
        confidence=0.7,
        reason="新笔记按自然周统计，旧笔记按滚动 7 天",
    ),
    JudgedPair(
        Relation.SUPERSEDE,
        SectionInput(NEW_NOTE, "## 看板结论\n\n所有数据看板统一改用新口径。", "本周复盘 > 看板结论", start_line=14),
        SectionInput(SUPERSEDE_NOTE, "## 看板\n\n看板沿用旧口径，每周一截图。", "周报 > 看板", start_line=3),
        confidence=0.85,
        reason="看板口径已经改成新口径",
    ),
    JudgedPair(
        Relation.MERGE,
        SectionInput(
            NEW_NOTE,
            "## 发布流程\n\n发布前先在预发环境跑一遍冒烟测试。\n\n需要两个人复核变更单。",
            "本周复盘 > 发布流程",
            start_line=8,
        ),
        SectionInput(
            MERGE_NOTE,
            "## 发布检查\n\n发布前先在预发环境跑一遍冒烟测试。\n确认监控面板没有告警。",
            "发布 > 发布检查",
            start_line=3,
        ),
        confidence=0.9,
        reason="两节讲的是同一套发布前检查",
    ),
]


@dataclass(frozen=True)
class FixtureVariant:
    new_note: str
    note_texts: dict[str, str]
    pairs: list[JudgedPair]


# ---------------------------------------------------------------- links：只有互链、条目多（W12）

LINKS_NEW_NOTE = "收件箱/读书笔记.md"
LINKS_NEW_RETRO = "## 复盘节奏\n\n每周五下午做一次复盘。\n复盘只看三件事：完成了什么、卡在哪里、下周先做什么。"

LINKS_NOTE_TEXTS: dict[str, str] = {
    LINKS_NEW_NOTE: (
        "# 读书笔记\n"
        "\n"
        f"{LINKS_NEW_RETRO}\n"
        "\n"
        "## 番茄工作法\n"
        "\n"
        "一个番茄二十五分钟，中间休息五分钟。\n"
        "\n"
        "## 晨间写作\n"
        "\n"
        "起床后先写三页，不改错字。\n"
        "\n"
        "## 阅读清单\n"
        "\n"
        "这个月读完两本讲习惯的书。\n"
        "\n"
        "## 睡眠\n"
        "\n"
        "十一点前放下手机。\n"
    ),
    "习惯/复盘.md": "# 复盘\n\n## 频率\n\n每月底复盘一次。\n重点看目标有没有偏。\n",
    "习惯/周回顾.md": "# 周回顾\n\n## 节奏\n\n每周日晚上写周回顾。\n",
    "方法/番茄钟.md": "# 番茄钟\n\n## 用法\n\n番茄钟设成三十分钟。\n休息十分钟。\n",
    "习惯/写作.md": "# 写作\n\n## 晨写\n\n晨写每天一页就够。\n",
    "资料/书单.md": "# 书单\n\n## 习惯类\n\n《习惯的力量》读到第五章。\n",
    "健康/睡眠.md": "# 睡眠\n\n## 作息\n\n每天十二点睡。\n",
}


def _links_pair(new_text: str, new_heading: str, new_line: int, old_path: str, old_text: str, old_heading: str) -> JudgedPair:
    title = old_path.rsplit("/", 1)[-1].removesuffix(".md")
    return JudgedPair(
        Relation.LINK,
        SectionInput(LINKS_NEW_NOTE, new_text, f"读书笔记 > {new_heading}", start_line=new_line),
        SectionInput(old_path, old_text, f"{title} > {old_heading}", start_line=3),
        confidence=0.7,
        reason="讲的是同一件事的两种做法",
    )


LINKS_PAIRS: list[JudgedPair] = [
    # 前两条落在新笔记同一节（复盘节奏）后面：同一个定位行插两次。
    _links_pair(LINKS_NEW_RETRO, "复盘节奏", 3, "习惯/复盘.md", "## 频率\n\n每月底复盘一次。\n重点看目标有没有偏。", "频率"),
    _links_pair(LINKS_NEW_RETRO, "复盘节奏", 3, "习惯/周回顾.md", "## 节奏\n\n每周日晚上写周回顾。", "节奏"),
    _links_pair("## 番茄工作法\n\n一个番茄二十五分钟，中间休息五分钟。", "番茄工作法", 8,
                "方法/番茄钟.md", "## 用法\n\n番茄钟设成三十分钟。\n休息十分钟。", "用法"),
    _links_pair("## 晨间写作\n\n起床后先写三页，不改错字。", "晨间写作", 12,
                "习惯/写作.md", "## 晨写\n\n晨写每天一页就够。", "晨写"),
    _links_pair("## 阅读清单\n\n这个月读完两本讲习惯的书。", "阅读清单", 16,
                "资料/书单.md", "## 习惯类\n\n《习惯的力量》读到第五章。", "习惯类"),
    _links_pair("## 睡眠\n\n十一点前放下手机。", "睡眠", 20, "健康/睡眠.md", "## 作息\n\n每天十二点睡。", "作息"),
]


# ---------------------------------------------------------------- shared_note：几个条目改同一篇旧笔记（W12）

SHARED_NEW_NOTE = "收件箱/季度规划.md"
SHARED_OLD_NOTE = "项目/路线图.md"
SHARED_RISK_NOTE = "项目/风险清单.md"

SHARED_NOTE_TEXTS: dict[str, str] = {
    SHARED_NEW_NOTE: (
        "# 季度规划\n"
        "\n"
        "## 目标\n"
        "\n"
        "本季度把新用户次日留存提到百分之四十。\n"
        "所有目标都按自然周跟踪。\n"
        "\n"
        "## 里程碑\n"
        "\n"
        "六月底前上线新版引导页。\n"
        "\n"
        "## 风险\n"
        "\n"
        "引导页改版可能影响老用户。\n"
    ),
    SHARED_OLD_NOTE: (
        "# 路线图\n"
        "\n"
        "## 目标\n"
        "\n"
        "本季度把新用户次日留存提到百分之三十五。\n"
        "\n"
        "## 里程碑\n"
        "\n"
        "五月底前完成引导页设计。\n"
        "\n"
        "## 风险\n"
        "\n"
        "设计人手不够。\n"
    ),
    SHARED_RISK_NOTE: "# 风险清单\n\n## 引导页\n\n改版前先做小流量实验。\n",
}

SHARED_NEW_RISK = SectionInput(SHARED_NEW_NOTE, "## 风险\n\n引导页改版可能影响老用户。", "季度规划 > 风险", start_line=12)

SHARED_PAIRS: list[JudgedPair] = [
    JudgedPair(
        Relation.MERGE,
        SectionInput(
            SHARED_NEW_NOTE,
            "## 目标\n\n本季度把新用户次日留存提到百分之四十。\n所有目标都按自然周跟踪。",
            "季度规划 > 目标",
            start_line=3,
        ),
        SectionInput(SHARED_OLD_NOTE, "## 目标\n\n本季度把新用户次日留存提到百分之三十五。", "路线图 > 目标", start_line=3),
        confidence=0.9,
        reason="同一个留存目标，新笔记的数字更新",
    ),
    JudgedPair(
        Relation.LINK,
        SectionInput(SHARED_NEW_NOTE, "## 里程碑\n\n六月底前上线新版引导页。", "季度规划 > 里程碑", start_line=8),
        SectionInput(SHARED_OLD_NOTE, "## 里程碑\n\n五月底前完成引导页设计。", "路线图 > 里程碑", start_line=7),
        confidence=0.7,
        reason="同一个引导页项目的前后两个里程碑",
    ),
    JudgedPair(
        Relation.SUPERSEDE,
        SHARED_NEW_RISK,
        SectionInput(SHARED_OLD_NOTE, "## 风险\n\n设计人手不够。", "路线图 > 风险", start_line=11),
        confidence=0.8,
        reason="风险已经从人手变成改版的影响",
    ),
    JudgedPair(
        Relation.LINK,
        SHARED_NEW_RISK,
        SectionInput(SHARED_RISK_NOTE, "## 引导页\n\n改版前先做小流量实验。", "风险清单 > 引导页", start_line=3),
        confidence=0.7,
        reason="改版的风险和对应的应对",
    ),
]


# ---------------------------------------------------------------- unapproved：有没被批准的条目（W12）

UNAPPROVED_NEW_NOTE = "收件箱/客服周会.md"

UNAPPROVED_NOTE_TEXTS: dict[str, str] = {
    UNAPPROVED_NEW_NOTE: (
        "# 客服周会\n"
        "\n"
        "## 退款规则\n"
        "\n"
        "七天内无理由退款。\n"
        "退款三个工作日内到账。\n"
        "\n"
        "## 工单分级\n"
        "\n"
        "工单按影响面分三级。\n"
        "\n"
        "## 话术\n"
        "\n"
        "先道歉再说明原因。\n"
        "\n"
        "## 值班\n"
        "\n"
        "周末两人轮流值班。\n"
    ),
    "客服/退款.md": "# 退款\n\n## 规则\n\n十五天内可以退款。\n",
    "客服/工单.md": "# 工单\n\n## 分级\n\n工单按紧急程度分两级。\n",
    "客服/话术.md": "# 话术\n\n## 开场\n\n先说明原因再道歉。\n",
    "客服/值班.md": "# 值班\n\n## 安排\n\n周末一人值班。\n",
}

UNAPPROVED_PAIRS: list[JudgedPair] = [
    JudgedPair(
        Relation.LINK,
        SectionInput(
            UNAPPROVED_NEW_NOTE,
            "## 退款规则\n\n七天内无理由退款。\n退款三个工作日内到账。",
            "客服周会 > 退款规则",
            start_line=3,
        ),
        SectionInput("客服/退款.md", "## 规则\n\n十五天内可以退款。", "退款 > 规则", start_line=3),
        confidence=0.7,
        reason="退款期限前后不一致",
    ),
    JudgedPair(
        Relation.SUPERSEDE,
        SectionInput(UNAPPROVED_NEW_NOTE, "## 工单分级\n\n工单按影响面分三级。", "客服周会 > 工单分级", start_line=8),
        SectionInput("客服/工单.md", "## 分级\n\n工单按紧急程度分两级。", "工单 > 分级", start_line=3),
        confidence=0.8,
        reason="分级办法换了",
    ),
    JudgedPair(
        Relation.MERGE,
        SectionInput(UNAPPROVED_NEW_NOTE, "## 话术\n\n先道歉再说明原因。", "客服周会 > 话术", start_line=12),
        SectionInput("客服/话术.md", "## 开场\n\n先说明原因再道歉。", "话术 > 开场", start_line=3),
        confidence=0.9,
        reason="讲的是同一段开场话术",
    ),
    JudgedPair(
        Relation.LINK,
        SectionInput(UNAPPROVED_NEW_NOTE, "## 值班\n\n周末两人轮流值班。", "客服周会 > 值班", start_line=16),
        SectionInput("客服/值班.md", "## 安排\n\n周末一人值班。", "值班 > 安排", start_line=3),
        confidence=0.7,
        reason="值班人数变了",
    ),
]


VARIANTS: dict[str, FixtureVariant] = {
    "demo": FixtureVariant(NEW_NOTE, NOTE_TEXTS, PAIRS),
    "links": FixtureVariant(LINKS_NEW_NOTE, LINKS_NOTE_TEXTS, LINKS_PAIRS),
    "shared_note": FixtureVariant(SHARED_NEW_NOTE, SHARED_NOTE_TEXTS, SHARED_PAIRS),
    "unapproved": FixtureVariant(UNAPPROVED_NEW_NOTE, UNAPPROVED_NOTE_TEXTS, UNAPPROVED_PAIRS),
}


class FixtureError(Exception):
    pass


def write_notes(vault: Path, note_texts: dict[str, str] = NOTE_TEXTS) -> dict[str, str]:
    """写出笔记，再按字节读回来（编译器和后端都按磁盘上的内容算指纹）。"""
    if vault.exists() and (not vault.is_dir() or any(vault.iterdir())):
        raise FixtureError(f"--vault must be an empty directory: {vault}")
    texts: dict[str, str] = {}
    for note_path, text in note_texts.items():
        target = vault.joinpath(*note_path.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
        texts[note_path] = target.read_bytes().decode("utf-8")
    return texts


def build_fixture(vault: Path, db: Path, proposal_id: str, variant: str = "demo") -> dict:
    chosen = VARIANTS.get(variant)
    if chosen is None:
        raise FixtureError(f"unknown --variant {variant!r}; known: {sorted(VARIANTS)}")
    texts = write_notes(vault, chosen.note_texts)
    proposal = build_relation_proposal(
        proposal_id=proposal_id,
        new_note_path=chosen.new_note,
        note_texts=texts,
        pairs=chosen.pairs,
        analysis_run_id=THREAD_ID,
    )
    failed = [f"{item.item_id}: {item.status_detail}" for item in proposal.items if item.status == ItemStatus.FAILED]
    if failed:
        raise FixtureError(f"the compiler rejected fixture items, fix the fixture: {failed}")
    not_pending = [item.item_id for item in proposal.items if item.status != ItemStatus.PENDING]
    if not_pending:
        raise FixtureError(f"every fixture item should be pending after compiling: {not_pending}")

    # 库文件放在临时目录里；后端每个请求也会自己初始化，这里先建好表。
    settings = replace(get_settings(), index_db_path=db, vault_dir=vault, sample_vault_dir=vault)
    db_path = initialize_index_db(db, settings=settings)
    connection = connect_sqlite(db_path)
    try:
        with connection:
            save_relation_proposal(connection, proposal=proposal, thread_id=THREAD_ID)
    finally:
        connection.close()

    return {
        "proposal_id": proposal.proposal_id,
        "new_note_path": proposal.new_note_path,
        "status": proposal.status.value,
        "notes": [
            {"note_path": note.note_path, "role": note.role.value, "base_fingerprint": note.base_fingerprint}
            for note in proposal.notes
        ],
        "items": [
            {
                "item_id": item.item_id,
                "relation": item.relation.value,
                "new_note_path": item.new_section.note_path,
                "old_note_path": item.old_section.note_path,
                "ops": [
                    {"op_id": op.op_id, "note_path": op.note_path, "kind": op.kind.value, "primitive": op.primitive.value}
                    for op in item.ops
                ],
            }
            for item in proposal.items
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--vault", required=True, type=Path, help="empty directory to write the made-up notes into")
    parser.add_argument("--db", required=True, type=Path, help="SQLite file to store the pending proposal in")
    parser.add_argument("--proposal-id", required=True, help="proposal id to compile and store")
    parser.add_argument(
        "--variant", default="demo", choices=sorted(VARIANTS), help="which made-up notes and relations (default: demo)"
    )
    args = parser.parse_args(argv)
    try:
        payload = build_fixture(args.vault.resolve(), args.db.resolve(), args.proposal_id, args.variant)
    except FixtureError as exc:
        print(f"demo_fixture: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
