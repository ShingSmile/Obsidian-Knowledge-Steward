"""W11：互链少提的四条规则（`app.writeback.link_rules`）的纯函数。

笔记内容全是编造的。分节对应 W11 卡“任务方案与取舍”第 1 节（两篇笔记之间有没有链接）和第 2 节
（文件名是不是以日期开头、应用规则）。
"""

from __future__ import annotations

import math
import unittest

from app.writeback.link_rules import (
    DEFAULT_LINK_MIN_CONFIDENCE,
    RULE_ALREADY_LINKED,
    RULE_DIARY,
    RULE_LOW_CONFIDENCE,
    RULE_SAME_OLD_NOTE,
    LinkCandidate,
    apply_link_rules,
    check_min_confidence,
    is_diary_name,
    is_low_confidence,
    min_confidence_pct,
    note_links_to,
    same_old_note_drops,
)

OWN = "收件箱/新笔记.md"
OTHER = "读书/旧笔记甲.md"


# ---------------------------------------------------------------- 第 1 节：note_links_to


class LinkFormsTests(unittest.TestCase):
    """第 1 节第 2 条：每一种链接写法各一个例子。"""

    def assert_links(self, text: str, other: str = OTHER, own: str = OWN) -> None:
        self.assertTrue(note_links_to(text, own, other), text)

    def assert_no_link(self, text: str, other: str = OTHER, own: str = OWN) -> None:
        self.assertFalse(note_links_to(text, own, other), text)

    def test_wikilink_forms(self) -> None:
        for text in (
            "见 [[旧笔记甲]]。",
            "见 [[旧笔记甲#第二节]]。",
            "见 [[旧笔记甲#^abc123]]。",
            "见 [[旧笔记甲|那篇笔记]]。",
            "嵌入：![[旧笔记甲]]",
            "目标两边有空白也算 [[ 旧笔记甲 |显示名]]",
            "| 表格 | [[旧笔记甲\\|显示名]] |",
        ):
            with self.subTest(text=text):
                self.assert_links(text)

    def test_wikilink_to_this_note_or_empty_target_does_not_count(self) -> None:
        for text in ("跳到 [[#第二节]]", "块 [[#^abc]]", "空的 [[ ]]", "只有显示名 [[|旧笔记甲]]"):
            with self.subTest(text=text):
                self.assert_no_link(text)

    def test_markdown_link_forms(self) -> None:
        for text in (
            "[那篇](旧笔记甲.md)",
            "[那篇](旧笔记甲)",
            '[那篇](旧笔记甲.md "标题")',
            "[那篇](<旧笔记甲.md>)",
            "[那篇](旧笔记甲.md#第二节)",
        ):
            with self.subTest(text=text):
                self.assert_links(text)
        self.assert_links("[那篇](<带 空格的 笔记.md>)", other="读书/带 空格的 笔记.md")

    def test_markdown_address_is_url_decoded_before_cutting_the_fragment(self) -> None:
        self.assert_links("[那篇](a%20b.md)", other="读书/a b.md")
        self.assert_links("[那篇](%E6%97%A7%E7%AC%94%E8%AE%B0%E7%94%B2.md)")  # 百分号编码的“旧笔记甲”
        self.assert_links("[那篇](%E6%97%A7%E7%AC%94%E8%AE%B0%E7%94%B2.md#%E4%B8%80)")

    def test_markdown_links_that_do_not_count(self) -> None:
        for text in (
            "[网页](https://example.com/旧笔记甲.md)",
            "[网页](http://example.com/旧笔记甲)",
            "[信](mailto:旧笔记甲@example.com)",
            "[库](obsidian://open?vault=x&file=旧笔记甲)",
            "[本篇](#旧笔记甲)",
            "![图](旧笔记甲.md)",
            "[空]()",
        ):
            with self.subTest(text=text):
                self.assert_no_link(text)

    def test_parentheses_after_a_wikilink_are_not_a_markdown_link(self) -> None:
        self.assert_no_link("见 [[别的]](旧笔记甲)")
        self.assert_links("见 [[旧笔记甲]](注)")


