from __future__ import annotations

import unittest

from app.context.render import (
    ASK_GROUNDED_ANSWER_PROMPT_VERSION,
    render_grounded_answer_prompt,
)
from app.contracts.workflow import (
    ContextBundle,
    ContextEvidenceItem,
    WorkflowAction,
)


class ContextRenderTests(unittest.TestCase):
    def test_grounded_answer_prompt_constrains_enumeration_synthesis(self) -> None:
        bundle = ContextBundle(
            user_intent="这些项目风险有哪些？",
            workflow_action=WorkflowAction.ASK_QA,
            evidence_items=[
                ContextEvidenceItem(
                    source_path="Daily.md",
                    chunk_id="chunk-1",
                    heading_path="Daily > Risks",
                    text="风险 A；风险 B",
                    score=1.0,
                    source_kind="retrieval",
                )
            ],
            tool_results=[],
            allowed_tool_names=[],
            token_budget=1200,
        )

        prompt = render_grounded_answer_prompt(bundle)

        self.assertEqual(
            ASK_GROUNDED_ANSWER_PROMPT_VERSION,
            "2026-05-02-grounded-v2",
        )
        self.assertIn("枚举型内容", prompt)
        self.assertIn("优先逐条摘录所有相关证据", prompt)
        self.assertIn("不要自行合并、取舍", prompt)
        self.assertIn("不是替用户裁决最终结论", prompt)

    def test_grounded_answer_prompt_uses_local_heading_when_available(self) -> None:
        bundle = ContextBundle(
            user_intent="第二个兄弟标题写了什么？",
            workflow_action=WorkflowAction.ASK_QA,
            evidence_items=[
                ContextEvidenceItem(
                    source_path="Roadmap.md",
                    chunk_id="chunk-1",
                    heading_path="Roadmap > First",
                    local_heading_path="Roadmap > Second",
                    text="second sibling evidence",
                    score=1.0,
                    source_kind="retrieval",
                )
            ],
            tool_results=[],
            allowed_tool_names=[],
            token_budget=1200,
        )

        prompt = render_grounded_answer_prompt(bundle)

        self.assertIn("heading_path: Roadmap > Second", prompt)
        self.assertNotIn("heading_path: Roadmap > First", prompt)


if __name__ == "__main__":
    unittest.main()
