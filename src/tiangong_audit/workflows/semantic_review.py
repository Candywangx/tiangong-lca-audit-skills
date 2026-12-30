from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path
from typing import Any

from tiangong_audit.case_store import CaseStore
from tiangong_audit.contracts.agent_review import (
    required_rule_ids,
    admit_agent_findings,
)
from tiangong_audit.contracts.evidence_ref import EvidenceReferenceError, resolve_evidence_ref
from tiangong_audit.contracts.execution import review_execution
from tiangong_audit.contracts.rule_catalog import load_rule_catalog
from tiangong_audit.rule_engine.program_checks import program_checks
from tiangong_audit.contracts.related_artifact import (
    RELATED_ARTIFACTS_RELATIVE_PATH,
    related_artifact_key,
    resolution_errors,
)
from tiangong_audit.contracts.source_check import source_check_errors
from tiangong_audit.report.markdown import render_platform_return_opinion
from .title_duplicate import require_title_duplicate_clearance
from .model_review import dataset_snapshot_sha256, process_snapshot_identity, review_model
from .source import EXTRACTION_BUNDLE_FILES


SEMANTIC_REVIEW_SCHEMA_VERSION = "tiangong-audit-semantic-review-v1"
SEMANTIC_CONTEXT_SCHEMA_VERSION = "tiangong-audit-semantic-context-v1"
PLATFORM_RESULT_SCHEMA_VERSION = "tiangong-audit-platform-result-v1"
MAX_CONTEXT_TEXT_CHARS = 50_000
AGENT_FINDINGS_RELATIVE_PATH = "agent-review/agent-findings.json"
PLATFORM_OPINIONS_RELATIVE_PATH = "agent-review/platform-opinions.json"
# Claims whose semantic facts must be source-verified before the source layer
# can support an approval; anything else may legitimately stay unmatched.
CORE_CLAIM_PREFIXES = (
    "process.name",
    "dataset.name",
    "process.reference_flow",
    "reference_flow.",
    "process.time",
    "process.geography",
    "process.route",
    "process.technology",
    "process.production_volume",
)
_CONCLUSION_RANK = {"通过": 0, "需人工确认": 1, "信息不足": 2, "不通过": 3}
_SOURCE_LAYER_FLOOR = {
    "不一致": "不通过",
    "证据不足": "信息不足",
    "需人工确认": "需人工确认",
    "未完全证实": "需人工确认",
    "未核验": "需人工确认",
    "一致": "通过",
}
_RULE_LAYER_FLOOR = {
    "不符合规则": "不通过",
    "规则证据不足": "信息不足",
    "需人工确认": "需人工确认",
    "基本符合规则，有建议修改": "通过",
    "符合规则": "通过",
}

COMMON_REFERENCE_FILES = (
    "skill/tiangong-lca-audit/SKILL.md",
    "skill/tiangong-lca-audit/references/input-contract.md",
    "skill/tiangong-lca-audit/references/audit-policy.md",
    "skill/tiangong-lca-audit/references/output-contract.md",
)
DATASET_REFERENCE_FILES = {
    "process": ("skill/tiangong-lca-audit/references/process-audit.md",),
    "model": ("skill/tiangong-lca-audit/references/model-audit.md",),
}
COMMON_RULE_FILES = ("skill/tiangong-lca-audit/rules/common.json",)
DATASET_RULE_FILES = {
    "process": ("skill/tiangong-lca-audit/rules/process.json",),
    "model": ("skill/tiangong-lca-audit/rules/model.json",),
}
SEVERITIES = ("blocking", "advisory", "manual_review", "input_gap")
LABELS = {
    "blocking": "阻断问题",
    "advisory": "建议修改",
    "manual_review": "需人工确认",
    "input_gap": "信息缺口",
}