class CodeAndFrontmatterTests(unittest.TestCase):
    """第 1 节第 1 条：围栏代码块和行内代码里的不算，属性区里的照常算。"""

    def test_fenced_code_blocks_are_skipped(self) -> None:
        self.assertFalse(note_links_to("```\n[[旧笔记甲]]\n```\n", OWN, OTHER))
        self.assertFalse(note_links_to("~~~markdown\n[那篇](旧笔记甲.md)\n~~~\n", OWN, OTHER))
        self.assertFalse(note_links_to("````\n```\n[[旧笔记甲]]\n```\n````\n", OWN, OTHER))
        self.assertTrue(note_links_to("```\n代码\n```\n[[旧笔记甲]]\n", OWN, OTHER))

    def test_inline_code_is_skipped(self) -> None:
        self.assertFalse(note_links_to("写法是 `[[旧笔记甲]]`。", OWN, OTHER))
        self.assertFalse(note_links_to("写法是 ``[[旧笔记甲]] 和 ` ``。", OWN, OTHER))
        self.assertTrue(note_links_to("`代码` 之后 [[旧笔记甲]] `代码`", OWN, OTHER))

    def test_frontmatter_links_count(self) -> None:
        self.assertTrue(note_links_to('---\nrelated: "[[旧笔记甲]]"\n---\n正文\n', OWN, OTHER))


class TargetNormalizationTests(unittest.TestCase):
    """第 1 节第 3 条：反斜杠、结尾的 .md、附件。"""

    def test_backslashes_and_md_suffix(self) -> None:
        self.assertTrue(note_links_to("[[读书\\旧笔记甲]]", OWN, OTHER))
        self.assertTrue(note_links_to("[[旧笔记甲.MD]]", OWN, OTHER))
        self.assertTrue(note_links_to("[那篇](读书\\旧笔记甲.Md)", OWN, OTHER))

    def test_attachments_do_not_count(self) -> None:
        self.assertFalse(note_links_to("![[旧笔记甲.png]]", OWN, "读书/旧笔记甲.png.md"))
        self.assertFalse(note_links_to("[[旧笔记甲.pdf]]", OWN, OTHER))
        self.assertFalse(note_links_to("[附件](旧笔记甲.jpeg)", OWN, OTHER))

    def test_numeric_or_md_extension_is_still_a_note(self) -> None:
        self.assertTrue(note_links_to("[[会议.2026]]", OWN, "读书/会议.2026.md"))
        self.assertTrue(note_links_to("[[笔记.v2.md]]", OWN, "读书/笔记.v2.md"))
        self.assertTrue(note_links_to("[[版本 1.5]]", OWN, "读书/版本 1.5.md"))


class TargetComparisonTests(unittest.TestCase):
    """第 1 节第 4 条：和 `other_path` 比。"""

    def test_name_only_target_matches_the_file_name(self) -> None:
        self.assertTrue(note_links_to("[[旧笔记甲]]", OWN, "深/很深/旧笔记甲.md"))
        self.assertTrue(note_links_to("[[旧笔记甲]]", OWN, "旧笔记甲.md"))
        self.assertFalse(note_links_to("[[旧笔记]]", OWN, OTHER))
        self.assertFalse(note_links_to("[[旧笔记甲乙]]", OWN, OTHER))

    def test_target_with_folders_matches_the_full_path_or_its_tail(self) -> None:
        self.assertTrue(note_links_to("[[读书/旧笔记甲]]", OWN, OTHER))
        self.assertTrue(note_links_to("[[很深/旧笔记甲]]", OWN, "读书/很深/旧笔记甲.md"))
        self.assertFalse(note_links_to("[[书/旧笔记甲]]", OWN, OTHER))  # 不是整段
        self.assertFalse(note_links_to("[[别处/旧笔记甲]]", OWN, OTHER))
        self.assertTrue(note_links_to("[那篇](读书/旧笔记甲.md)", OWN, OTHER))

    def test_unicode_nfc_and_case_insensitive(self) -> None:
        composed = "读书/Café 笔记.md"
        decomposed_link = "[[café 笔记]]"
        self.assertTrue(note_links_to(decomposed_link, OWN, composed))
        self.assertTrue(note_links_to("[[READING NOTE]]", OWN, "读书/Reading Note.md"))
        self.assertTrue(note_links_to("[[reading note]]", OWN, "读书/Reading Note.MD"))

    def test_relative_markdown_links_resolve_from_the_own_folder(self) -> None:
        self.assertTrue(note_links_to("[那篇](../读书/旧笔记甲.md)", OWN, OTHER))
        self.assertTrue(note_links_to("[那篇](./旧笔记甲.md)", "读书/另一篇.md", OTHER))
        self.assertTrue(note_links_to("[那篇](./子/../旧笔记甲.md)", "读书/另一篇.md", OTHER))
        self.assertFalse(note_links_to("[那篇](./旧笔记甲.md)", OWN, OTHER))  # 解析成 收件箱/旧笔记甲
        self.assertFalse(note_links_to("[那篇](../../读书/旧笔记甲.md)", OWN, OTHER))  # 出了库

    def test_root_markdown_links_resolve_from_the_vault_root(self) -> None:
        self.assertTrue(note_links_to("[那篇](/读书/旧笔记甲.md)", OWN, OTHER))
        self.assertFalse(note_links_to("[那篇](/旧笔记甲.md)", OWN, OTHER))  # 根目录下的同名笔记不是它
        self.assertTrue(note_links_to("[那篇](/旧笔记甲.md)", OWN, "旧笔记甲.md"))

    def test_link_to_a_different_note_is_not_a_link_to_this_one(self) -> None:
        self.assertFalse(note_links_to("[[别的笔记]] 和 [那篇](别的.md)", OWN, OTHER))
        self.assertFalse(note_links_to("没有链接的正文。", OWN, OTHER))
        self.assertFalse(note_links_to("", OWN, OTHER))


