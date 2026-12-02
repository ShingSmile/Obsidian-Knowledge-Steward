"""W5b 失败场景演示的夹具：编造几篇笔记，编译出一份待审的关系提案存进库里。

用法（`plugin/scripts/writebackFailureDemo.ts` 每个场景调一次）：

    backend/.venv/bin/python eval/writeback/demo_fixture.py \\
        --vault <空目录> --db <库文件> --proposal-id <提案号>

- 笔记全部是编造的，写进 `--vault`（必须是空目录或不存在）；不读也不写别的目录。
- 提案不手写操作：只给出“哪两节是什么关系”（互链、取代、合并各一条），调 W6a 的
  `build_relation_proposal` 编译，再用 W3 的 `save_relation_proposal` 存进 `--db`。
  演示里执行的补丁就是正式编译器产生的。
- 编译出 `failed` 的条目说明夹具写错了：报错退出（退出码 1），不存库。
- 成功时往标准输出打印一行 JSON：提案号、新笔记、各篇笔记的指纹、各条目的关系和操作编号。
"""

from __future__ import annotations

import argparse
from dataclasses import replace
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


class FixtureError(Exception):
    pass


def write_notes(vault: Path) -> dict[str, str]:
    """写出笔记，再按字节读回来（编译器和后端都按磁盘上的内容算指纹）。"""
    if vault.exists() and (not vault.is_dir() or any(vault.iterdir())):
        raise FixtureError(f"--vault must be an empty directory: {vault}")
    texts: dict[str, str] = {}
    for note_path, text in NOTE_TEXTS.items():
        target = vault.joinpath(*note_path.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
        texts[note_path] = target.read_bytes().decode("utf-8")
    return texts


def build_fixture(vault: Path, db: Path, proposal_id: str) -> dict:
    texts = write_notes(vault)
    proposal = build_relation_proposal(
        proposal_id=proposal_id,
        new_note_path=NEW_NOTE,
        note_texts=texts,
        pairs=PAIRS,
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
    args = parser.parse_args(argv)
    try:
        payload = build_fixture(args.vault.resolve(), args.db.resolve(), args.proposal_id)
    except FixtureError as exc:
        print(f"demo_fixture: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