def semantic_review(
    review_id: str,
    *,
    root: Path,
    batch_id: str | None = None,
    case_store: CaseStore | None = None,
    rules_dir: Path | None = None,
) -> dict[str, Any]:
    """Synthesize a full audit report from Skill references, precheck, and source checks."""

    root = Path(root)
    store = case_store or CaseStore(root / "cases")
    manifest = store.get_case(review_id, batch_id=batch_id)
    case_root = root / "cases" / manifest.case_dir
    require_title_duplicate_clearance(
        case_root, manifest.dataset_id, manifest.version, manifest.dataset_type
    )
    reports_dir = case_root / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    first_precheck = _read_optional_json(case_root / "precheck" / "precheck.json", default={})
    dataset_type = manifest.dataset_type or str(first_precheck.get("dataset_type") or "")
    if dataset_type in ("process", "model"):
        rules_dir = rules_dir or root / "skill/tiangong-lca-audit/rules"
        catalog = load_rule_catalog(dataset_type, rules_dir=rules_dir)
        cards = [r.get("execution") or {} for r in catalog.values()]
        if (not catalog.keys() >= load_rule_catalog(dataset_type).keys()
                or any(not c.get("code") or c.get("layer") not in {"tiangong", "ilcd"}
                       or c.get("mode") not in {"always", "conditional", "program"} for c in cards)
                or len({c["code"] for c in cards}) != len(cards)):
            raise ValueError("审核执行规则目录缺失、重复或版本过旧，请恢复完整规则目录。")
    context = build_semantic_context(
        root=root,
        case_root=case_root,
        manifest=manifest,
        dataset_type=dataset_type,
    )
    precheck = context["precheck"]
    source_checks, source_admission_findings = _admit_source_checks(
        context["source_checks"], case_root=case_root,
        claims=context["claims"] if isinstance(context["claims"], dict) else {},
        source_documents=context["source_documents"],
    )
    source_artifacts = context["source_artifacts"]
    source_documents = context["source_documents"]
    claims = context["claims"] if isinstance(context["claims"], dict) else {}
    agent_review = context["agent_review"]
    references_used = _reference_manifest_from_bundle(context["references"])
    rules_used = _rule_manifest_from_bundle(context["rules"])
    snapshot_sha256 = dataset_snapshot_sha256(context["dataset_raw"])
    agent_findings, agent_review_summary = _agent_review_findings(
        agent_review,
        agent_review_present=context["agent_review_present"],
        dataset_type=dataset_type,
        rules_dir=rules_dir, case_root=case_root,
        expected_review_id=manifest.review_id, expected_dataset_id=manifest.dataset_id,
        expected_version=manifest.version, expected_snapshot_sha256=snapshot_sha256,
    )
    execution = {}
    if dataset_type in ("process", "model"):
        execution = review_execution(
            agent_review if isinstance(agent_review, dict) else {}, dataset_type, context["dataset_raw"],
            case_root=case_root, rules_dir=rules_dir,
        )
        invalid = {record["rule_id"] for record in execution["tiangong"]["rules"].values()
                   if not record["valid"]}
        agent_findings = [f for f in agent_findings if f["rule_id"] not in invalid]
    findings = [
        _normalize_precheck_finding(item, index=index)
        for index, item in enumerate(precheck.get("findings", []))
        if isinstance(item, dict)
    ]
    findings.extend(source_admission_findings)
    findings.extend(agent_findings)
    # A negative keyword search is only a cue to verify the retained flows.
    # P04's supported assessment, if present, is already in agent_findings.
    cue = "process.type.partly_terminated_evidence"
    cue_valid = not execution or execution["tiangong"]["rules"].get("P04", {}).get("valid")
    assessed = cue_valid and agent_review_summary["valid"] and any(
        review.get("rule_id") == cue for review in (agent_review or {}).get("rule_reviews", [])
    )
    if assessed:
        findings = [f for f in findings if not (f["source"] == "precheck" and f["rule_id"] == cue)]
    else:
        for item in findings:
            if item["source"] == "precheck" and item["rule_id"] == cue:
                item.update(severity="manual_review", platform_actionable=False,
                            impact=_impact("manual_review"), suggestion="审核方对照背景展开和保留交换复核 P04。")
    source_findings = _source_findings(
        source_checks, source_artifacts, source_documents,
        reviewed_findings=agent_findings, case_root=case_root,
    )
    findings.extend(source_findings)
    findings.extend(
        _source_quality_findings(
            claims=claims,
            source_checks=source_checks,
            source_documents=source_documents,
            agent_review=agent_review if isinstance(agent_review, dict) else {},
        )
    )
    findings.extend(_extraction_fidelity_findings(source_artifacts))
    findings.extend(_input_gap_findings(case_root, precheck, source_checks, dataset_type))
    findings.extend(_semantic_context_findings(context))
    model_review_summary = None
    if dataset_type == "model":
        model_findings, model_review_summary = review_model(context, case_root=case_root)
        findings.extend(model_findings)
    for finding in findings:
        if finding.get("source") in {
            "semantic-review", "semantic-context", "sources/*/manifest.json",
            "source-checks/checks.json", "source-checks/claims.json",
        }:
            finding["platform_actionable"] = False

    summary = _summary(findings)
    source_summary = _source_summary(source_checks, source_artifacts, source_documents)
    source_consistency = _source_consistency_review(
        source_checks,
        source_artifacts,
        source_documents,
        conflict_findings=[item for item in source_findings if item["rule_id"] == "source.field.conflict"],
    )
    rule_compliance = _rule_compliance_review(findings)
    audit_completeness = _audit_completeness(
        agent_review_summary=agent_review_summary,
        source_checks=source_checks,
        source_checks_valid=not source_admission_findings,
        source_consistency=source_consistency,
        findings=findings,
    )
    if model_review_summary is not None:
        if (agent_review_summary.get("verdict_counts", {}).get("cannot_judge")
                or source_consistency.get("conclusion") in {"未核验", "证据不足", "需人工确认", "未完全证实"}
                or bool(audit_completeness.get("core_gaps"))):
            model_review_summary["complete"] = False
        audit_completeness["model"] = model_review_summary
        if not model_review_summary["complete"]:
            audit_completeness["complete"] = False
            audit_completeness["core_review_complete"] = False
            audit_completeness["missing"].append("model_full_review_incomplete")
    if execution:
        core = execution["tiangong"]
        if not core["complete"]:
            audit_completeness["missing"].append("tiangong_execution_incomplete")
        program = program_checks(
            dataset_type, context["dataset_raw"], precheck, case_root, findings,
            core_complete=core["complete"] and audit_completeness["complete"],
        )
        execution["program"] = program
        expected = {card["code"] for card in cards if card["mode"] == "program"}
        if set(program) != expected:
            raise ValueError(f"程序检查与审核规则不一致，差异为 {sorted(expected ^ set(program))}")
        # Publication readiness alone does not block a content review.
        for code, item in program.items():
            if code not in {"C05", "P33"} and item["status"] != "checked":
                audit_completeness["missing"].append(f"program_review_{code}")
        if audit_completeness["missing"]:
            audit_completeness["complete"] = audit_completeness["core_review_complete"] = False
            if model_review_summary is not None:
                model_review_summary["complete"] = False
            if program["C05"]["status"] == "checked":
                program["C05"] = {"status": "review", "evidence": "程序检查仍有待核事项。",
                                  "action": "核对覆盖清单，限制结论范围。"}
    conclusion = _reconcile_conclusion(
        _conclusion(summary),
        source_consistency=source_consistency,
        rule_compliance=rule_compliance,
        audit_completeness=audit_completeness,
    )
    platform_conclusion = _platform_conclusion(conclusion)
    dataset = _dataset_identity(manifest, precheck)
    limitations = _source_limitations(source_checks, source_artifacts)
    context_summary = _semantic_context_summary(context)

    result = {
        "schema_version": SEMANTIC_REVIEW_SCHEMA_VERSION,
        "review_task_id": manifest.review_id,
        "dataset_id": manifest.dataset_id,
        "version": manifest.version,
        "dataset_type": dataset_type or "unknown",
        "dataset": dataset,
        "audit_scope": model_review_summary["audit_scope"] if model_review_summary else "full-lca-semantic-review",
        "dataset_snapshot_sha256": snapshot_sha256,
        "input_sufficiency": _input_sufficiency(summary),
        "conclusion": conclusion,
        "platform_conclusion": platform_conclusion,
        "summary": summary,
        "source_consistency": source_consistency,
        "rule_compliance": rule_compliance,
        "agent_review": agent_review_summary,
        "audit_completeness": audit_completeness,
        "execution": execution,
        "source_summary": source_summary,
        "source_limitations": limitations,
        "semantic_context_summary": context_summary,
        "references_used": references_used,
        "rules_used": rules_used,
        "findings": findings,
        "platform_opinions": context["platform_opinions"],
        "platform_opinions_present": context["platform_opinions_present"],
        "report_note": (
            "本报告由 semantic-review 阶段根据 Skill references、rules、程序预检、"
            "Agent 规则复核（agent-review/agent-findings.json）、source 文档抽取文本、"
            "source-checks 和本地 case 证据生成；平台写回草稿前仍需审核员确认。"
        ),
    }
    platform_result = _platform_result(result)
    markdown = render_semantic_review(result)

    context_json = reports_dir / "semantic-context.json"
    semantic_json = reports_dir / "semantic-review.json"
    semantic_md = reports_dir / "semantic-review.md"
    platform_json = reports_dir / "audit-result.platform.json"
    _write_json(context_json, context)
    _write_json(semantic_json, result)
    semantic_md.write_text(markdown, encoding="utf-8")
    _write_json(platform_json, platform_result)

    audit_inputs_complete = bool(audit_completeness.get("complete"))
    if not _has_platform_write(manifest):
        # "reported" means the core audit is done; a report with open core
        # gaps is tracked separately so it is not mistaken for finished work.
        manifest.status = "reported" if audit_inputs_complete else "reported_incomplete"
    manifest.conclusion = platform_conclusion
    manifest.report = _case_path_label(platform_json, root)
    manifest.set_step("semantic_reviewed", True)
    manifest.set_step("agent_reviewed", bool(agent_review_summary.get("valid")))
    manifest.set_step("reported", audit_inputs_complete)
    manifest.artifacts["semantic_context"] = _case_path_label(context_json, root)
    manifest.artifacts["semantic_review"] = _case_path_label(semantic_json, root)
    manifest.artifacts["semantic_review_markdown"] = _case_path_label(semantic_md, root)
    manifest.artifacts["audit_result_platform"] = _case_path_label(platform_json, root)
    store.write_case(manifest)

    return {
        "review_id": manifest.review_id,
        "batch_id": manifest.batch_id,
        "case_dir": manifest.case_dir,
        "dataset_id": manifest.dataset_id,
        "dataset_type": dataset_type or "unknown",
        "conclusion": conclusion,
        "platform_conclusion": platform_conclusion,
        "summary": summary,
        "source_consistency": source_consistency,
        "rule_compliance": rule_compliance,
        "agent_review": agent_review_summary,
        "audit_completeness": audit_completeness,
        "source_summary": source_summary,
        "outputs": {
            "semantic_context": _case_path_label(context_json, root),
            "semantic_review": _case_path_label(semantic_json, root),
            "semantic_review_markdown": _case_path_label(semantic_md, root),
            "audit_result_platform": _case_path_label(platform_json, root),
        },
    }