# ---------------------------------------------------------------- 第 2 节：is_diary_name


class DiaryNameTests(unittest.TestCase):
    def test_date_prefixes_count(self) -> None:
        for path in (
            "日记/2026-11-26.md",
            "日记/2026.11.26 周四.md",
            "日记/2026_11_26.md",
            "日记/20261126.md",
            "月报/2026-11 月报.md",
            "月报/2026年11月.md",
            "日记/2026年11月26日 周四.md",
            "周报/2026-W48.md",
            "日记/2026-1-5.md",
            "日记/2026年1月5日.md",
            "2026-11-26 随记.md",
            "周报/2026-W5.md",
        ):
            with self.subTest(path=path):
                self.assertTrue(is_diary_name(path))

    def test_other_names_do_not_count(self) -> None:
        for path in (
            "总结/2026年度总结.md",
            "读书/旧笔记甲.md",
            "2026-11/普通笔记.md",  # 只看文件名，不看文件夹
            "读书/第2026-11期.md",
            "读书/202611.md",
            "读书/2026.11 札记.md",  # 年加月只认 2026-11 和 2026年11月
            "读书/2026_11 札记.md",
            "读书/2026.11_26.md",  # 分隔符不一致
            "读书/２０２６-11-26.md",  # 全角数字
        ):
            with self.subTest(path=path):
                self.assertFalse(is_diary_name(path))


# ---------------------------------------------------------------- 第 2 节：apply_link_rules


def link(old: str, confidence: float | None = 0.8, *, new: str = OWN, linked: bool = False,
         relation: str = "link") -> LinkCandidate:
    return LinkCandidate(
        relation=relation, new_note_path=new, old_note_path=old, confidence=confidence, already_linked=linked
    )


def counts(result) -> tuple[int, int, int, int]:  # noqa: ANN001
    return (result.already_linked, result.low_confidence, result.diary, result.same_old_note)


