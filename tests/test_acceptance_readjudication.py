"""M7 受理单晚到规格补录改判、幂等重试、拦截单作废与哈希链重封回归测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from lab_cas_query.api import LabCasQueryApplication
from lab_cas_query.core.reagent_vault_db import ReagentVaultDB, load_policy_config


SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestAcceptanceOrderReadjudication(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "readjudication.sqlite3"
        self.db = ReagentVaultDB(self.db_path)
        self.app = LabCasQueryApplication(
            db=self.db, policy=load_policy_config(), bootstrap_sample_lexicon=False
        )
        self.assertTrue(
            self.app.releases.publish_from_json_file(
                SAMPLE_DIR / "hazard_dict_v2.json", activate=True
            ).accepted
        )
        self.logits = [3.0, 0.5, -1.0]

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_unclear_spec_hold_then_500ml_supplement_releases_on_same_order(self) -> None:
        initial = self.app.execute_full_rewrite(
            raw_query="丙酮 分析纯",
            query_id="ORD-001",
            candidate_logits=self.logits,
        )
        self.assertEqual(initial["decision"]["verdict_action"], "REVIEW_HOLD")
        self.assertEqual(initial["ledger_entry"]["revision"], 0)

        revised = self.app.readjudicate_acceptance_order(
            query_id="ORD-001",
            supplement_query="丙酮 教学领用 分析纯 500mL",
            candidate_logits=self.logits,
        )
        self.assertEqual(revised["decision"]["verdict_action"], "ALLOW")
        self.assertTrue(revised["ledger_meta"]["is_revision"])
        # 同一受理单只有一条处置记录，entry_id 保持不变，修订号递增
        entries = self.app.ledger.list_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].entry_id, initial["ledger_entry"]["entry_id"])
        self.assertEqual(entries[0].revision, 1)
        # 原处置结论停用但依据快照仍可追溯
        history = entries[0].disposition_history
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["verdict_action"], "REVIEW_HOLD")
        self.assertIn("decision_snapshot", history[0])
        self.assertEqual(
            history[0]["decision_snapshot"]["conflict_report"]["winning_rule_id"],
            "R-SPEC-GATE-HOLD",
        )
        self.assertTrue(self.app.ledger.verify_integrity_chain().valid)

    def test_5l_whole_bottle_supplement_escalates_to_license(self) -> None:
        self.app.execute_full_rewrite(
            raw_query="丙酮 分析纯 500mL",
            query_id="ORD-002",
            candidate_logits=self.logits,
        )
        revised = self.app.readjudicate_acceptance_order(
            query_id="ORD-002",
            supplement_query="丙酮 分析纯 5L",
            candidate_logits=self.logits,
        )
        self.assertEqual(revised["decision"]["verdict_action"], "RESTRICT_LICENSE")
        self.assertEqual(
            revised["decision"]["conflict_report"]["winning_rule_id"], "R-PRE3-LIC"
        )
        entry = self.app.ledger.get_acceptance_order("ORD-002")
        self.assertEqual(entry.revision, 1)
        self.assertEqual([h["verdict_action"] for h in entry.disposition_history], ["ALLOW"])

    def test_same_order_retry_does_not_create_second_disposition_record(self) -> None:
        first = self.app.execute_full_rewrite(
            raw_query="丙酮 分析纯",
            query_id="ORD-003",
            candidate_logits=self.logits,
        )
        replay = self.app.execute_full_rewrite(
            raw_query="丙酮 分析纯",
            query_id="ORD-003",
            candidate_logits=self.logits,
        )
        self.assertTrue(replay["ledger_meta"]["is_idempotent_replay"])
        self.assertFalse(replay["ledger_meta"]["is_revision"])
        self.assertEqual(len(self.app.ledger.list_entries()), 1)
        self.assertEqual(
            first["ledger_entry"]["entry_id"], replay["ledger_entry"]["entry_id"]
        )
        # 改判后的同结论重试同样幂等
        self.app.readjudicate_acceptance_order(
            query_id="ORD-003",
            supplement_query="丙酮 分析纯 500mL",
            candidate_logits=self.logits,
        )
        replay_after = self.app.execute_full_rewrite(
            raw_query="丙酮 分析纯 500mL",
            query_id="ORD-003",
            candidate_logits=self.logits,
        )
        self.assertTrue(replay_after["ledger_meta"]["is_idempotent_replay"])
        self.assertEqual(len(self.app.ledger.list_entries()), 1)
        self.assertEqual(self.app.ledger.get_acceptance_order("ORD-003").revision, 1)

    def test_block_ticket_revoked_but_remains_traceable_after_readjudication(self) -> None:
        blocked = self.app.execute_full_rewrite(
            raw_query="三氯甲烷 99.5% 500mL",
            query_id="ORD-004",
            candidate_logits=[3.2, 0.3, -1.1],
        )
        self.assertTrue(blocked["decision"]["is_blocked"])
        original_ticket_id = blocked["block_ticket"]["ticket_id"]

        revised = self.app.readjudicate_acceptance_order(
            query_id="ORD-004",
            supplement_query="无水乙醇 AR 99.5% 500mL",
            candidate_logits=[3.2, 0.4, -1.0],
        )
        self.assertEqual(revised["decision"]["verdict_action"], "ALLOW")
        self.assertEqual(len(revised["ledger_meta"]["revoked_tickets"]), 1)
        self.assertEqual(
            revised["ledger_meta"]["revoked_tickets"][0]["ticket_id"], original_ticket_id
        )

        all_tickets = self.app.ledger.list_block_tickets()
        effective = self.app.ledger.list_block_tickets(status="EFFECTIVE")
        revoked = self.app.ledger.list_block_tickets(status="REVOKED")
        self.assertEqual(len(all_tickets), 1)
        self.assertEqual(len(effective), 0)
        self.assertEqual(len(revoked), 1)
        self.assertEqual(revoked[0].ticket_id, original_ticket_id)
        self.assertEqual(revoked[0].status, "REVOKED")
        self.assertTrue(revoked[0].revoked_at)
        # 当前台账不再计拦截，但历史拦截单仍保留可对账
        summary = self.app.ledger.get_summary()
        self.assertEqual(summary.ticket_count, 1)
        self.assertEqual(summary.effective_ticket_count, 0)
        self.assertEqual(summary.revoked_ticket_count, 1)
        self.assertTrue(summary.chain_valid)

    def test_chain_reseals_across_multiple_revisions_and_entries(self) -> None:
        self.app.execute_full_rewrite(raw_query="无水乙醇 AR 500mL", query_id="ORD-A", candidate_logits=self.logits)
        self.app.execute_full_rewrite(raw_query="丙酮 分析纯", query_id="ORD-B", candidate_logits=self.logits)
        self.app.readjudicate_acceptance_order(
            query_id="ORD-B", supplement_query="丙酮 分析纯 500mL", candidate_logits=self.logits
        )
        self.app.readjudicate_acceptance_order(
            query_id="ORD-B", supplement_query="丙酮 分析纯 5L", candidate_logits=self.logits
        )
        chain = self.app.ledger.verify_integrity_chain()
        self.assertTrue(chain.valid)
        self.assertEqual(chain.checked_entries, 2)
        order_b = self.app.ledger.get_acceptance_order("ORD-B")
        self.assertEqual(order_b.revision, 2)
        self.assertEqual(
            [h["verdict_action"] for h in order_b.disposition_history],
            ["REVIEW_HOLD", "ALLOW"],
        )

    def test_readjudicate_unknown_order_raises_lookup_error(self) -> None:
        with self.assertRaises(LookupError):
            self.app.readjudicate_acceptance_order(
                query_id="ORD-MISSING",
                supplement_query="丙酮 分析纯 500mL",
                candidate_logits=self.logits,
            )


if __name__ == "__main__":
    unittest.main()