def render_semantic_review(result: dict[str, Any]) -> str:
    dataset = result["dataset"]
    context_summary = result.get("semantic_context_summary") or {}
    lines = [
        "# LCA 语义审核报告",
        "",
        "## 证据型报告",
        "",
        f"- 审核范围：{result['audit_scope']}",
        f"- 数据集类型：{result['dataset_type']}",
        f"- 数据集名称：{dataset.get('name_zh') or dataset.get('name_en') or '-'}",
        f"- 数据集 ID / 版本：{result['dataset_id'] or '-'} / {result['version'] or '-'}",
        f"- 输入充分性：{result['input_sufficiency']}",
        f"- 审核结论：{result['conclusion']}",
        f"- Skill references：{context_summary.get('reference_count', 0)} 份",
        f"- 机器规则：{context_summary.get('rule_count', 0)} 条",
        f"- Source 抽取文本：{context_summary.get('source_document_count', 0)} 份",
        "",
        "## 两层结论",
        "",
        f"- 第一层 PDF/source 一致性：{result['source_consistency']['conclusion']}",
        f"  - {result['source_consistency']['reason']}",
        f"- 第二层规则符合性：{result['rule_compliance']['conclusion']}",
        f"  - {result['rule_compliance']['reason']}",
        f"- 综合结论：{result['conclusion']}",
        "",
        "### Agent 规则复核",
        "",
        f"- 复核文件：{result['agent_review'].get('path') or AGENT_FINDINGS_RELATIVE_PATH}",
        f"- 是否存在 / 是否通过契约校验：{result['agent_review'].get('present')} / {result['agent_review'].get('valid')}",
        f"- 必审规则覆盖：{result['agent_review'].get('required_covered', 0)} / {result['agent_review'].get('required_total', 0)}",
        f"- 结论分布：{json.dumps(result['agent_review'].get('verdict_counts', {}), ensure_ascii=False, sort_keys=True)}",
        f"- 审核输入完整性：{'完整' if result['audit_completeness'].get('report_inputs_complete', result['audit_completeness'].get('complete')) else '不完整'}",
        f"- 核心审核完成度：{'已完成' if result['audit_completeness'].get('complete') else '未完成：' + '、'.join(result['audit_completeness'].get('missing', []))}",
        "",
        "### Source 核验范围",
        "",
        f"- Source 文件数：{result['source_summary'].get('artifact_count', 0)}",
        f"- 字段核验数：{result['source_summary'].get('check_count', 0)}",
        f"- 已读取抽取文本数：{result['source_summary'].get('source_document_count', 0)}",
        f"- 状态统计：{json.dumps(result['source_summary'].get('check_status_counts', {}), ensure_ascii=False, sort_keys=True)}",
        "",
    ]
    execution = result.get("execution") or {}
    if execution:
        lines.extend(["### 逐项执行与适用范围", ""])
        labels = {"pass": "符合", "fail": "偏差", "missing": "记录未完成",
                  "cannot_judge": "待核", "not_applicable": "不适用", "not_triggered": "未触发"}
        for layer, title in (("tiangong", "天工专业审核"), ("ilcd", "ILCD 试评（独立列示）")):
            entry = execution[layer]
            counts = "、".join(f"{labels.get(k, k)} {v}" for k, v in entry["counts"].items())
            lines.append(f"- {title}共 {entry['total']} 条，{counts}。")
            for state in ("fail", "cannot_judge"):
                codes = [k for k, v in entry["rules"].items() if v["valid"] and v["verdict"] == state]
                if codes:
                    lines.append(f"  - {labels[state]}　{'、'.join(codes)}")
            if entry["errors"]:
                lines.append(f"  - 留痕校验发现 {len(entry['errors'])} 项问题，详见同目录 JSON。")
        lines.extend(["", "### 程序检查", ""])
        for code, row in execution["program"].items():
            lines.append(f"- {code}　{row['status']}　{row['evidence']} {row['action']}")
        lines.extend(["", "逐项证据见 [审核底稿](../agent-review/agent-findings.json)。ILCD 试评不单独决定天工结论。", ""])
    for severity in SEVERITIES:
        severity_findings = [item for item in result["findings"] if item["severity"] == severity]
        if not severity_findings:
            continue
        lines.extend([f"## {LABELS[severity]}", ""])
        for index, item in enumerate(severity_findings, 1):
            lines.extend(
                [
                    f"{index}. **位置**：{item['location']}",
                    f"   **证据**：{item['evidence']}",
                    f"   **判断与影响**：{item['judgment']}",
                    f"   **修改建议**：{item['suggestion']}",
                    f"   **来源**：{item.get('source') or '-'}",
                    "",
                ]
            )
    if result["source_limitations"]:
        lines.extend(["## Source 核验限制", ""])
        for index, item in enumerate(result["source_limitations"], 1):
            lines.append(
                f"{index}. {item['field']}：{item['status']}；{item.get('notes') or '未提供更多说明'}"
            )
        lines.append("")
    lines.extend(
        [
            "## 结论说明",
            "",
            result["report_note"],
            "",
        ]
    )
    lines.append(render_platform_return_opinion(result).rstrip())
    return "\n".join(lines).rstrip() + "\n"