class ApplyRulesTests(unittest.TestCase):
    def run_rules(self, candidates, min_confidence=DEFAULT_LINK_MIN_CONFIDENCE):  # noqa: ANN001
        result = apply_link_rules(candidates, min_confidence=min_confidence)
        self.assertEqual(len(result.keep), len(candidates))
        self.assertEqual(len(result.dropped_by), len(candidates))
        self.assertEqual(result.keep, tuple(rule is None for rule in result.dropped_by))
        return result

    def test_default_threshold_is_0_6(self) -> None:
        self.assertEqual(DEFAULT_LINK_MIN_CONFIDENCE, 0.6)

    def test_empty_input(self) -> None:
        result = self.run_rules([])
        self.assertEqual((result.keep, counts(result)), ((), (0, 0, 0, 0)))

    def test_non_link_relations_always_pass_and_are_not_counted(self) -> None:
        diary_new = "日记/2026-11-26.md"
        candidates = [
            link("日记/2026-11-01.md", 0.1, new=diary_new, linked=True, relation=relation)
            for relation in ("merge", "supersede", "none")
        ] + [link("日记/2026-11-01.md", None, new=diary_new, linked=True, relation="none")]
        result = self.run_rules(candidates)
        self.assertEqual(result.keep, (True, True, True, True))
        self.assertEqual(counts(result), (0, 0, 0, 0))

    def test_p1_already_linked(self) -> None:
        result = self.run_rules([link("a.md", linked=True), link("b.md", linked=False)])
        self.assertEqual(result.dropped_by, (RULE_ALREADY_LINKED, None))
        self.assertEqual(counts(result), (1, 0, 0, 0))

    def test_p2_low_confidence(self) -> None:
        result = self.run_rules([link("a.md", 0.59), link("b.md", 0.6), link("c.md", None), link("d.md", 0.9)])
        self.assertEqual(result.dropped_by, (RULE_LOW_CONFIDENCE, None, RULE_LOW_CONFIDENCE, None))
        self.assertEqual(counts(result), (0, 2, 0, 0))

    def test_p2_threshold_zero_skips_the_rule_even_for_missing_confidence(self) -> None:
        result = self.run_rules([link("a.md", 0.0), link("b.md", None), link("c.md", 0.01)], min_confidence=0)
        self.assertEqual(result.keep, (True, True, True))
        self.assertEqual(counts(result), (0, 0, 0, 0))

    def test_p2_other_thresholds(self) -> None:
        result = self.run_rules([link("a.md", 0.7), link("b.md", 0.8)], min_confidence=0.8)
        self.assertEqual(result.dropped_by, (RULE_LOW_CONFIDENCE, None))
        result = self.run_rules([link("a.md", 0.99), link("b.md", 1.0)], min_confidence=1)
        self.assertEqual(result.dropped_by, (RULE_LOW_CONFIDENCE, None))

    def test_p3_both_sides_date_named(self) -> None:
        diary_new = "日记/2026-11-26.md"
        result = self.run_rules([
            link("日记/2026-11-20.md", new=diary_new),
            link("读书/普通.md", new=diary_new),
            link("日记/2026-11-20.md", new="收件箱/普通.md"),
        ])
        self.assertEqual(result.dropped_by, (RULE_DIARY, None, None))
        self.assertEqual(counts(result), (0, 0, 1, 0))

    def test_p4_keeps_the_most_confident_link_per_old_note(self) -> None:
        result = self.run_rules([
            link("乙.md", 0.7),
            link("丙.md", 0.9),
            link("乙.md", 0.8),
            link("乙.md", 0.75),
        ])
        self.assertEqual(result.dropped_by, (RULE_SAME_OLD_NOTE, None, None, RULE_SAME_OLD_NOTE))
        self.assertEqual(counts(result), (0, 0, 0, 2))

    def test_p4_ties_keep_the_earlier_one_and_missing_confidence_ranks_last(self) -> None:
        result = self.run_rules([link("乙.md", 0.8), link("乙.md", 0.8)])
        self.assertEqual(result.dropped_by, (None, RULE_SAME_OLD_NOTE))
        result = self.run_rules([link("乙.md", None), link("乙.md", 0.0), link("乙.md", None)], min_confidence=0)
        self.assertEqual(result.dropped_by, (RULE_SAME_OLD_NOTE, None, RULE_SAME_OLD_NOTE))
        result = self.run_rules([link("乙.md", None), link("乙.md", None)], min_confidence=0)
        self.assertEqual(result.dropped_by, (None, RULE_SAME_OLD_NOTE))

    def test_p4_ignores_non_link_relations(self) -> None:
        result = self.run_rules([link("乙.md", 0.9, relation="merge"), link("乙.md", 0.7), link("乙.md", 0.2, relation="none")])
        self.assertEqual(result.keep, (True, True, True))

    def test_a_pair_is_counted_only_on_the_first_rule_it_hits(self) -> None:
        diary_new = "日记/2026-11-26.md"
        old = "日记/2026-11-01.md"
        result = self.run_rules([
            link(old, 0.1, new=diary_new, linked=True),  # P1 P2 P3 P4 → P1
            link(old, 0.1, new=diary_new),  # P2 P3 P4 → P2
            link(old, 0.9, new=diary_new),  # P3 P4 → P3
        ])
        self.assertEqual(result.dropped_by, (RULE_ALREADY_LINKED, RULE_LOW_CONFIDENCE, RULE_DIARY))
        self.assertEqual(counts(result), (1, 1, 1, 0))

    def test_pairs_dropped_by_earlier_rules_do_not_take_part_in_p4(self) -> None:
        result = self.run_rules([
            link("乙.md", 0.95, linked=True),
            link("乙.md", 0.5),
            link("乙.md", 0.7),
        ])
        self.assertEqual(result.dropped_by, (RULE_ALREADY_LINKED, RULE_LOW_CONFIDENCE, None))
        self.assertEqual(counts(result), (1, 1, 0, 0))

    def test_p4_drops_every_link_to_an_occupied_old_note(self) -> None:
        candidates = [
            link("乙.md", 0.95),
            link("丙.md", 0.7),
            link("乙.md", 0.8),
            link("丁.md", 0.9),
        ]
        result = apply_link_rules(candidates, min_confidence=0.6, occupied_old_notes=frozenset({"乙.md", "戊.md"}))
        self.assertEqual(result.dropped_by, (RULE_SAME_OLD_NOTE, None, RULE_SAME_OLD_NOTE, None))
        self.assertEqual(counts(result), (0, 0, 0, 2))

    def test_occupied_old_notes_do_not_touch_other_relations_or_earlier_rules(self) -> None:
        candidates = [
            link("乙.md", 0.9, relation="merge"),
            link("乙.md", 0.2, relation="none"),
            link("乙.md", 0.9, relation="supersede"),
            link("乙.md", 0.9, linked=True),  # P1 先命中
            link("乙.md", 0.3),  # P2 先命中
            link("丙.md", 0.7),
            link("丙.md", 0.8),  # 丙 不在集合里：照常每组留一个
        ]
        result = apply_link_rules(candidates, min_confidence=0.6, occupied_old_notes=frozenset({"乙.md"}))
        self.assertEqual(
            result.dropped_by,
            (None, None, None, RULE_ALREADY_LINKED, RULE_LOW_CONFIDENCE, RULE_SAME_OLD_NOTE, None),
        )
        self.assertEqual(counts(result), (1, 1, 0, 1))

    def test_without_occupied_old_notes_nothing_changes(self) -> None:
        candidates = [link("乙.md", 0.7), link("丙.md", 0.9), link("乙.md", 0.8), link("丁.md", 0.5)]
        default = apply_link_rules(candidates, min_confidence=0.6)
        self.assertEqual(apply_link_rules(candidates, min_confidence=0.6, occupied_old_notes=frozenset()), default)
        self.assertEqual(default.dropped_by, (RULE_SAME_OLD_NOTE, None, None, RULE_LOW_CONFIDENCE))
        with self.assertRaises(TypeError):
            apply_link_rules(candidates, 0.6, frozenset())  # type: ignore[misc] # 只能按名字传

    def test_relative_order_is_kept(self) -> None:
        candidates = [
            link("a.md", 0.9, relation="merge"),
            link("b.md", 0.5),
            link("c.md", 0.9),
            link("d.md", 0.2, relation="none"),
            link("c.md", 0.95),
            link("e.md", 0.7),
        ]
        result = self.run_rules(candidates)
        kept = [candidate.old_note_path for candidate, keep in zip(candidates, result.keep) if keep]
        self.assertEqual(kept, ["a.md", "d.md", "c.md", "e.md"])
        self.assertEqual(kept_confidences(candidates, result), [0.9, 0.2, 0.95, 0.7])

    def test_no_cap_on_the_number_of_links(self) -> None:
        candidates = [link(f"旧/{index}.md", 0.8) for index in range(12)]
        self.assertEqual(self.run_rules(candidates).keep, (True,) * 12)

    def test_invalid_threshold_raises(self) -> None:
        for value in (-0.1, 1.5, math.nan, math.inf, "0.6", None, True):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    apply_link_rules([link("a.md")], min_confidence=value)  # type: ignore[arg-type]


