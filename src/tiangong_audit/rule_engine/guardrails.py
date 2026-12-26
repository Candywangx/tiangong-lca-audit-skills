"""Data-driven, case-derived deterministic guardrails.

These checks originated from concrete correction cases (see ``origin_case`` on
each entry). They are intentionally kept out of the universal deterministic
engine: their patterns are narrow, so they live in
``skill/tiangong-lca-audit/rules/guardrails.json`` where a new correction can
be added as data plus an eval case, without touching engine code.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from tiangong_audit.normalizer.projected import bound_evidence_view

from .engine import (
    _all_exchanges,
    _combined_section_text,
    _exchange_label,
    _exchange_text,
    _finding,
    _flatten_text,
)

GUARDRAILS_SCHEMA_VERSION = "1.0"
VALID_GUARDRAIL_TYPES = (
    "context_expected_inventory",
    "bilingual_term_mismatch",
    "purchased_elementary_input_role",
)


class GuardrailError(ValueError):
    """Raised when the guardrail catalog is structurally invalid."""


def load_skill_guardrails(root: Path) -> dict[str, Any] | None:
    """Load the skill guardrail catalog under a project root, if it exists."""

    path = Path(root) / "skill/tiangong-lca-audit/rules/guardrails.json"
    if not path.exists():
        return None
    return load_guardrails(path)


def load_guardrails(path: Path) -> dict[str, Any]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    errors = validate_guardrails(payload)
    if errors:
        raise GuardrailError("; ".join(errors))
    return payload


def validate_guardrails(payload: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["guardrail catalog must be a JSON object"]
    if payload.get("schema_version") != GUARDRAILS_SCHEMA_VERSION:
        errors.append(f"schema_version must be {GUARDRAILS_SCHEMA_VERSION}")
    entries = payload.get("guardrails")
    if not isinstance(entries, list):
        return errors + ["guardrails must be a list"]
    seen_ids: set[str] = set()
    for index, entry in enumerate(entries, 1):
        label = f"guardrails[{index}]"
        if not isinstance(entry, dict):
            errors.append(f"{label} must be an object")
            continue
        entry_id = str(entry.get("id") or "")
        if not entry_id:
            errors.append(f"{label}: id is required")
        if entry_id in seen_ids:
            errors.append(f"{label}: duplicate id {entry_id}")
        seen_ids.add(entry_id)
        for key in ("rule_id", "origin_case"):
            if not str(entry.get(key) or ""):
                errors.append(f"{label}: {key} is required")
        guardrail_type = str(entry.get("type") or "")
        if guardrail_type not in VALID_GUARDRAIL_TYPES:
            errors.append(
                f"{label}: type must be one of {', '.join(VALID_GUARDRAIL_TYPES)}"
            )
            continue
        if guardrail_type == "context_expected_inventory":
            groups = entry.get("groups")
            if not isinstance(groups, list) or not groups:
                errors.append(f"{label}: groups must be a non-empty list")
                continue
            for group in groups:
                if not isinstance(group, dict) or not all(
                    str(group.get(key) or "")
                    for key in ("label", "context_pattern", "inventory_pattern")
                ):
                    errors.append(
                        f"{label}: each group requires label, context_pattern, inventory_pattern"
                    )
        elif guardrail_type == "bilingual_term_mismatch":
            pairs = entry.get("pairs")
            if not isinstance(pairs, list) or not pairs:
                errors.append(f"{label}: pairs must be a non-empty list")
                continue
            for pair in pairs:
                if not isinstance(pair, dict) or not all(
                    str(pair.get(key) or "")
                    for key in ("zh_pattern", "en_pattern", "zh_label", "en_label")
                ):
                    errors.append(
                        f"{label}: each pair requires zh_pattern, en_pattern, zh_label, en_label"
                    )
        elif guardrail_type == "purchased_elementary_input_role":
            patterns = entry.get("material_patterns")
            if not isinstance(patterns, list) or not patterns:
                errors.append(f"{label}: material_patterns must be a non-empty list")
    return errors


def guardrail_rule_ids(payload: dict[str, Any]) -> set[str]:
    return {
        str(entry.get("rule_id") or "")
        for entry in payload.get("guardrails", [])
        if isinstance(entry, dict) and entry.get("rule_id")
    }


def run_guardrails(dataset: dict[str, Any], payload: dict[str, Any]) -> list[dict[str, str]]:
    dataset = bound_evidence_view(dataset)
    findings: list[dict[str, str]] = []
    for entry in payload.get("guardrails", []):
        if not isinstance(entry, dict):
            continue
        guardrail_type = str(entry.get("type") or "")
        if guardrail_type == "context_expected_inventory":
            findings.extend(_run_context_expected_inventory(dataset, entry))
        elif guardrail_type == "bilingual_term_mismatch":
            findings.extend(_run_bilingual_term_mismatch(dataset, entry))
        elif guardrail_type == "purchased_elementary_input_role":
            findings.extend(_run_purchased_elementary_input_role(dataset, entry))
    return findings


def _run_context_expected_inventory(
    dataset: dict[str, Any], entry: dict[str, Any]
) -> list[dict[str, str]]:
    context = _combined_section_text(dataset, "过程信息", "建模信息")
    inventory_text = "\n".join(_exchange_text(exchange) for exchange in _all_exchanges(dataset))
    missing = []
    for group in entry.get("groups", []):
        if re.search(str(group["context_pattern"]), context, re.IGNORECASE) and not re.search(
            str(group["inventory_pattern"]), inventory_text, re.IGNORECASE
        ):
            missing.append(str(group["label"]))
    if not missing:
        return []
    return [
        _finding(
            str(entry["rule_id"]),
            str(entry.get("severity") or "manual_review"),
            "过程信息 / 技术描述及背景系统 ↔ 输入/输出",
            f"技术或边界描述提到 {'、'.join(missing)}，但清单中未识别到对应交换或处理说明。",
            "关键投入、设施、处理过程或损失未在清单中对应时，审核员无法判断边界和清单是否一致。",
            f"补充 {'、'.join(missing)} 对应的交换，或说明其低于截断、已聚合表示或不属于本数据集边界。",
        )
    ]


def _run_bilingual_term_mismatch(
    dataset: dict[str, Any], entry: dict[str, Any]
) -> list[dict[str, str]]:
    # Compare translations of the same field or exchange, never an input
    # mentioned on one side with an unrelated product on the other.
    values = [(field, value) for section in dataset["sections"].values()
              for field, value in section["fields"].items()]
    values.extend((f"输入/输出 #{row.get('internal_id', row.get('index'))}", row.get("name"))
                  for row in _all_exchanges(dataset))
    for location, value in values:
        if not isinstance(value, dict) or not value.get("zh") or not value.get("en"):
            continue
        zh, en = _flatten_text(value["zh"]), _flatten_text(value["en"])
        for pair in entry["pairs"]:
            if not (re.search(pair["zh_pattern"], zh) and re.search(pair["en_pattern"], en, re.I)):
                continue
            # An explanation may correctly describe both material forms.
            if any(other != pair and re.search(other["zh_pattern"], zh)
                   and re.search(other["en_pattern"], en, re.I) for other in entry["pairs"]):
                continue
            zh_label = str(pair["zh_label"])
            en_label = str(pair["en_label"])
            return [
                _finding(
                    str(entry["rule_id"]),
                    str(entry.get("severity") or "blocking"),
                    location,
                    f"同一栏中文包含“{zh_label}”，英文出现 {en_label}。",
                    "中英文表达指向不同产品形态或对象，会影响复用和检索。",
                    str(
                        pair.get("suggestion")
                        or "统一中英文产品形态表述，使其与实际产品一致。"
                    ),
                )
            ]
    return []


_PURCHASE = re.compile(r"外购|采购|购买|\bpurchased\b|\bprocured\b", re.I)
_NEGATED_PURCHASE = re.compile(
    r"不代表外购|不是外购|非外购|并非采购|不(?:外购|采购|购买)|无需采购|"
    r"\bnot\s+(?:purchased|procured)|does\s+not\s+represent\s+purchased", re.I
)
_INPUT = re.compile(r"投入品|原料|辅料|消耗品|input material|auxiliary", re.I)


def _material_mentions(text: str, pattern: str) -> list[str]:
    return [clause for clause in re.split(r"[。；;，,\n!?！？]|\.\s+", text)
            if re.search(pattern, clause, re.I) and not _NEGATED_PURCHASE.search(clause)]


def _explicit_purchase(clauses: list[str], pattern: str, materials: list[str]) -> bool:
    """Keep lists such as 'purchased A and B', but not 'purchased fuel consumes B'."""
    other = "(?:" + "|".join(materials) + ")"
    phrase = (
        rf"(?:{_PURCHASE.pattern})\s*(?:的|工业|industrial\s+)?"
        rf"(?:{other}\s*(?:及|和|与|、|and\b)\s*)*(?:{pattern})"
        rf"|(?:{pattern})\s*(?:为|系|通过|采用|is\s+|was\s+)?(?:{_PURCHASE.pattern})"
    )
    return any(re.search(phrase, clause, re.I) for clause in clauses)


def _run_purchased_elementary_input_role(
    dataset: dict[str, Any], entry: dict[str, Any]
) -> list[dict[str, str]]:
    context = _combined_section_text(dataset, "过程信息", "建模信息")
    material_patterns = [str(pattern) for pattern in entry.get("material_patterns", [])]
    environmental = entry.get("environmental_exchange_pattern")
    findings = []
    for exchange in dataset["exchanges"]["inputs"]:
        flow_type = str(exchange.get("flow_type") or "")
        if not re.search(r"Elementary flow|基本流|elementary", flow_type, re.IGNORECASE):
            continue
        label_text = _flatten_text(exchange.get("name"))
        matched_pattern = next(
            (
                pattern
                for pattern in material_patterns
                if re.search(pattern, label_text, re.IGNORECASE)
            ),
            None,
        )
        if not matched_pattern:
            continue
        raw = exchange.get("raw")
        comment = _flatten_text(raw.get("generalComment")) if isinstance(raw, dict) else ""
        local = label_text + "\n" + comment
        local_clauses = _material_mentions(local, matched_pattern)
        local_purchase = _explicit_purchase(local_clauses, matched_pattern, material_patterns)
        if not local_purchase and (_NEGATED_PURCHASE.search(local) or (
                environmental and re.search(environmental, local, re.I))):
            continue
        clauses = _material_mentions(context, matched_pattern)
        purchased = any(_PURCHASE.search(t) for t in clauses)
        if not (local_purchase or purchased or any(_PURCHASE.search(t) for t in local_clauses)
                or any(_INPUT.search(t) for t in clauses)
                or _INPUT.search(comment)):
            continue
        # Where several exchanges carry the same substance, only a statement
        # attached to this exchange can identify the purchased share.
        same_material = sum(bool(re.search(matched_pattern, _flatten_text(row.get("name")), re.I))
                            for row in dataset["exchanges"]["inputs"])
        confirmed = local_purchase or (
            purchased and same_material == 1 and _explicit_purchase(clauses, matched_pattern, material_patterns)
        )
        severity = "blocking" if confirmed else "manual_review"
        evidence = "同一物料有外购说明" if confirmed else "有投入或采购线索，需确认本笔的取得方式"
        findings.append(
            _finding(
                str(entry["rule_id"]),
                severity,
                f"输入/输出 #{exchange.get('internal_id', exchange.get('index'))} / {_exchange_label(exchange)}",
                f"该输入流类型为 {flow_type}。{evidence}。",
                "外购投入品通常应作为产品流连接背景过程；若作为基本流，会把技术圈输入误作环境资源交换。",
                "改选或新增匹配的产品流；若确为环境交换，补充说明其来自空气、水体或地质环境而非外购物料。",
            )
        )
    return findings
