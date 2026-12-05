"""条件化白名单/管控规则的规格门控评估引擎。

基于可核实的包装量、等级与槽位绑定置信度，对附带 ``RuleConditions`` 的规则判定
``ELIGIBLE``（证据满足豁免门槛）、``INELIGIBLE``（证据可核实但超出门槛）或
``UNVERIFIABLE``（证据缺失/置信不足，无法核实）。
"""

from __future__ import annotations

from typing import Sequence

from lab_cas_query.hazard_dict_release.contracts import HazardRuleEntry, RuleConditions
from lab_cas_query.purity_slot_binder.contracts import PurityBindingResult, PuritySpecSlot

from .contracts import RuleEligibility, SpecGateAssessment

# 统一归一到毫升（mL）与克（g），保证 500mL/0.5L/5L 可同尺度比较。
VOLUME_TO_ML: dict[str, float] = {
    "ML": 1.0,
    "μL": 0.001,
    "UL": 0.001,
    "L": 1000.0,
}
MASS_TO_G: dict[str, float] = {
    "MG": 0.001,
    "G": 1.0,
    "KG": 1000.0,
}

HOLD_RULE_ID = "R-SPEC-GATE-HOLD"


def normalize_packaging_to_ml(value: float, unit: str) -> float | None:
    factor = VOLUME_TO_ML.get(unit.strip().upper())
    if factor is None:
        return None
    return float(value) * factor


def normalize_mass_to_g(value: float, unit: str) -> float | None:
    factor = MASS_TO_G.get(unit.strip().upper())
    if factor is None:
        return None
    return float(value) * factor


def _collect_packaging_slots(binding: PurityBindingResult | None) -> tuple[PuritySpecSlot, ...]:
    if binding is None:
        return ()
    return tuple(slot for slot in binding.slots if slot.slot_type == "PACKAGING")


def _packaging_evidence(
    binding: PurityBindingResult | None,
) -> tuple[float | None, str | None, bool]:
    """返回 (归一化 mL 包装量, 原始单位, 是否可核实为容量包装)。"""
    slots = _collect_packaging_slots(binding)
    if not slots:
        return None, None, False
    slot = slots[0]
    if slot.numeric_value is None or not slot.unit:
        return None, slot.unit or None, False
    norm_ml = normalize_packaging_to_ml(slot.numeric_value, slot.unit)
    if norm_ml is None:
        # 非容量单位（如 g/kg）无法与容量门槛比较，视为不可核实而非放行。
        return None, slot.unit, False
    return norm_ml, slot.unit, True


def _attachment_confidence_for_slot(binding: PurityBindingResult | None, slot: PuritySpecSlot) -> float | None:
    for evidence in binding.evidence if binding is not None else ():
        if evidence.slot_type == slot.slot_type and evidence.canonical_value == slot.canonical_value:
            return float(evidence.attachment_prob)
    return None