def kept_confidences(candidates, result) -> list:  # noqa: ANN001
    return [candidate.confidence for candidate, keep in zip(candidates, result.keep) if keep]


class HelperTests(unittest.TestCase):
    def test_check_min_confidence(self) -> None:
        self.assertEqual(check_min_confidence(0), 0.0)
        self.assertEqual(check_min_confidence(1), 1.0)
        self.assertEqual(check_min_confidence(0.6), 0.6)

    def test_min_confidence_pct_rounds_half_up(self) -> None:
        self.assertEqual(
            [min_confidence_pct(value) for value in (0, 0.6, 0.8, 1, 0.575, 0.625, 0.604, 0.005)],
            [0, 60, 80, 100, 58, 63, 60, 1],
        )
        with self.assertRaises(ValueError):
            min_confidence_pct(1.2)

    def test_is_low_confidence(self) -> None:
        self.assertTrue(is_low_confidence(None, 0.6))
        self.assertTrue(is_low_confidence(0.5999, 0.6))
        self.assertFalse(is_low_confidence(0.6, 0.6))
        self.assertFalse(is_low_confidence(None, 0))

    def test_same_old_note_drops_only_looks_at_the_given_indices(self) -> None:
        candidates = [link("乙.md", 0.9), link("乙.md", 0.5), link("乙.md", 0.7)]
        self.assertEqual(same_old_note_drops(candidates, [0, 1, 2]), [1, 2])
        self.assertEqual(same_old_note_drops(candidates, [1, 2]), [1])
        self.assertEqual(same_old_note_drops(candidates, []), [])


if __name__ == "__main__":
    unittest.main()
