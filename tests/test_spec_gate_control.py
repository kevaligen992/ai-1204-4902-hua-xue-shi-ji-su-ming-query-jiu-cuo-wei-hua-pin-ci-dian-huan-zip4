"""M5 条件化白名单规格门控（包装/等级/绑定置信度）与三分支裁决回归测试。"""

from __future__ import annotations

import unittest
from pathlib import Path

from lab_cas_query.cas_synonym_cluster import CasSynonymClusterService
from lab_cas_query.chem_span_parser import ChemSpanParserService
from lab_cas_query.core.reagent_vault_db import ReagentVaultDB
from lab_cas_query.hazard_dict_release import HazardDictReleaseService
from lab_cas_query.purity_slot_binder import PuritySlotBinderService
from lab_cas_query.restricted_term_blocker import RestrictedTermBlockerService


SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"
ACETONE_CAS = "67-64-1"
DEFAULT_LOGITS = [3.0, 0.5, -1.0]


class TestSpecGateControl(unittest.TestCase):
    def setUp(self) -> None:
        self.db = ReagentVaultDB(":memory:")
        self.releases = HazardDictReleaseService(self.db)
        self.releases.publish_from_json_file(SAMPLE_DIR / "hazard_dict_v2.json", activate=True)
        self.release = self.releases.get_active_release()
        self.parser = ChemSpanParserService()
        self.clusters = CasSynonymClusterService()
        self.binder = PuritySlotBinderService()
        self.blocker = RestrictedTermBlockerService(spec_binding_confidence_floor=0.45)

    def tearDown(self) -> None:
        self.db.close()

    def _decide(self, query: str, logits=None):
        parsed = self.parser.parse_query(query)
        resolution = self.clusters.resolve_parsed_query(parsed, self.release)
        binding = self.binder.bind_slots(parsed, candidate_logits=logits or DEFAULT_LOGITS)
        decision = self.blocker.evaluate_query(
            resolution=resolution,
            release=self.release,
            purity_binding=binding,
            candidate_logits=logits or DEFAULT_LOGITS,
        )
        return decision, binding

    def test_teaching_500ml_acetone_released_by_conditional_allowlist(self) -> None:
        """500mL 教学领用且等级/置信度可核实：白名单规则 ELIGIBLE，覆盖易制毒许可要求放行。"""
        decision, _ = self._decide("丙酮 教学领用 分析纯 500mL")
        self.assertEqual(decision.canonical_cas, ACETONE_CAS)
        self.assertEqual(decision.verdict_action, "ALLOW")
        self.assertFalse(decision.is_blocked)
        self.assertEqual(decision.conflict_report.winning_rule_id, "R-LAB-ALLOW-MICRO")
        spec = decision.spec_assessment
        self.assertIsNotNone(spec)
        self.assertTrue(spec.resolved)
        self.assertFalse(spec.hold_required)
        self.assertEqual(spec.packaging_value, 500.0)
        self.assertEqual(spec.packaging_unit, "mL")
        self.assertEqual(spec.rule_eligibilities[0].status, "ELIGIBLE")

    def test_half_liter_equivalent_normalized_to_500ml(self) -> None:
        """0.5L 必须归一到 500mL 后与 1000mL 门槛同尺度比较并放行。"""
        decision, _ = self._decide("丙酮 分析纯 0.5L")
        self.assertEqual(decision.verdict_action, "ALLOW")
        self.assertEqual(decision.spec_assessment.packaging_value, 500.0)

    def test_whole_bottle_5l_acetone_still_requires_license(self) -> None:
        """5L 整瓶采购超出白名单包装上限：白名单 INELIGIBLE，回落基线 RESTRICT_LICENSE。"""
        decision, _ = self._decide("丙酮 分析纯 5L")
        self.assertEqual(decision.verdict_action, "RESTRICT_LICENSE")
        self.assertFalse(decision.is_blocked)
        self.assertEqual(decision.conflict_report.winning_rule_id, "R-PRE3-LIC")
        spec = decision.spec_assessment
        self.assertEqual(spec.rule_eligibilities[0].status, "INELIGIBLE")
        self.assertTrue(any("PACKAGING_EXCEEDS_ALLOWLIST" in code for code in spec.reason_codes))
        # 被剔除的条件化规则不得出现在实际裁决池中
        self.assertNotIn("R-LAB-ALLOW-MICRO", decision.conflict_report.winning_rule_id)

    def test_missing_packaging_holds_instead_of_blanket_block_or_release(self) -> None:
        """规格没写清时既不一律拦截也不直接放行：转 REVIEW_HOLD 人工复核。"""
        decision, _ = self._decide("丙酮 分析纯")
        self.assertEqual(decision.verdict_action, "REVIEW_HOLD")
        self.assertFalse(decision.is_blocked)
        self.assertEqual(decision.conflict_report.winning_rule_id, "R-SPEC-GATE-HOLD")
        self.assertTrue(decision.spec_assessment.hold_required)
        self.assertIn("PACKAGING_SPEC_UNVERIFIABLE", decision.spec_assessment.reason_codes)

    def test_unverified_grade_holds(self) -> None:
        """包装可核实但等级缺失：白名单门槛无法核实，挂起而非放行整瓶采购。"""
        decision, _ = self._decide("丙酮 500mL")
        self.assertEqual(decision.verdict_action, "REVIEW_HOLD")
        self.assertIn("GRADE_SPEC_UNVERIFIABLE", decision.spec_assessment.reason_codes)

    def test_grade_outside_allowlist_is_ineligible(self) -> None:
        """等级可核实但不在规则允许集合：INELIGIBLE，原因码显式记录越界等级。"""
        from lab_cas_query.hazard_dict_release import HazardRuleEntry
        from lab_cas_query.hazard_dict_release.contracts import RuleConditions
        from lab_cas_query.restricted_term_blocker.spec_gate_engine import evaluate_rule_conditions

        parsed = self.parser.parse_query("丙酮 化学纯 500mL")
        binding = self.binder.bind_slots(parsed, candidate_logits=DEFAULT_LOGITS)
        strict_rule = HazardRuleEntry(
            rule_id="R-STRICT-GRADE",
            action="ALLOW",
            priority=20,
            category="LAB_ALLOWLIST",
            reason="仅 GR 等级教学白名单",
            conditions=RuleConditions(
                max_packaging_value=1000.0,
                packaging_unit="mL",
                allowed_grades=("GR",),
                binding_confidence_floor=0.45,
            ),
        )
        result = evaluate_rule_conditions(strict_rule, binding, default_confidence_floor=0.45)
        self.assertEqual(result.status, "INELIGIBLE")
        self.assertTrue(any("GRADE_OUTSIDE_ALLOWLIST" in code for code in result.reason_codes))
        self.assertEqual(result.grades, ("CP",))
        # CP 在样例词典白名单（含 CP）内仍可放行
        decision, _ = self._decide("丙酮 化学纯 500mL")
        self.assertEqual(decision.verdict_action, "ALLOW")

    def test_low_binding_confidence_triggers_hold(self) -> None:
        """槽位绑定置信度低于门槛：证据不可信，挂起人工核实。"""
        decision, binding = self._decide("丙酮 分析纯 500mL", logits=[0.0, 0.0, 0.0])
        self.assertLess(binding.fusion_metrics.top_confidence, 0.45)
        self.assertEqual(decision.verdict_action, "REVIEW_HOLD")
        self.assertTrue(
            any("BINDING_CONFIDENCE_BELOW_FLOOR" in code for code in decision.spec_assessment.reason_codes)
        )

    def test_mass_unit_mismatch_is_unverifiable_not_released(self) -> None:
        """克级包装无法与毫升容量门槛比较：按不可核实挂起，防止维度混淆放行。"""
        decision, _ = self._decide("丙酮 分析纯 100g")
        self.assertEqual(decision.verdict_action, "REVIEW_HOLD")
        self.assertIn("PACKAGING_SPEC_UNVERIFIABLE", decision.spec_assessment.reason_codes)

    def test_non_conditional_compound_keeps_legacy_arbitration(self) -> None:
        """无条件化规则的试剂（高锰酸钾）仍走原显式优先级全序裁决。"""
        parsed = self.parser.parse_query("高锰酸钾 100g")
        resolution = self.clusters.resolve_parsed_query(parsed, self.release)
        binding = self.binder.bind_slots(parsed, candidate_logits=[3.5, 0.2, -1.2])
        decision = self.blocker.evaluate_query(
            resolution=resolution,
            release=self.release,
            purity_binding=binding,
            candidate_logits=[3.5, 0.2, -1.2],
        )
        self.assertEqual(decision.verdict_action, "BLOCK_PRECURSOR")
        self.assertTrue(decision.is_blocked)
        self.assertIsNotNone(decision.spec_assessment)
        self.assertFalse(decision.spec_assessment.has_conditional_rules)

    def test_spec_gate_is_deterministic_across_repeated_evaluation(self) -> None:
        """重复评估同一查询，门控结论与序列化结果必须严格一致。"""
        first, _ = self._decide("丙酮 分析纯 500mL")
        second, _ = self._decide("丙酮 分析纯 500mL")
        self.assertEqual(first.to_dict(), second.to_dict())


if __name__ == "__main__":
    unittest.main()
