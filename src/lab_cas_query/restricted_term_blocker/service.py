"""M5 易制毒/剧毒管控拦截与 OOD 拒识公开服务。"""

from __future__ import annotations

from typing import Mapping, Sequence

from lab_cas_query.cas_synonym_cluster.contracts import CasResolutionResult
from lab_cas_query.hazard_dict_release.contracts import HazardRuleEntry, LexiconRelease
from lab_cas_query.purity_slot_binder.contracts import PurityBindingResult

from .contracts import BlockDecision, CalibrationSummary, RuleConflictReport, SpecGateAssessment
from .precursor_rule_arbiter import (
    BLOCKING_ACTIONS,
    arbitrate_control_rules,
    compute_expected_calibration_error,
    evaluate_ood_guard,
    fit_temperature_scaler,
)
from .spec_gate_engine import HOLD_RULE_ID, evaluate_spec_gate


class RestrictedTermBlockerService:
    """基于当前激活危化品词典执行管控规则显式裁决、规格门控与 OOD 未知化学词拒识。"""

    def __init__(
        self,
        temperature: float = 1.65,
        ood_energy_threshold: float = -1.45,
        ood_similarity_floor: float = 0.28,
        action_ranks: Mapping[str, int] | None = None,
        spec_binding_confidence_floor: float = 0.45,
    ) -> None:
        self.temperature = float(temperature)
        self.ood_energy_threshold = float(ood_energy_threshold)
        self.ood_similarity_floor = float(ood_similarity_floor)
        self.action_ranks = dict(action_ranks) if action_ranks else None
        self.spec_binding_confidence_floor = float(spec_binding_confidence_floor)

    def arbitrate_rules(
        self,
        rules: Sequence[HazardRuleEntry],
    ) -> tuple[HazardRuleEntry | None, RuleConflictReport]:
        """独立执行多规则显式优先级裁决并输出冲突明细。"""
        return arbitrate_control_rules(rules, action_ranks=self.action_ranks)

    def calibrate_temperature(
        self,
        logits_batch: Sequence[Sequence[float]],
        true_labels: Sequence[int],
        num_bins: int = 10,
    ) -> CalibrationSummary:
        """在验证集上拟合温度缩放系数并返回校准前后 ECE 对比。"""
        return fit_temperature_scaler(logits_batch, true_labels, num_bins=num_bins)

    def measure_ece(
        self,
        logits_batch: Sequence[Sequence[float]],
        true_labels: Sequence[int],
        temperature: float = 1.0,
    ) -> float:
        return compute_expected_calibration_error(logits_batch, true_labels, temperature=temperature)

    def _build_hold_decision(
        self,
        resolution: CasResolutionResult,
        release: LexiconRelease,
        hazard_class: str,
        canonical_name: str | None,
        spec: SpecGateAssessment,
        ood,
    ) -> BlockDecision:
        """规格证据无法核实条件化白名单时挂起人工复核，避免一律拦截或直接放行。"""
        hold_rule = HazardRuleEntry(
            rule_id=HOLD_RULE_ID,
            action="REVIEW_HOLD",
            priority=0,
            category="SPEC_GATE_HOLD",
            reason="条件化白名单规格证据无法核实，挂起人工补充包装/等级/置信度复核",
        )
        _, conflict_report = arbitrate_control_rules((hold_rule,), action_ranks=self.action_ranks)
        reason = (
            "规格证据不足无法核实白名单适用性，转人工复核："
            + "|".join(spec.reason_codes)
        )
        return BlockDecision(
            raw_query=resolution.raw_query,
            lexicon_version=release.version,
            lexicon_digest=release.digest,
            canonical_cas=resolution.canonical_cas,
            canonical_name=canonical_name,
            hazard_class=hazard_class,
            verdict_action="REVIEW_HOLD",
            is_blocked=False,
            is_ood=False,
            reason=reason,
            conflict_report=conflict_report,
            ood_assessment=ood,
            spec_assessment=spec,
        )

    def evaluate_query(
        self,
        resolution: CasResolutionResult,
        release: LexiconRelease,
        purity_binding: PurityBindingResult | None = None,
        candidate_logits: Sequence[float] | None = None,
    ) -> BlockDecision:
        """对归约后的化学实体结合激活词典规则、规格门控与 OOD 门限输出最终裁决。"""
        logits = (
            tuple(float(x) for x in candidate_logits)
            if candidate_logits is not None
            else (purity_binding.fusion_metrics.raw_logits if purity_binding else (0.0,))
        )
        ood = evaluate_ood_guard(
            logits=logits,
            lexicon_similarity=resolution.best_similarity,
            resolved=resolution.resolved,
            temperature=self.temperature,
            ood_energy_threshold=self.ood_energy_threshold,
            ood_similarity_floor=self.ood_similarity_floor,
        )

        if ood.is_ood:
            _, empty_conflict = arbitrate_control_rules((), action_ranks=self.action_ranks)
            return BlockDecision(
                raw_query=resolution.raw_query,
                lexicon_version=release.version,
                lexicon_digest=release.digest,
                canonical_cas=resolution.canonical_cas,
                canonical_name=resolution.canonical_name,
                hazard_class="UNKNOWN_OOD",
                verdict_action="OOD_REJECTED",
                is_blocked=True,
                is_ood=True,
                reason=f"OOD拒识：{ood.abstain_reason}",
                conflict_report=empty_conflict,
                ood_assessment=ood,
            )

        compound_map = release.compound_by_cas()
        entry = compound_map.get(resolution.canonical_cas or "")
        rules = entry.control_rules if entry is not None else ()
        hazard_class = entry.hazard_class if entry is not None else "UNCLASSIFIED"
        canonical_name = entry.canonical_name if entry is not None else resolution.canonical_name

        spec = evaluate_spec_gate(
            rules=rules,
            binding=purity_binding,
            default_confidence_floor=self.spec_binding_confidence_floor,
        )

        if spec.has_conditional_rules:
            conditional_ids = {item.rule_id for item in spec.rule_eligibilities}
            eligible_ids = {
                item.rule_id for item in spec.rule_eligibilities if item.status == "ELIGIBLE"
            }
            if spec.hold_required:
                return self._build_hold_decision(
                    resolution=resolution,
                    release=release,
                    hazard_class=hazard_class,
                    canonical_name=canonical_name,
                    spec=spec,
                    ood=ood,
                )
            if eligible_ids:
                # 可核实且满足白名单门槛：仅保留命中的条件化豁免规则参与裁决，
                # 硬性禁搜/禁购规则（BLOCK_*）始终保留，不被豁免覆盖。
                arbitration_pool = tuple(
                    rule
                    for rule in rules
                    if rule.rule_id in eligible_ids
                    or (rule.rule_id not in conditional_ids and rule.action.upper() in BLOCKING_ACTIONS)
                )
            else:
                # 条件化规则全部可核实但不满足门槛：剔除条件化规则，回落基线管控。
                arbitration_pool = tuple(rule for rule in rules if rule.rule_id not in conditional_ids)
        else:
            arbitration_pool = tuple(rules)

        winner, conflict_report = arbitrate_control_rules(
            arbitration_pool, action_ranks=self.action_ranks
        )
        action = winner.action.upper() if winner is not None else "ALLOW"
        is_blocked = action in BLOCKING_ACTIONS
        reason = winner.reason if winner is not None else "词典未配置拦截规则，允许标准检索"

        return BlockDecision(
            raw_query=resolution.raw_query,
            lexicon_version=release.version,
            lexicon_digest=release.digest,
            canonical_cas=resolution.canonical_cas,
            canonical_name=canonical_name,
            hazard_class=hazard_class,
            verdict_action=action,
            is_blocked=is_blocked,
            is_ood=False,
            reason=reason,
            conflict_report=conflict_report,
            ood_assessment=ood,
            spec_assessment=spec,
        )