def build_semantic_context(
    *,
    root: Path,
    case_root: Path,
    manifest: Any,
    dataset_type: str,
) -> dict[str, Any]:
    """Materialize the evidence bundle that semantic-review actually uses."""

    precheck = _read_optional_json(case_root / "precheck" / "precheck.json", default={})
    source_checks = _read_optional_json(case_root / "source-checks" / "checks.json", default=[])
    if not isinstance(source_checks, list):
        source_checks = []
    source_artifacts = _read_source_artifacts(case_root)
    source_documents = _read_source_documents(case_root, source_artifacts)
    agent_review_path = case_root / AGENT_FINDINGS_RELATIVE_PATH
    agent_review = _read_optional_json(agent_review_path, default=None)
    opinions_path = case_root / PLATFORM_OPINIONS_RELATIVE_PATH
    platform_opinions = []
    platform_opinions_present = opinions_path.exists()
    if platform_opinions_present:
        payload = json.loads(opinions_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise ValueError(f"{PLATFORM_OPINIONS_RELATIVE_PATH} requires an items list")
        platform_opinions = payload["items"]
    return {
        "schema_version": SEMANTIC_CONTEXT_SCHEMA_VERSION,
        "review_id": manifest.review_id,
        "dataset_id": manifest.dataset_id,
        "version": manifest.version,
        "dataset_type": dataset_type or "unknown",
        "case_dir": manifest.case_dir,
        "dataset_raw": _read_optional_json(case_root / "snapshots" / "dataset.raw.json", default={}),
        "dataset_normalized": _read_optional_json(
            case_root / "snapshots" / "dataset.normalized.json",
            default={},
        ),
        "precheck": precheck if isinstance(precheck, dict) else {},
        "claims": _read_optional_json(case_root / "source-checks" / "claims.json", default={}),
        "source_checks": source_checks,
        "field_review": _read_optional_json(case_root / "precheck/fields.json", default={}),
        "flow_reuse": _read_optional_json(case_root / "precheck/flow-reuse.json", default={}),
        "flow_decisions": _read_optional_json(case_root / "agent-review/flow-decisions.json", default={}),
        "source_artifacts": source_artifacts,
        "source_documents": source_documents,
        "agent_review": agent_review,
        "agent_review_present": agent_review_path.exists(),
        "platform_opinions": platform_opinions,
        "platform_opinions_present": platform_opinions_present,
        "model_evidence": _read_model_evidence(case_root),
        "references": _read_reference_bundle(root, dataset_type),
        "rules": _read_rule_bundle(root, dataset_type),
    }


def _read_reference_bundle(root: Path, dataset_type: str) -> list[dict[str, Any]]:
    paths = [
        *COMMON_REFERENCE_FILES,
        *DATASET_REFERENCE_FILES.get(dataset_type, ()),
    ]
    return [_file_bundle(root, path, content_key="content") for path in paths]


def _read_rule_bundle(root: Path, dataset_type: str) -> list[dict[str, Any]]:
    paths = [
        *COMMON_RULE_FILES,
        *DATASET_RULE_FILES.get(dataset_type, ()),
    ]
    bundles = []
    for path in paths:
        bundle = _file_bundle(root, path, content_key="content")
        payload = json.loads(bundle["content"])
        rules = payload.get("rules") if isinstance(payload, dict) else []
        bundle["rule_count"] = len(rules) if isinstance(rules, list) else 0
        bundle["rule_ids"] = [
            str(rule.get("id") or "")
            for rule in rules
            if isinstance(rule, dict) and rule.get("id")
        ]
        bundles.append(bundle)
    return bundles


def _reference_manifest_from_bundle(bundles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {key: value for key, value in bundle.items() if key != "content"}
        for bundle in bundles
    ]


def _rule_manifest_from_bundle(bundles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {key: value for key, value in bundle.items() if key != "content"}
        for bundle in bundles
    ]


def _file_bundle(root: Path, relative_path: str, *, content_key: str) -> dict[str, Any]:
    path = root / relative_path
    content = path.read_text(encoding="utf-8")
    return {
        "path": relative_path,
        "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "bytes": len(content.encode("utf-8")),
        content_key: content,
    }


def _normalize_precheck_finding(item: dict[str, Any], *, index: int = 0) -> dict[str, Any]:
    return {
        "rule_id": str(item.get("rule_id") or ""),
        "severity": _severity(item.get("severity")),
        "location": str(item.get("location") or ""),
        "evidence": str(item.get("evidence") or ""),
        "judgment": str(item.get("judgment") or ""),
        "impact": _impact(_severity(item.get("severity"))),
        "suggestion": str(item.get("suggestion") or ""),
        "source": "precheck",
        "finding_ref": {"path": "precheck/precheck.json", "pointer": f"/findings/{index}"},
        **({"platform_actionable": False}
           if not item.get("severity") or item.get("platform_actionable") is False else {}),
    }


def _agent_review_findings(
    agent_review: Any,
    *,
    agent_review_present: bool,
    dataset_type: str,
    rules_dir: Path | None = None,
    case_root: Path | None = None,
    expected_review_id: str | None = None,
    expected_dataset_id: str | None = None,
    expected_version: str | None = None,
    expected_snapshot_sha256: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Turn the Agent's rule reviews into first-class findings plus a summary."""

    required = list(required_rule_ids(dataset_type, rules_dir=rules_dir))
    if not agent_review_present:
        summary = {
            "present": False,
            "valid": False,
            "path": AGENT_FINDINGS_RELATIVE_PATH,
            "verdict_counts": {},
            "required_total": len(required),
            "required_covered": 0,
            "validation_error_count": 0,
        }
        finding = {
            "rule_id": "semantic.agent_review.missing",
            "severity": "manual_review",
            "location": AGENT_FINDINGS_RELATIVE_PATH,
            "evidence": "未找到 Agent 规则复核结果。",
            "judgment": (
                "判断型规则（对象一致性、边界匹配、清单完整性等）未经 Agent 显式复核，"
                "不能仅凭程序预检形成通过结论。"
            ),
            "impact": _impact("manual_review"),
            "suggestion": (
                "先运行 `agent-findings template` 生成待复核清单，由 Agent 按 Skill 完成"
                "逐条复核并写入 agent-review/agent-findings.json。"
            ),
            "source": "semantic-review",
        }
        return [finding], summary

    admission = admit_agent_findings(agent_review, dataset_type=dataset_type, rules_dir=rules_dir, case_root=case_root, expected_review_id=expected_review_id, expected_dataset_id=expected_dataset_id, expected_version=expected_version, expected_snapshot_sha256=expected_snapshot_sha256)
    errors = admission.errors
    agent_review = agent_review if isinstance(agent_review, dict) else {}
    missing = admission.missing_required_rule_ids
    rule_reviews = [agent_review["rule_reviews"][i] for i in admission.accepted_rule_review_indexes]
    verdict_counts = dict(
        Counter(str(item.get("verdict") or "") for item in rule_reviews)
    )
    summary = {
        "present": True,
        "valid": not errors,
        "path": AGENT_FINDINGS_RELATIVE_PATH,
        "reviewed_by": str(agent_review.get("reviewed_by") or ""),
        "verdict_counts": verdict_counts,
        "required_total": len(required),
        "required_covered": len(required) - len(missing),
        "validation_error_count": len(errors),
        "validation_errors": errors,
        "file_errors": admission.file_errors,
        "rule_review_errors": admission.rule_review_errors,
        "additional_finding_errors": admission.additional_finding_errors,
    }

    findings: list[dict[str, Any]] = []
    if errors:
        shown = "；".join(errors[:5])
        if len(errors) > 5:
            shown += f"；另有 {len(errors) - 5} 条校验错误"
        findings.append(
            {
                "rule_id": "semantic.agent_review.invalid",
                "severity": "input_gap",
                "location": AGENT_FINDINGS_RELATIVE_PATH,
                "evidence": f"Agent 复核文件未通过契约校验：{shown}",
                "judgment": "复核记录不满足证据契约时，其判断不能纳入正式审核结论。",
                "impact": _impact("input_gap"),
                "suggestion": "运行 `agent-findings validate` 修复列出的契约错误后重新执行 semantic-review。",
                "source": "semantic-review",
            }
        )
    elif missing:
        findings.append(
            {
                "rule_id": "semantic.agent_review.incomplete",
                "severity": "manual_review",
                "location": AGENT_FINDINGS_RELATIVE_PATH,
                "evidence": f"以下必审规则缺少显式复核结论：{'、'.join(missing)}。",
                "judgment": "必审规则未逐条给出 pass/fail/cannot_judge 结论前，不能形成完整通过结论。",
                "impact": _impact("manual_review"),
                "suggestion": "补齐缺失规则的复核结论和证据引用。",
                "source": "semantic-review",
            }
        )

    for index in admission.accepted_rule_review_indexes:
        item = agent_review["rule_reviews"][index]
        verdict = str(item.get("verdict") or "")
        rule_id = str(item.get("rule_id") or "")
        refs = "; ".join(str(ref) for ref in item.get("evidence_refs") or [])
        source_label = "agent-review" + (f": {refs}" if refs else "")
        presentation = {
            "finding_ref": {"path": AGENT_FINDINGS_RELATIVE_PATH, "pointer": f"/rule_reviews/{index}"},
            "verdict": verdict,
        }
        if not item.get("severity") or not all(
            str(item.get(key) or "").strip() for key in ("location", "evidence", "judgment", "suggestion")
        ):
            presentation["platform_actionable"] = False
        if verdict == "fail":
            findings.append(
                {
                    "rule_id": rule_id,
                    "severity": _severity(item.get("severity")),
                    "location": str(item.get("location") or rule_id),
                    "evidence": str(item.get("evidence") or ""),
                    "judgment": str(item.get("judgment") or ""),
                    "impact": _impact(_severity(item.get("severity"))),
                    "suggestion": str(item.get("suggestion") or ""),
                    "source": source_label,
                    **presentation,
                }
            )
        elif verdict == "cannot_judge":
            severity = _severity(item.get("severity"))
            if severity not in {"manual_review", "input_gap"}:
                raise ValueError("cannot_judge severity must be blank, manual_review, or input_gap")
            findings.append(
                {
                    "rule_id": rule_id,
                    "severity": severity,
                    "location": str(item.get("location") or rule_id),
                    "evidence": str(item.get("evidence") or "Agent 无法基于现有证据判断该规则。"),
                    "judgment": str(item.get("judgment") or ""),
                    "impact": _impact(severity),
                    "suggestion": str(item.get("suggestion") or "由审核员补充证据后人工确认。"),
                    "source": source_label,
                    **presentation,
                }
            )

    for index in admission.accepted_additional_finding_indexes:
        item = agent_review["additional_findings"][index]
        severity = _severity(item.get("severity"))
        findings.append(
            {
                "rule_id": str(item.get("rule_id") or "agent.additional_finding"),
                "severity": severity,
                "location": str(item.get("location") or ""),
                "evidence": str(item.get("evidence") or ""),
                "judgment": str(item.get("judgment") or ""),
                "impact": _impact(severity),
                "suggestion": str(item.get("suggestion") or ""),
                "source": "agent-review",
                "finding_ref": {
                    "path": AGENT_FINDINGS_RELATIVE_PATH, "pointer": f"/additional_findings/{index}",
                },
                **({"platform_actionable": False} if not item.get("severity") else {}),
            }
        )
    return findings, summary


def _source_quality_findings(
    *,
    claims: dict[str, Any],
    source_checks: list[dict[str, Any]],
    source_documents: list[dict[str, Any]],
    agent_review: dict[str, Any],
) -> list[dict[str, Any]]:
    """Findings that keep unresolved source verification out of a silent pass."""

    findings: list[dict[str, Any]] = []
    ambiguous_fields = [
        str(check.get("field") or "")
        for check in source_checks
        if str(check.get("status") or "") == "ambiguous"
    ]
    if ambiguous_fields:
        shown = "、".join(ambiguous_fields[:8])
        if len(ambiguous_fields) > 8:
            shown += f" 等 {len(ambiguous_fields)} 项"
        findings.append(
            {
                "rule_id": "source.check.ambiguous",
                "severity": "manual_review",
                "location": "Source 核验 / 存疑字段",
                "evidence": f"以下字段存在相关 source 证据但不足以确认全部语义事实：{shown}。",
                "judgment": "存疑字段未确认前，source 一致性不能视为已通过。",
                "impact": _impact("manual_review"),
                "suggestion": "补充页码级证据或数据处理说明后复核；无法确认时保留人工确认结论。",
                "source": "source-checks/checks.json",
            }
        )

    if source_documents and claims:
        checked_status: dict[str, set[str]] = {}
        for check in source_checks:
            field = str(check.get("field") or "")
            checked_status.setdefault(field, set()).add(str(check.get("status") or ""))
        unverified = []
        for field in claims:
            if not str(field).startswith(CORE_CLAIM_PREFIXES):
                continue
            statuses = checked_status.get(str(field), set())
            if statuses & {"matched", "conflict", "ambiguous", "not_applicable"}:
                continue
            unverified.append(str(field))
        if unverified:
            shown = "、".join(unverified[:8])
            if len(unverified) > 8:
                shown += f" 等 {len(unverified)} 项"
            findings.append(
                {
                    "rule_id": "source.core_claim.unverified",
                    "severity": "manual_review",
                    "location": "Source 核验 / 核心字段",
                    "evidence": f"以下核心字段未得到 source 语义核验支持：{shown}。",
                    "judgment": (
                        "参考流、年份、地区、技术路线等核心字段未被 source 证实时，"
                        "不能把来源代表性视为已通过。"
                    ),
                    "impact": _impact("manual_review"),
                    "suggestion": "读取 source 原文核验这些字段并写入 checks.json；确无来源支持时按信息缺口处理。",
                    "source": "source-checks/claims.json",
                }
            )

    read_paths_raw = agent_review.get("source_documents_read")
    read_paths = [
        item for item in (read_paths_raw if isinstance(read_paths_raw, list) else [])
        if isinstance(item, str) and item
    ]
    for document in source_documents:
        if not document.get("truncated"):
            continue
        doc_path = str(document.get("path") or "")
        if _path_acknowledged(doc_path, read_paths):
            continue
        findings.append(
            {
                "rule_id": "source.document.truncated_context",
                "severity": "manual_review",
                "location": f"Source 文档 / {document.get('source_ref_id') or doc_path}",
                "evidence": (
                    f"抽取文本 {doc_path} 超过 {MAX_CONTEXT_TEXT_CHARS} 字符，"
                    "semantic-context 仅包含截断后的前段内容。"
                ),
                "judgment": (
                    "补充材料和附表通常位于文档后半部分；未确认完整读取前，"
                    "不能认为 source 核验已覆盖全文。"
                ),
                "impact": _impact("manual_review"),
                "suggestion": (
                    "由 Agent 直接完整读取该抽取文件，并在 agent-findings.json 的 "
                    "source_documents_read 中记录该路径。"
                ),
                "source": "semantic-context",
            }
        )
    return findings


def _path_acknowledged(doc_path: str, read_paths: list[str]) -> bool:
    # Case-relative paths must match the complete path, not a basename/suffix.
    target = Path(doc_path)
    return any(isinstance(path, str) and not Path(path).is_absolute()
               and ".." not in Path(path).parts and Path(path) == target
               for path in read_paths)


HIGH_FIDELITY_EXTRACTION_METHOD = "document-granular-decompose"
RICH_DOCUMENT_SUFFIXES = frozenset({
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp",
})
RICH_CONTENT_TYPE_PREFIXES = (
    "application/pdf", "image/", "application/msword", "application/vnd.ms-",
    "application/vnd.openxmlformats-officedocument",
)


def _requires_high_fidelity(artifact: dict[str, Any]) -> bool:
    """PDF, Office, image material; decided only from recorded file evidence."""
    suffix = Path(str(artifact.get("file_path") or "")).suffix.lower()
    content_type = str(artifact.get("content_type") or "").lower().split(";")[0].strip()
    return suffix in RICH_DOCUMENT_SUFFIXES or content_type.startswith(RICH_CONTENT_TYPE_PREFIXES)


def _high_fidelity_gaps(artifact: dict[str, Any]) -> list[str]:
    """Why the canonical extracted text is not a verified high-fidelity parse.

    The method label alone is free text, so the retained parser bundle and its
    hashes must also be present and match the canonical extracted.md.
    """
    method = str(artifact.get("extraction_method") or "")
    if method != HIGH_FIDELITY_EXTRACTION_METHOD:
        return [f"抽取方式为 {method or '基础文本抽取'}"]
    bundle = artifact.get("extraction_bundle")
    files = bundle.get("files") if isinstance(bundle, dict) else None
    if not isinstance(files, dict):
        return ["缺少高保真解析证据包（extraction_bundle）"]
    source_dir = Path(str(artifact.get("_manifest_path") or "")).parent
    gaps = []
    for name in EXTRACTION_BUNDLE_FILES:
        entry = files.get(name)
        if not isinstance(entry, dict) or not entry.get("path") or not entry.get("sha256"):
            gaps.append(f"证据包缺少 {name}")
            continue
        path = source_dir / str(entry["path"])
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            gaps.append(f"证据包文件不可读：{entry['path']}")
            continue
        if digest != entry["sha256"]:
            gaps.append(f"证据包文件哈希不一致：{entry['path']}")
    canonical = source_dir / str(artifact.get("extracted_text_path") or "extracted.md")
    expected = (files.get("extracted.md") or {}).get("sha256") if isinstance(files.get("extracted.md"), dict) else None
    try:
        if expected and hashlib.sha256(canonical.read_bytes()).hexdigest() != expected:
            gaps.append("当前 extracted.md 与证据包中的解析结果不一致")
    except OSError:
        gaps.append("当前 extracted.md 不可读")
    return gaps


def _extraction_fidelity_findings(source_artifacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    findings = []
    for artifact in source_artifacts:
        if str(artifact.get("status") or "") != "extracted" or not _requires_high_fidelity(artifact):
            continue
        gaps = _high_fidelity_gaps(artifact)
        if not gaps:
            continue
        ref = dict(artifact.get("ref") or {})
        source_id = ref.get("source_id") or ref.get("label") or ref.get("uri") or "-"
        source_dir = Path(str(artifact.get("_manifest_path") or "")).parent.name
        findings.append(
            {
                "rule_id": "source.document.basic_extraction_only",
                "severity": "manual_review",
                "location": f"Source 文档 / {source_id}",
                "evidence": (
                    f"sources/{source_dir} 为 PDF、Office 或图片类材料，但{'；'.join(gaps)}。"
                ),
                "judgment": (
                    "基础抽取文本不能作为此类材料的唯一最终证据，表格、数值、单位和页码可能缺失或错位；"
                    "在完成高保真解析前，来源核验不能视为完整。"
                ),
                "impact": _impact("manual_review"),
                "suggestion": (
                    "用 skill/document-granular-decompose 高保真解析该来源，并以 "
                    "`source attach-extraction --extraction-dir` 回填完整证据包后复核相关字段。"
                ),
                "source": "sources/*/manifest.json",
            }
        )
    return findings



def _audit_completeness(
    *,
    agent_review_summary: dict[str, Any],
    source_checks: list[dict[str, Any]],
    source_checks_valid: bool = True,
    source_consistency: dict[str, Any] | None = None,
    findings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Separate "report inputs exist" from "the core audit is actually done".

    ``complete`` (alias ``core_review_complete``) is only true when the Agent
    review and source checks are valid *and* no unresolved core evidence gap,
    ``cannot_judge`` rule, unconfirmed source limit, ``input_gap`` or
    ``manual_review`` item remains. Verified ``blocking``/``advisory`` findings
    do not make the audit incomplete.
    """
    agent_ok = bool(agent_review_summary.get("valid"))
    source_checks_present = bool(source_checks)
    missing: list[str] = []
    if not agent_review_summary.get("present"):
        missing.append("agent_review_missing")
    elif not agent_ok:
        missing.append("agent_review_invalid_or_incomplete")
    if not source_checks_present:
        missing.append("source_checks_missing")
    if not source_checks_valid:
        missing.append("source_checks_invalid")
    report_inputs_complete = agent_ok and source_checks_present and source_checks_valid

    finding_list = list(findings or [])
    present_rules = {str(item.get("rule_id") or "") for item in finding_list}
    core_gaps = [
        gap for gap, rule_ids in CORE_REVIEW_GAPS
        if present_rules & rule_ids
    ]
    if int((agent_review_summary.get("verdict_counts") or {}).get("cannot_judge") or 0) > 0:
        core_gaps.append("agent_rules_cannot_judge")
    sc = source_consistency or {}
    sc_counts = sc.get("check_status_counts") or {}
    if (
        str(sc.get("conclusion") or "") in {"未核验", "证据不足", "需人工确认", "未完全证实"}
        or int(sc_counts.get("ambiguous") or 0) > 0
        or int(sc_counts.get("not_found") or 0) > 0
    ):
        core_gaps.append("source_verification_incomplete")

    unclassified = [
        item for item in finding_list
        if str(item.get("rule_id") or "") not in _CLASSIFIED_GAP_RULES
        and item.get("verdict") != "cannot_judge"
    ]
    if any(item.get("severity") == "input_gap" for item in unclassified):
        core_gaps.append("input_gap_unresolved")
    if any(item.get("severity") == "manual_review" for item in unclassified):
        core_gaps.append("manual_review_unresolved")

    missing.extend(core_gaps)
    complete = report_inputs_complete and not core_gaps
    return {
        "complete": complete,
        "core_review_complete": complete,
        "report_inputs_complete": report_inputs_complete,
        "core_gaps": core_gaps,
        "source_checks_valid": source_checks_valid,
        "agent_review_valid": agent_ok,
        "source_checks_present": source_checks_present,
        "missing": missing,
    }


# Findings that mean core evidence has not been examined yet (as opposed to a
# reviewed problem in the dataset). Any of them keeps the core review open.
CORE_REVIEW_GAPS: tuple[tuple[str, frozenset[str]], ...] = (
    ("core_claims_unverified", frozenset({"source.core_claim.unverified"})),
    ("source_document_not_fully_read", frozenset({"source.document.truncated_context"})),
    ("high_fidelity_extraction_missing", frozenset({"source.document.basic_extraction_only"})),
    ("related_artifacts_open", frozenset({
        "source.related_artifact.requires_followup",
        "source.related_artifact.resolution_invalid",
    })),
    ("related_artifacts_unavailable", frozenset({"source.related_artifact.unavailable"})),
    ("flow_evidence_missing", frozenset({"process.flow.version_identity"})),
)
_CLASSIFIED_GAP_RULES: frozenset[str] = frozenset({
    "semantic.agent_review.missing",
    "semantic.agent_review.invalid",
    "semantic.agent_review.incomplete",
    "semantic.source_checks.missing",
    "semantic.source_checks.invalid",
    "source.check.ambiguous",
    "source.artifact.unavailable",
}).union(*(rules for _, rules in CORE_REVIEW_GAPS))


def _reconcile_conclusion(
    conclusion: str,
    *,
    source_consistency: dict[str, Any],
    rule_compliance: dict[str, Any],
    audit_completeness: dict[str, Any],
) -> str:
    """Guarantee the overall conclusion is never better than any layer implies."""

    candidates = [conclusion]
    source_floor = _SOURCE_LAYER_FLOOR.get(str(source_consistency.get("conclusion")), "需人工确认")
    if source_consistency.get("conclusion") == "不一致" and source_consistency.get("blocking_conflict_count") == 0:
        counts = source_consistency.get("check_status_counts", {})
        source_floor = "需人工确认" if counts.get("ambiguous") or counts.get("not_found") else "通过"
    candidates.append(source_floor)
    candidates.append(
        _RULE_LAYER_FLOOR.get(str(rule_compliance.get("conclusion")), "需人工确认")
    )
    if not audit_completeness.get("complete"):
        candidates.append("需人工确认")
    return max(candidates, key=lambda item: _CONCLUSION_RANK.get(item, 1))


def _admit_source_checks(checks: list[Any], *, case_root: Path, claims: dict[str, Any], source_documents: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Admit only checks bound to known claims and locatable case sources.

    Keep original indexes so accepted records retain their evidence pointers.
    Invalid records stay in semantic-context and diagnostics, never as conflicts.
    """
    accepted = []
    diagnostics = []
    for index, check in enumerate(checks):
        errors = source_check_errors(check, case_root=case_root, claims=claims, documents=source_documents)
        if errors:
            diagnostics.append({
                "rule_id": "semantic.source_checks.invalid", "severity": "input_gap",
                "location": f"source-checks/checks.json#/{index}",
                "evidence": "; ".join(errors),
                "judgment": "该核验记录不满足证据契约，不能纳入正式来源冲突结论。",
                "impact": _impact("input_gap"),
                "suggestion": "补充可复核的来源标识和原文证据后重新核验。",
                "source": "semantic-review", "platform_actionable": False,
            })
        else:
            accepted.append({**check, "_original_index": index})
    return accepted, diagnostics


def _source_findings(
    source_checks: list[dict[str, Any]],
    source_artifacts: list[dict[str, Any]],
    source_documents: list[dict[str, Any]],
    *,
    reviewed_findings: list[dict[str, Any]] | None = None,
    case_root: Path | None = None,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    documents_by_source = {
        str(item.get("source_ref_id") or ""): item
        for item in source_documents
        if item.get("source_ref_id")
    }
    for index, check in enumerate(source_checks):
        status = str(check.get("status") or "")
        if status == "conflict":
            severity = _source_conflict_severity(check, reviewed_findings or [])
            field = str(check.get("field") or "")
            source_value = str(check.get("notes") or "").strip()
            source_ref_id = str(check.get("checked_source_id") or check.get("source_ref_id") or "")
            source_doc = documents_by_source.get(source_ref_id, {})
            page_label = f"第 {check.get('page')} 页，" if check.get("page") else ""
            excerpt = check.get("matched_excerpt") or check.get("evidence") or source_value
            findings.append(
                {
                    "rule_id": "source.field.conflict",
                    "severity": severity,
                    "location": f"Source 核验 / {field}",
                    "evidence": (
                        f"数据集字段值为“{check.get('dataset_value') or ''}”；"
                        f"source {source_ref_id or '-'} {page_label}证据为“{excerpt}”。"
                    ),
                    "judgment": (
                        "source 与数据集字段存在直接冲突，当前字段不能按原样通过。"
                        if severity == "blocking" else
                        "source 与数据集字段存在直接冲突；该差异已由 Agent 复核为建议修改。"
                    ),
                    "impact": _impact(severity),
                    "suggestion": "核对 source 原文并修改数据集字段或补充数据处理说明。",
                    "source": (
                        f"source-checks/checks.json:{field}; "
                        f"{source_doc.get('path') or 'sources/*/extracted.md'}"
                    ),
                    "finding_ref": {"path": "source-checks/checks.json", "pointer": f"/{check.get('_original_index', index)}"},
                    **({"reviewed_finding_ref": check["extra"]["reviewed_finding_ref"]}
                       if (check.get("extra") or {}).get("reviewed_finding_ref") else {}),
                }
            )
    for artifact in source_artifacts:
        status = str(artifact.get("status") or "")
        if status not in {"source_unavailable", "download_failed", "extraction_failed"}:
            continue
        ref = dict(artifact.get("ref") or {})
        source_id = ref.get("source_id") or ref.get("label") or ref.get("uri") or "-"
        findings.append(
            {
                "rule_id": "source.artifact.unavailable",
                "severity": "input_gap",
                "location": f"Source 文档 / {source_id}",
                "evidence": str(artifact.get("error") or f"source artifact status={status}"),
                "judgment": "无法完成 source 语义核验，来源代表性和字段支持关系受到限制。",
                "impact": _impact("input_gap"),
                "suggestion": "补充可下载的 source 文件，或提供可复核的页码、表格和数据处理说明。",
                "source": "sources/*/manifest.json",
            }
        )
    findings.extend(_related_artifact_findings(source_artifacts, case_root=case_root))
    for artifact in source_artifacts:
        status = str(artifact.get("status") or "")
        if status != "extracted":
            continue
        ref = dict(artifact.get("ref") or {})
        source_id = str(ref.get("source_id") or ref.get("label") or ref.get("uri") or "")
        if source_id and source_id not in documents_by_source:
            findings.append(
                {
                    "rule_id": "source.artifact.extraction_unreadable",
                    "severity": "input_gap",
                    "location": f"Source 文档 / {source_id}",
                    "evidence": "source manifest 标记为 extracted，但 semantic-review 未能读取 extracted.md。",
                    "judgment": "无法把 source 抽取文本纳入正式语义审核上下文。",
                    "impact": _impact("input_gap"),
                    "suggestion": "重新抽取 source 文本，或补充可读取的 source 摘录和页码证据。",
                    "source": "sources/*/manifest.json",
                }
            )
    return findings


def _related_artifact_findings(
    source_artifacts: list[dict[str, Any]],
    *,
    case_root: Path | None,
) -> list[dict[str, Any]]:
    """Open supplementary-material follow-ups, honoring evidenced closures."""

    resolutions: dict[tuple[str, str], dict[str, Any]] = {}
    findings: list[dict[str, Any]] = []
    path = (case_root / RELATED_ARTIFACTS_RELATIVE_PATH) if case_root is not None else None
    if path is not None and path.exists():
        payload = _read_optional_json(path, default={})
        items = payload.get("items") if isinstance(payload, dict) else None
        for index, item in enumerate(items if isinstance(items, list) else []):
            errors = resolution_errors(item, case_root=case_root)
            if errors:
                findings.append({
                    "rule_id": "source.related_artifact.resolution_invalid",
                    "severity": "input_gap",
                    "location": f"{RELATED_ARTIFACTS_RELATIVE_PATH}#/items/{index}",
                    "evidence": "; ".join(errors),
                    "judgment": "补充材料关闭记录不满足证据要求，不能据此关闭追踪项。",
                    "impact": _impact("input_gap"),
                    "suggestion": "补齐关闭依据（取得材料的证据引用、不适用理由或受影响字段）后重新运行 semantic-review。",
                    "source": "semantic-review",
                })
                continue
            resolutions[related_artifact_key(item["source_dir"], item["reference"])] = item

    for artifact in source_artifacts:
        ref = dict(artifact.get("ref") or {})
        source_id = ref.get("source_id") or ref.get("label") or ref.get("uri") or "-"
        source_dir = Path(str(artifact.get("_manifest_path") or "")).parent.name
        for requirement in artifact.get("related_artifact_requirements") or []:
            reference = str(requirement.get("reference") or "supplementary material")
            resolution = resolutions.get(related_artifact_key(source_dir, reference))
            status = (resolution or {}).get("status")
            if status in {"resolved", "not_applicable"}:
                continue
            if status == "unavailable":
                fields = "、".join(resolution["affected_fields"])
                findings.append({
                    "rule_id": "source.related_artifact.unavailable",
                    "severity": "input_gap",
                    "location": f"Source 补充材料 / {source_id}",
                    "evidence": f"来源引用的“{reference}”无法取得；受影响字段：{fields}。{resolution['judgment']}",
                    "judgment": "依赖该补充材料的字段不能判定为已由来源支持。",
                    "impact": _impact("input_gap"),
                    "suggestion": f"补充“{reference}”，或在数据集中说明 {fields} 的数据来源和处理过程。",
                    "source": RELATED_ARTIFACTS_RELATIVE_PATH,
                })
                continue
            action = str(requirement.get("action") or "")
            findings.append(
                {
                    "rule_id": "source.related_artifact.requires_followup",
                    "severity": "manual_review",
                    "location": f"Source 补充材料 / {source_id}",
                    "evidence": f"已下载 source 文本引用了“{reference}”，当前 case 需确认该补充材料是否已取得并纳入核验。",
                    "judgment": "若字段事实依赖该补充表、附录或 source table，不能仅凭主文 PDF 判定 source 已支持。",
                    "impact": _impact("manual_review"),
                    "suggestion": action
                    or "补充下载相关材料；无法取得时，将受影响字段标为 ambiguous 或 source_unavailable。",
                    "source": "sources/*/manifest.json",
                }
            )
    return findings


def _source_conflict_severity(check: dict[str, Any], reviewed_findings: list[dict[str, Any]]) -> str:
    extra = check.get("extra") or {}
    if not ("reviewed_severity" in extra or "reviewed_finding_ref" in extra):
        return "blocking"
    severity = extra.get("reviewed_severity")
    ref = extra.get("reviewed_finding_ref")
    if severity not in {"blocking", "advisory"} or not isinstance(ref, dict):
        raise ValueError("Source conflict reviewed_severity requires a valid reviewed_finding_ref")
    if not any(
        item.get("finding_ref") == ref and item["severity"] == severity
        and (
            item.get("verdict") == "fail"
            or ref.get("pointer", "").startswith("/additional_findings/")
        )
        for item in reviewed_findings
    ):
        raise ValueError("Source conflict reviewed_finding_ref must match a valid Agent finding and reviewed_severity")
    return severity


def _input_gap_findings(
    case_root: Path,
    precheck: dict[str, Any],
    source_checks: list[dict[str, Any]],
    dataset_type: str,
) -> list[dict[str, Any]]:
    findings = []
    if not (case_root / "precheck" / "precheck.json").exists() and dataset_type == "process":
        findings.append(
            {
                "rule_id": "semantic.precheck.missing",
                "severity": "input_gap",
                "location": "precheck/precheck.json",
                "evidence": "未找到程序预检结果。",
                "judgment": "缺少确定性预检结果，无法完成完整审核的程序化复核部分。",
                "impact": _impact("input_gap"),
                "suggestion": "先运行 intake-review 或 check-rules 生成 precheck.json。",
                "source": "semantic-review",
            }
        )
    if not source_checks:
        checks_path = case_root / "source-checks" / "checks.json"
        evidence = (
            "source-checks/checks.json 存在但没有任何字段核验结果。"
            if checks_path.exists()
            else "未找到 source 字段核验结果。"
        )
        findings.append(
            {
                "rule_id": "semantic.source_checks.missing",
                "severity": "manual_review",
                "location": "source-checks/checks.json",
                "evidence": evidence,
                "judgment": "来源支持关系未完成核验，不能把来源代表性视为已通过。",
                "impact": _impact("manual_review"),
                "suggestion": "先读取 source 原文和 claims，由 Agent 完成语义核验并写入 source-checks/checks.json。",
                "source": "semantic-review",
            }
        )
    return findings


def _semantic_context_findings(context: dict[str, Any]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    dataset_type = str(context.get("dataset_type") or "")
    if not context.get("dataset_raw"):
        findings.append(
            {
                "rule_id": "semantic.dataset_raw.missing",
                "severity": "input_gap",
                "location": "snapshots/dataset.raw.json",
                "evidence": "未找到被审核数据集原始 JSON。",
                "judgment": "缺少原始数据会阻止复核标准化、source 引用和字段级判断。",
                "impact": _impact("input_gap"),
                "suggestion": "先运行 intake-review 下载并保存 dataset.raw.json。",
                "source": "semantic-context",
            }
        )
    if dataset_type == "process":
        findings.extend(_process_context_findings(context))
    elif dataset_type == "model":
        pass  # Model evidence is checked with the current case root by review_model.
    else:
        findings.append(
            {
                "rule_id": "semantic.dataset_type.unknown",
                "severity": "input_gap",
                "location": "输入类型",
                "evidence": f"dataset_type={dataset_type or 'unknown'}。",
                "judgment": "无法确认输入是过程数据集还是模型数据集，不能形成完整审核结论。",
                "impact": _impact("input_gap"),
                "suggestion": "补充过程或模型数据集 JSON，或显式说明审核对象类型。",
                "source": "semantic-context",
            }
        )
    return findings


def _process_context_findings(context: dict[str, Any]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    source_artifacts = context.get("source_artifacts") or []
    source_documents = context.get("source_documents") or []
    if source_artifacts and not source_documents:
        findings.append(
            {
                "rule_id": "process.source.document_availability",
                "severity": "input_gap",
                "location": "sources/*/extracted.md",
                "evidence": f"识别到 {len(source_artifacts)} 个 source artifact，但没有可读取的抽取文本。",
                "judgment": "无法核查 source 是否支持边界、年份、地区、技术路线或关键清单字段。",
                "impact": _impact("input_gap"),
                "suggestion": "补充可下载和可抽取的 source 文档，或提供页码、表格和数据处理说明。",
                "source": "semantic-context",
            }
        )
    return findings


def _has_platform_write(manifest: Any) -> bool:
    return bool(manifest.steps.get("platform_written")) or manifest.status in {
        "draft_saved",
        "submitted",
        "completed",
    }


def _source_summary(
    source_checks: list[dict[str, Any]],
    source_artifacts: list[dict[str, Any]],
    source_documents: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "artifact_count": len(source_artifacts),
        "artifact_status_counts": dict(Counter(str(item.get("status") or "") for item in source_artifacts)),
        "source_document_count": len(source_documents),
        "source_document_bytes": sum(int(item.get("bytes") or 0) for item in source_documents),
        "check_count": len(source_checks),
        "check_status_counts": dict(Counter(str(item.get("status") or "") for item in source_checks)),
    }


def _source_consistency_review(
    source_checks: list[dict[str, Any]],
    source_artifacts: list[dict[str, Any]],
    source_documents: list[dict[str, Any]],
    *,
    conflict_findings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    check_counts = Counter(str(item.get("status") or "") for item in source_checks)
    artifact_counts = Counter(str(item.get("status") or "") for item in source_artifacts)
    conflict_count = check_counts.get("conflict", 0)
    advisory_conflict_count = sum(
        item["severity"] == "advisory" for item in (conflict_findings or [])
    )
    blocking_conflict_count = conflict_count - advisory_conflict_count
    ambiguous_count = check_counts.get("ambiguous", 0)
    not_found_count = check_counts.get("not_found", 0)
    matched_count = check_counts.get("matched", 0)
    failed_artifact_count = sum(
        artifact_counts.get(status, 0)
        for status in ("source_unavailable", "download_failed", "extraction_failed")
    )
    if not source_checks and not source_artifacts:
        conclusion = "未核验"
        reason = "没有可用的 source 文档或字段核验结果。"
    elif failed_artifact_count:
        conclusion = "证据不足"
        reason = f"{failed_artifact_count} 个 source 文档不可用、下载失败或抽取失败。"
    elif conflict_count:
        conclusion = "不一致"
        reason = f"发现 {conflict_count} 个字段与 PDF/source 文本直接冲突。"
        if advisory_conflict_count:
            reason += f"其中 {advisory_conflict_count} 项经 Agent 复核为非阻断建议，{blocking_conflict_count} 项仍属阻断。"
    elif ambiguous_count:
        conclusion = "需人工确认"
        reason = f"{ambiguous_count} 个字段存在相关 source 证据，但不足以确认全部语义事实。"
    elif not_found_count:
        conclusion = "未完全证实"
        reason = (
            f"{matched_count} 个字段的语义事实得到 source 支持，"
            f"{not_found_count} 个字段未找到可支持的 source 证据。"
        )
    elif source_checks:
        conclusion = "一致"
        reason = f"{matched_count} 个字段的语义事实得到 source 支持，未发现直接冲突。"
    else:
        conclusion = "证据不足"
        reason = "已识别 source 文档，但没有字段级核验结果。"
    return {
        "layer": "pdf_source_consistency",
        "conclusion": conclusion,
        "reason": reason,
        "check_status_counts": dict(check_counts),
        "artifact_status_counts": dict(artifact_counts),
        "source_document_count": len(source_documents),
        "blocking_conflict_count": blocking_conflict_count,
        "advisory_conflict_count": advisory_conflict_count,
    }


def _rule_compliance_review(findings: list[dict[str, Any]]) -> dict[str, Any]:
    rule_findings = [
        item for item in findings if not _is_source_layer_finding(str(item.get("rule_id") or ""))
    ]
    summary = _summary(rule_findings)
    if summary["blocking"]:
        conclusion = "不符合规则"
        reason = f"规则审核发现 {summary['blocking']} 个阻断问题。"
    elif summary["input_gap"]:
        conclusion = "规则证据不足"
        reason = f"规则审核存在 {summary['input_gap']} 个信息缺口。"
    elif summary["manual_review"]:
        conclusion = "需人工确认"
        reason = f"规则审核存在 {summary['manual_review']} 个需要人工确认的问题。"
    elif summary["advisory"]:
        conclusion = "基本符合规则，有建议修改"
        reason = f"未发现阻断问题，但有 {summary['advisory']} 个建议修改。"
    else:
        conclusion = "符合规则"
        reason = "未发现阻断、建议、人工确认或信息缺口类规则问题。"
    return {
        "layer": "rule_compliance",
        "conclusion": conclusion,
        "reason": reason,
        "summary": summary,
    }


def _is_source_layer_finding(rule_id: str) -> bool:
    return rule_id.startswith(("source.", "semantic.source_checks", "process.source."))


def _source_limitations(
    source_checks: list[dict[str, Any]],
    source_artifacts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    limitations = [
        {
            "field": str(check.get("field") or ""),
            "status": str(check.get("status") or ""),
            "notes": str(check.get("notes") or ""),
            "source_ref_id": str(check.get("source_ref_id") or ""),
        }
        for check in source_checks
        if str(check.get("status") or "") in {"ambiguous", "not_found", "not_applicable"}
    ]
    limitations.extend(
        {
            "field": str(dict(item.get("ref") or {}).get("source_id") or "source artifact"),
            "status": str(item.get("status") or ""),
            "notes": str(item.get("error") or ""),
            "source_ref_id": str(dict(item.get("ref") or {}).get("source_id") or ""),
        }
        for item in source_artifacts
        if str(item.get("status") or "") in {"source_unavailable", "download_failed", "extraction_failed"}
    )
    return limitations


def _summary(findings: list[dict[str, Any]]) -> dict[str, int]:
    return {severity: sum(1 for item in findings if item["severity"] == severity) for severity in SEVERITIES}


def _conclusion(summary: dict[str, int]) -> str:
    if summary["blocking"]:
        return "不通过"
    if summary["input_gap"]:
        return "信息不足"
    if summary["manual_review"]:
        return "需人工确认"
    return "通过"


def _platform_conclusion(conclusion: str) -> str:
    return {
        "通过": "approved",
        "不通过": "rejected",
        "信息不足": "manual_review",
        "需人工确认": "manual_review",
    }[conclusion]


def _input_sufficiency(summary: dict[str, int]) -> str:
    return "不充分" if summary["input_gap"] else "充分"


def _impact(severity: str) -> str:
    return {
        "blocking": "影响通过；该问题需要修改后复核。",
        "advisory": "不单独影响通过，但影响表达清晰度或复用质量。",
        "manual_review": "可能影响结论，需要审核员或提交者补充确认。",
        "input_gap": "限制完整审核结论，需要补充证据。",
    }.get(severity, "需要复核。")


def _severity(value: Any) -> str:
    if value is None or value == "":
        return "manual_review"
    if not isinstance(value, str) or value not in SEVERITIES:
        raise ValueError(f"Invalid finding severity: {value!r}")
    return value


def _dataset_identity(manifest: Any, precheck: dict[str, Any]) -> dict[str, Any]:
    identity = dict(precheck.get("dataset") or {})
    name = dict(identity.get("name") or {})
    return {
        "id": manifest.dataset_id or identity.get("id") or "",
        "version": manifest.version or identity.get("version") or "",
        "name_zh": manifest.name_zh or name.get("zh") or "",
        "name_en": manifest.name_en or name.get("en") or "",
    }


def build_platform_result(result: dict[str, Any]) -> dict[str, Any]:
    """Derive the canonical platform-write payload from a semantic-review report."""
    return {
        "schema_version": PLATFORM_RESULT_SCHEMA_VERSION,
        "review_task_id": result["review_task_id"],
        "dataset_id": result["dataset_id"],
        "dataset_type": result["dataset_type"],
        "version": result["version"],
        "dataset_snapshot_sha256": result["dataset_snapshot_sha256"],
        "conclusion": result["platform_conclusion"],
        "summary": {
            "conclusion_zh": result["conclusion"],
            **result["summary"],
            "source_consistency": result["source_consistency"],
            "rule_compliance": result["rule_compliance"],
            "agent_review": result["agent_review"],
            "audit_completeness": result["audit_completeness"],
            "source_summary": result["source_summary"],
            "note": result["report_note"],
        },
        "findings": [
            {
                "id": f"{item.get('rule_id') or 'finding'}_{index}",
                "rule_id": item.get("rule_id") or "",
                "severity": item["severity"],
                "title": item["evidence"],
                "description": item["judgment"],
                "evidence": item["evidence"],
                "suggested_fix": item["suggestion"],
                "related_field": item["location"],
                "tags": [str(item.get("source") or "")] if item.get("source") else [],
            }
            for index, item in enumerate(result["findings"], 1)
        ],
        "auditor_notes": render_platform_return_opinion(result),
    }


_platform_result = build_platform_result


def _semantic_context_summary(context: dict[str, Any]) -> dict[str, Any]:
    rule_count = sum(
        int(bundle.get("rule_count") or 0)
        for bundle in context.get("rules", [])
        if isinstance(bundle, dict)
    )
    model_evidence = dict(context.get("model_evidence") or {})
    return {
        "reference_count": len(context.get("references") or []),
        "rule_count": rule_count,
        "source_document_count": len(context.get("source_documents") or []),
        "source_check_count": len(context.get("source_checks") or []),
        "has_dataset_raw": bool(context.get("dataset_raw")),
        "has_dataset_normalized": bool(context.get("dataset_normalized")),
        "linked_process_ref_count": len(model_evidence.get("linked_process_refs") or []),
        "linked_process_count": len(model_evidence.get("linked_processes") or []),
        "linked_process_precheck_count": len(model_evidence.get("linked_prechecks") or []),
    }


def _read_source_artifacts(case_root: Path) -> list[dict[str, Any]]:
    artifacts = []
    for path in sorted((case_root / "sources").glob("*/manifest.json")):
        try:
            relative = path.resolve().relative_to(case_root.resolve())
            resolve_evidence_ref(relative.as_posix(), case_root=case_root)
        except (OSError, ValueError, RuntimeError):
            continue
        payload = _read_optional_json(path, default={})
        if isinstance(payload, dict):
            payload["_manifest_path"] = str(path)
            artifacts.append(payload)
    return artifacts


def _read_source_documents(
    case_root: Path,
    source_artifacts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    documents = []
    for artifact in source_artifacts:
        manifest_path = Path(str(artifact.get("_manifest_path") or ""))
        try:
            manifest_path.resolve().relative_to(case_root.resolve())
        except (OSError, ValueError, RuntimeError):
            continue
        extracted_path_text = str(artifact.get("extracted_text_path") or "")
        if not extracted_path_text:
            continue
        extracted_path = Path(extracted_path_text)
        if not extracted_path.is_absolute():
            extracted_path = manifest_path.parent / extracted_path
        try:
            relative = extracted_path.resolve().relative_to(case_root.resolve())
            extracted_path = resolve_evidence_ref(relative.as_posix(), case_root=case_root).path
            text = extracted_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError, ValueError, RuntimeError):
            continue
        ref = dict(artifact.get("ref") or {})
        source_ref_id = str(
            ref.get("source_id")
            or ref.get("uri")
            or ref.get("url")
            or ref.get("path")
            or ref.get("label")
            or extracted_path.parent.name
        )
        text_bytes = len(text.encode("utf-8"))
        truncated = text_bytes > MAX_CONTEXT_TEXT_CHARS
        context_text = text[:MAX_CONTEXT_TEXT_CHARS]
        documents.append(
            {
                "source_ref_id": source_ref_id,
                "path": _case_relative_path(extracted_path, case_root),
                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "bytes": text_bytes,
                "truncated": truncated,
                "text": context_text,
            }
        )
    return documents


def _read_model_evidence(case_root: Path) -> dict[str, Any]:
    linked_refs = _read_optional_json(
        case_root / "snapshots" / "model-linked-process-refs.json",
        default=[],
    )
    if not isinstance(linked_refs, list):
        linked_refs = []
    linked_processes = []
    for path in sorted((case_root / "snapshots" / "linked-processes").glob("*.json")):
        payload = _read_optional_json(path, default={})
        if isinstance(payload, dict):
            process_id, process_version = process_snapshot_identity(payload)
            linked_processes.append(
                {
                    "path": str(path.relative_to(case_root)),
                    "id": process_id,
                    "version": process_version,
                }
            )
    linked_prechecks = []
    for path in sorted((case_root / "precheck" / "linked-processes").glob("*.precheck.json")):
        payload = _read_optional_json(path, default={})
        if isinstance(payload, dict):
            identity = dict(payload.get("dataset") or {})
            linked_prechecks.append(
                {
                    "path": str(path.relative_to(case_root)),
                    "dataset_id": identity.get("id") or "",
                    "summary": dict(payload.get("summary") or {}),
                    "conclusion": str(payload.get("conclusion") or ""),
                }
            )
    return {
        "linked_process_refs": linked_refs,
        "linked_processes": linked_processes,
        "linked_prechecks": linked_prechecks,
    }


def _read_optional_json(path: Path, *, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _case_path_label(path: Path, root: Path) -> str:
    try:
        return str(Path(path).relative_to(root / "cases"))
    except ValueError:
        return str(path)


def _case_relative_path(path: Path, case_root: Path) -> str:
    try:
        return str(Path(path).resolve().relative_to(case_root.resolve()))
    except ValueError:
        return str(path)