def evaluate_rule_conditions(
    rule: HazardRuleEntry,
    binding: PurityBindingResult | None,
    default_confidence_floor: float,
) -> RuleEligibility:
    """按包装量、等级与绑定置信度三道可核实门槛评估单条条件化规则。"""
    conditions: RuleConditions = rule.conditions
    reason_codes: list[str] = []
    grades = tuple(binding.grades) if binding is not None else ()
    confidence = (
        float(binding.fusion_metrics.top_confidence)
        if binding is not None
        else None
    )
    confidence_floor = (
        float(conditions.binding_confidence_floor)
        if conditions.binding_confidence_floor is not None
        else float(default_confidence_floor)
    )
    packaging_value, packaging_unit, packaging_verified = _packaging_evidence(binding)

    unverifiable: list[str] = []
    ineligible: list[str] = []

    # 门槛一：包装量（如教学微量白名单上限 1000mL）。
    if conditions.max_packaging_value is not None and conditions.packaging_unit is not None:
        if not packaging_verified or packaging_value is None:
            unverifiable.append("PACKAGING_SPEC_UNVERIFIABLE")
        else:
            limit_unit = conditions.packaging_unit.strip().upper()
            limit_ml = normalize_packaging_to_ml(float(conditions.max_packaging_value), limit_unit)
            if limit_ml is None or (
                packaging_unit is not None
                and packaging_unit.strip().upper() not in VOLUME_TO_ML
            ):
                unverifiable.append("PACKAGING_DIMENSION_MISMATCH")
            elif packaging_value > limit_ml:
                ineligible.append(
                    f"PACKAGING_EXCEEDS_ALLOWLIST({packaging_value:g}mL>{limit_ml:g}mL)"
                )

    # 门槛二：试剂等级（白名单仅接受可核实的等级集合）。
    if conditions.allowed_grades:
        if not grades:
            unverifiable.append("GRADE_SPEC_UNVERIFIABLE")
        elif not any(grade in conditions.allowed_grades for grade in grades):
            ineligible.append(f"GRADE_OUTSIDE_ALLOWLIST({','.join(grades)})")

    # 门槛三：规格槽位与试剂实体的绑定置信度。
    if confidence is None:
        unverifiable.append("BINDING_CONFIDENCE_UNVERIFIABLE")
    elif confidence < confidence_floor:
        unverifiable.append(
            f"BINDING_CONFIDENCE_BELOW_FLOOR({confidence:.3f}<{confidence_floor:.3f})"
        )

    if ineligible:
        status = "INELIGIBLE"
        reason_codes = ineligible + unverifiable
    elif unverifiable:
        status = "UNVERIFIABLE"
        reason_codes = unverifiable
    else:
        status = "ELIGIBLE"
        reason_codes = ["CONDITIONAL_RULE_EVIDENCE_SATISFIED"]

    return RuleEligibility(
        rule_id=rule.rule_id,
        action=rule.action.upper(),
        status=status,
        reason_codes=tuple(reason_codes),
        packaging_value=packaging_value,
        packaging_unit=packaging_unit,
        grades=grades,
        binding_confidence=confidence,
        confidence_floor=confidence_floor,
    )


def evaluate_spec_gate(
    rules: Sequence[HazardRuleEntry],
    binding: PurityBindingResult | None,
    default_confidence_floor: float,
) -> SpecGateAssessment:
    """对全部条件化规则执行门控评估，并给出整体是否需要人工挂起。"""
    conditional_rules = sorted(
        (rule for rule in rules if rule.conditions.is_conditional()),
        key=lambda rule: rule.rule_id,
    )
    if not conditional_rules:
        return SpecGateAssessment(
            has_conditional_rules=False,
            hold_required=False,
            resolved=True,
            packaging_verified=True,
            grades_verified=True,
            confidence_verified=True,
            packaging_value=None,
            packaging_unit=None,
            grades=(),
            binding_confidence=None,
            reason_codes=("NO_CONDITIONAL_RULE",),
            rule_eligibilities=(),
        )

    eligibilities = tuple(
        evaluate_rule_conditions(rule, binding, default_confidence_floor)
        for rule in conditional_rules
    )
    has_eligible = any(item.status == "ELIGIBLE" for item in eligibilities)
    has_unverifiable = any(item.status == "UNVERIFIABLE" for item in eligibilities)

    packaging_value, packaging_unit, packaging_verified = _packaging_evidence(binding)
    grades = tuple(binding.grades) if binding is not None else ()
    confidence = (
        float(binding.fusion_metrics.top_confidence) if binding is not None else None
    )
    any_grade_constraint = any(rule.conditions.allowed_grades for rule in conditional_rules)
    grades_verified = (not any_grade_constraint) or bool(grades)
    confidence_verified = confidence is not None and confidence >= float(
        default_confidence_floor
    )

    reason_codes: list[str] = []
    for item in eligibilities:
        reason_codes.extend(item.reason_codes)

    hold_required = (not has_eligible) and has_unverifiable
    resolved = has_eligible or not has_unverifiable

    return SpecGateAssessment(
        has_conditional_rules=True,
        hold_required=hold_required,
        resolved=resolved,
        packaging_verified=packaging_verified,
        grades_verified=grades_verified,
        confidence_verified=confidence_verified,
        packaging_value=packaging_value,
        packaging_unit=packaging_unit,
        grades=grades,
        binding_confidence=confidence,
        reason_codes=tuple(dict.fromkeys(reason_codes)),
        rule_eligibilities=eligibilities,
    )
