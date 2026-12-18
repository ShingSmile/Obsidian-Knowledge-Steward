from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config import get_settings
from app.contracts.writeback import (
    API_VERSION,
    NextStepResponse,
    ProposalDecisionResponse,
    RelationProposalListResponse,
    StepAckResponse,
    UnconfirmedStepsResponse,
)
from app.indexing.store import SCHEMA_VERSION, connect_sqlite, initialize_index_db
from app.main import app
from app.writeback.store import save_relation_proposal
from tests.test_writeback_service import NOTE_TEXTS, standard_builder, write_notes, written_fp


class RelationApiTests(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        root = Path(temp_dir.name)
        self.vault = root / "vault"
        write_notes(self.vault, NOTE_TEXTS)
        # 接口在导入时就取了全局 settings：换成指向临时目录的设置，不碰 data/knowledge_steward.sqlite3。
        self.settings = replace(
            get_settings(),
            data_dir=root / "data",
            index_db_path=root / "data" / "knowledge_steward.sqlite3",
            ask_runtime_trace_path=root / "data" / "traces" / "ask_runtime.jsonl",
            vault_dir=self.vault,
            sample_vault_dir=self.vault,
        )
        patcher = patch("app.main.settings", self.settings)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(app)

        self.proposal = standard_builder("prop_api").build()
        db_path = initialize_index_db(self.settings.index_db_path, settings=self.settings)
        connection = connect_sqlite(db_path)
        try:
            with connection:
                save_relation_proposal(connection, proposal=self.proposal, thread_id="job_api")
        finally:
            connection.close()
        self.link_id, self.merge_id, self.supersede_id, self.none_id = (
            item.item_id for item in self.proposal.items
        )

    def decision_body(self, **overrides) -> dict:
        decisions = {
            self.link_id: {"item_id": self.link_id, "decision": "approve", "draft_edited": "改过的说明",
                           "decision_ms": 900},
            self.merge_id: {"item_id": self.merge_id, "decision": "approve"},
            self.supersede_id: {"item_id": self.supersede_id, "decision": "approve", "decision_ms": 300},
        }
        decisions.update(overrides)
        return {"reviewer": "human", "decisions": list(decisions.values())}

    def audit_count(self) -> int:
        connection = connect_sqlite(self.settings.index_db_path)
        try:
            return connection.execute("SELECT COUNT(*) FROM audit_log;").fetchone()[0]
        finally:
            connection.close()

    def test_list_decide_dispatch_ack_until_done(self) -> None:
        listed = self.client.get("/relation/proposals", params={"status": "pending"})
        self.assertEqual(listed.status_code, 200)
        proposals = RelationProposalListResponse.model_validate(listed.json()).proposals
        self.assertEqual([p.proposal_id for p in proposals], ["prop_api"])
        self.assertEqual(len(proposals[0].items), 4)

        decided = self.client.post("/relation/proposals/prop_api/decision", json=self.decision_body())
        self.assertEqual(decided.status_code, 200)
        decision = ProposalDecisionResponse.model_validate(decided.json())
        self.assertEqual(decision.proposal_status.value, "executing")
        # 重复提交同样的决定：同样的结果。
        again = self.client.post("/relation/proposals/prop_api/decision", json=self.decision_body())
        self.assertEqual((again.status_code, again.json()), (200, decided.json()))

        seen_paths: list[str] = []
        while True:
            response = self.client.post("/relation/proposals/prop_api/next-step")
            self.assertEqual(response.status_code, 200)
            next_step = NextStepResponse.model_validate(response.json())
            if next_step.step is None:
                break
            step = next_step.step
            seen_paths.append(step.note_path)
            unconfirmed = self.client.get("/relation/steps/unconfirmed")
            self.assertEqual(unconfirmed.status_code, 200)
            self.assertEqual(UnconfirmedStepsResponse.model_validate(unconfirmed.json()).steps, [step])
            acked = self.client.post(
                f"/relation/steps/{step.step_id}/ack",
                json={"outcome": "applied", "observed_fingerprint": step.base_fingerprint,
                      "after_fingerprint": written_fp(step.step_id)},
            )
            self.assertEqual(acked.status_code, 200)
            self.assertEqual(StepAckResponse.model_validate(acked.json()).step_status.value, "applied")

        self.assertEqual(next_step.proposal_status.value, "done")
        self.assertEqual(seen_paths, ["archive/旧复盘.md", "notes/复盘方法.md", "notes/指标.md", "inbox/新想法.md"])
        self.assertEqual(self.client.get("/relation/steps/unconfirmed").json(), {"steps": []})
        done = self.client.get("/relation/proposals", params={"status": "done"}).json()["proposals"]
        self.assertEqual([p["proposal_id"] for p in done], ["prop_api"])
        self.assertEqual({item["status"] for item in done[0]["items"]}, {"applied", "recorded"})
        self.assertEqual(self.audit_count(), 1 + len(seen_paths))

    def test_errors_map_to_404_409_and_400(self) -> None:
        missing = self.client.post("/relation/proposals/prop_missing/decision", json={"decisions": []})
        self.assertEqual(missing.status_code, 404)
        missing_step = self.client.post("/relation/steps/step_missing/ack", json={"outcome": "stale"})
        self.assertEqual(missing_step.status_code, 404)

        pending_next = self.client.post("/relation/proposals/prop_api/next-step")
        self.assertEqual(pending_next.status_code, 409)

        bad_draft = self.client.post(
            "/relation/proposals/prop_api/decision",
            json=self.decision_body(**{self.link_id: {"item_id": self.link_id, "decision": "approve",
                                                      "draft_edited": "两行\n说明"}}),
        )
        self.assertEqual(bad_draft.status_code, 400)
        self.assertIn("draft_link_multiline", bad_draft.json()["detail"])
        not_covering = self.client.post(
            "/relation/proposals/prop_api/decision",
            json={"decisions": [{"item_id": self.link_id, "decision": "approve"}]},
        )
        self.assertEqual(not_covering.status_code, 400)
        bad_status = self.client.get("/relation/proposals", params={"status": "waiting"})
        self.assertEqual(bad_status.status_code, 400)
        self.assertEqual(self.audit_count(), 0)

        self.assertEqual(
            self.client.post("/relation/proposals/prop_api/decision", json=self.decision_body()).status_code, 200
        )
        other = self.client.post(
            "/relation/proposals/prop_api/decision",
            json=self.decision_body(**{self.merge_id: {"item_id": self.merge_id, "decision": "reject"}}),
        )
        self.assertEqual(other.status_code, 409)

        step = self.client.post("/relation/proposals/prop_api/next-step").json()["step"]
        no_after = self.client.post(f"/relation/steps/{step['step_id']}/ack",
                                    json={"outcome": "applied", "observed_fingerprint": step["base_fingerprint"]})
        self.assertEqual(no_after.status_code, 400)
        self.assertIn("applied_needs_after_fingerprint", no_after.json()["detail"])
        stale = self.client.post(f"/relation/steps/{step['step_id']}/ack", json={"outcome": "stale"})
        self.assertEqual(stale.status_code, 200)
        conflicting = self.client.post(
            f"/relation/steps/{step['step_id']}/ack",
            json={"outcome": "applied", "after_fingerprint": written_fp("x")},
        )
        self.assertEqual(conflicting.status_code, 409)
        # 请求体形状不对时是 FastAPI 自己的 422（和其他接口一样），不进编排层。
        malformed = self.client.post(f"/relation/steps/{step['step_id']}/ack", json={"outcome": "maybe"})
        self.assertEqual(malformed.status_code, 422)

    def test_health_reports_api_and_schema_versions_and_vault_dir(self) -> None:
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["api_version"], API_VERSION)
        self.assertEqual(body["api_version"], 2)
        self.assertEqual(body["schema_version"], SCHEMA_VERSION)
        self.assertEqual(body["vault_dir"], str(self.vault))
        self.assertEqual(json.loads(response.content)["status"], "ok")

    def test_health_is_ok_with_zero_notes_when_vault_dir_is_missing(self) -> None:
        # 仓库不再自带 sample_vault：库目录不存在时健康检查照常返回，笔记数是 0。
        missing = self.vault.parent / "sample_vault"
        self.assertFalse(missing.exists())
        with patch("app.main.settings", replace(self.settings, sample_vault_dir=missing, vault_dir=missing)):
            response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["sample_vault"]["path"], str(missing))
        self.assertEqual(body["sample_vault"]["note_count"], 0)
        self.assertEqual(body["vault_dir"], str(missing))


if __name__ == "__main__":
    unittest.main()
