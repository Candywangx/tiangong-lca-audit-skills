from __future__ import annotations

import json
from pathlib import Path

import pytest

from tiangong_audit.case_store import CaseStore
from tiangong_audit.contracts.agent_review import required_rule_ids
from tiangong_audit.contracts.execution import execution_plan
from tiangong_audit.contracts.rule_catalog import DEFAULT_RULES_DIR
from tiangong_audit.workflows import semantic_review
from tiangong_audit.workflows.semantic_review import MAX_CONTEXT_TEXT_CHARS
from tiangong_audit.workflows.semantic_review import _source_conflict_severity
from tiangong_audit.workflows.semantic_review import build_platform_result
from tiangong_audit.workflows.model_review import dataset_snapshot_sha256
from tiangong_audit.workflows.title_duplicate import check_title_duplicates


def test_semantic_review_stops_without_title_duplicate_check(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    (case_root / "snapshots/title-duplicate-check.json").unlink()

    with pytest.raises(ValueError, match="题目查重"):
        semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)

    assert not (case_root / "reports/semantic-review.json").exists()


def test_authored_platform_opinions_round_trip_without_changing_audit_findings(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path, claims={"process.reference_flow.unit": "t"})
    issue = {
        "verdict": "fail", "severity": "blocking", "location": "参考流 / 单位",
        "evidence": "来源第 3 页为 kg，录入单位为 t。", "judgment": "单位不符。",
        "suggestion": "请修正单位。", "evidence_refs": ["sources/source-001/extracted.md:p3"],
    }
    rule_id, optional_id = required_rule_ids("process")[:2]
    _write_agent_findings(case_root, overrides={rule_id: issue, optional_id: {
        **issue, "severity": "advisory", "location": "过程 → 一般性说明",
        "evidence": "说明使用英文缩写。", "judgment": "缩写含义不够清晰。",
        "suggestion": "建议首次出现时写全称。",
    }})
    _write_json(case_root / "precheck/precheck.json", {
        "dataset_type": "process", "findings": [{"rule_id": "process.units", **issue}],
    })
    _write_json(case_root / "source-checks/checks.json", [{
        "field": "process.reference_flow.unit", "status": "conflict",
        "source_ref_id": "source-1", "dataset_value": "t", "evidence": "kg", "page": 3,
    }])
    baseline = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    baseline_result = json.loads((case_root / "reports/semantic-review.json").read_text())
    authored = [{
        "severity": "blocking", "text": "参考流单位与来源第 3 页不一致。请按 kg 基准核对并修正清单。",
        "finding_refs": [
            {"path": "agent-review/agent-findings.json", "pointer": "/rule_reviews/0"},
            {"path": "precheck/precheck.json", "pointer": "/findings/0"},
            {"path": "source-checks/checks.json", "pointer": "/0"},
        ],
    }]
    _write_json(case_root / "agent-review/platform-opinions.json", {"items": authored})

    result = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    semantic = json.loads((case_root / "reports/semantic-review.json").read_text())
    context = json.loads((case_root / "reports/semantic-context.json").read_text())
    platform = json.loads((case_root / "reports/audit-result.platform.json").read_text())
    markdown = (case_root / "reports/semantic-review.md").read_text()
    assert result["conclusion"] == baseline["conclusion"] == "不通过"
    assert semantic["findings"] == baseline_result["findings"]
    assert semantic["platform_opinions"] == context["platform_opinions"] == authored
    assert semantic["platform_opinions_present"] is context["platform_opinions_present"] is True
    expected = "## 平台退回意见\n\n请修改\n①" + authored[0]["text"] + "\n"
    assert markdown.endswith(expected)
    assert platform["auditor_notes"] == expected
    assert "sources" not in expected
    del semantic["platform_opinions_present"]
    replayed = build_platform_result(semantic)["auditor_notes"]
    assert authored[0]["text"] in replayed
    assert "建议首次出现时写全称" in replayed


def test_empty_selection_suppresses_optional_notes_but_preserves_findings_and_legacy_replay(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_agent_findings(case_root, overrides={required_rule_ids("process")[0]: {
        "verdict": "fail", "severity": "advisory", "location": "过程 → 一般性说明",
        "evidence": "说明使用英文缩写。", "judgment": "缩写含义不够清晰。",
        "suggestion": "建议首次出现时写全称。", "evidence_refs": ["snapshots/dataset.raw.json"],
    }})
    semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    baseline = json.loads((case_root / "reports/semantic-review.json").read_text())
    original = json.loads((case_root / "reports/audit-result.platform.json").read_text())
    assert baseline["platform_opinions_present"] is False
    assert "建议首次出现时写全称" in original["auditor_notes"]

    _write_json(case_root / "agent-review/platform-opinions.json", {"items": []})
    semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    selected = json.loads((case_root / "reports/semantic-review.json").read_text())
    platform = json.loads((case_root / "reports/audit-result.platform.json").read_text())
    assert selected["platform_opinions_present"] is True
    assert selected["findings"] == baseline["findings"]
    assert platform["findings"] == original["findings"]
    assert platform["auditor_notes"] == "## 平台退回意见\n\n无\n"
    del selected["platform_opinions_present"]
    assert build_platform_result(selected)["auditor_notes"] == original["auditor_notes"]


def test_explicit_input_gap_is_preserved_and_blank_cannot_judge_is_not_promoted(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    ids = required_rule_ids("process")
    _write_agent_findings(case_root, overrides={
        ids[0]: {
            "verdict": "cannot_judge", "severity": "input_gap", "location": "参考流 / 折算依据",
            "evidence": "尚未提供产品质量与体积的折算依据。", "judgment": "目前无法核对清单基准。",
            "suggestion": "请提供密度及其来源。", "evidence_refs": ["snapshots/dataset.raw.json"],
        },
        ids[1]: {"verdict": "cannot_judge", "judgment": "原文待读取。", "severity": ""},
    })
    authored = [{
        "severity": "input_gap", "text": "产品清单缺少质量与体积的折算依据。请提供密度及其来源。",
        "finding_refs": [{"path": "agent-review/agent-findings.json", "pointer": "/rule_reviews/0"}],
    }]
    _write_json(case_root / "agent-review/platform-opinions.json", {"items": authored})

    semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    semantic = json.loads((case_root / "reports/semantic-review.json").read_text())
    findings = {item["rule_id"]: item for item in semantic["findings"]}
    assert findings[ids[0]]["severity"] == "input_gap"
    assert findings[ids[1]]["severity"] == "manual_review"
    opinion = (case_root / "reports/semantic-review.md").read_text().split("## 平台退回意见", 1)[1]
    assert "请补充\n①" in opinion
    assert "请确认" not in opinion.splitlines()


@pytest.mark.parametrize("payload", [None, [], {}, {"items": "invalid"}, {"items": [{
    "severity": "blocking", "text": "无法核验的意见。", "finding_refs": [
        {"path": "agent-review/agent-findings.json", "pointer": "/rule_reviews/0"},
    ],
}]}])
def test_invalid_authored_opinion_file_fails_before_replacing_reports(tmp_path, payload):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_agent_findings(case_root)
    semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    report = case_root / "reports/semantic-review.md"
    previous = report.read_bytes()
    _write_json(case_root / "agent-review/platform-opinions.json", payload)
    with pytest.raises(ValueError):
        semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    assert report.read_bytes() == previous


def test_source_tool_failures_remain_internal_with_authored_opinions(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_agent_findings(case_root)
    _write_json(case_root / "sources/source-001/manifest.json", {
        "ref": {"source_id": "source-1"}, "status": "extraction_failed", "error": "tool timeout",
    })
    _write_json(case_root / "agent-review/platform-opinions.json", {"items": []})
    semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    semantic = json.loads((case_root / "reports/semantic-review.json").read_text())
    tool_finding = next(item for item in semantic["findings"] if item["rule_id"] == "source.artifact.unavailable")
    assert tool_finding["platform_actionable"] is False
    platform = json.loads((case_root / "reports/audit-result.platform.json").read_text())
    assert platform["auditor_notes"] == "## 平台退回意见\n\n无\n"


@pytest.mark.parametrize("invalid", [False, "missing", "wrong_severity", "passed_rule"])
def test_source_conflict_severity_requires_matching_valid_agent_finding(tmp_path, invalid):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path, claims={"process.cutoff.zh": "覆盖比例"}, extracted_text="费用比例")
    rule_id = required_rule_ids("process")[0]
    _write_agent_findings(case_root, overrides={rule_id: {
        "verdict": "fail", "severity": "advisory", "location": "描述 / 覆盖范围",
        "evidence": "来源仅说明费用比例。", "judgment": "该比例的描述需澄清。",
        "suggestion": "请改为费用比例。", "evidence_refs": ["sources/source-001/extracted.md:p3"],
    }})
    extra = {"reviewed_severity": "advisory", "reviewed_finding_ref": {
        "path": "agent-review/agent-findings.json", "pointer": "/rule_reviews/0",
    }}
    if invalid == "missing":
        extra["reviewed_finding_ref"]["pointer"] = "/rule_reviews/404"
    elif invalid == "wrong_severity":
        extra["reviewed_severity"] = "blocking"
    elif invalid == "passed_rule":
        extra["reviewed_finding_ref"]["pointer"] = "/rule_reviews/1"
    _write_json(case_root / "source-checks/checks.json", [{
        "field": "process.cutoff.zh", "dataset_value": "覆盖比例", "status": "conflict", "source_ref_id": "source-1",
        "dataset_value": "覆盖比例", "evidence": "费用比例", "extra": extra,
    }])
    if invalid:
        with pytest.raises(ValueError, match="reviewed"):
            semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
        return
    semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    semantic = json.loads((case_root / "reports/semantic-review.json").read_text())
    derived = next(item for item in semantic["findings"] if item["rule_id"] == "source.field.conflict")
    assert derived["severity"] == "advisory"
    assert derived["reviewed_finding_ref"] == extra["reviewed_finding_ref"]
    assert semantic["source_consistency"]["conclusion"] == "不一致"
    assert semantic["source_consistency"]["blocking_conflict_count"] == 0
    assert semantic["source_consistency"]["advisory_conflict_count"] == 1
    assert semantic["conclusion"] == "通过"


@pytest.mark.parametrize("status, conclusion", [("conflict", "不通过"), ("ambiguous", "需人工确认"), ("not_found", "需人工确认")])
def test_reviewed_advisory_does_not_remove_other_source_limits(tmp_path, status, conclusion):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path, claims={"process.cutoff.zh": "覆盖比例", "process.time.referenceYear": "2024"}, extracted_text="来源中的范围；2023")
    _write_agent_findings(case_root, overrides={required_rule_ids("process")[0]: {
        "verdict": "fail", "severity": "advisory", "location": "描述 / 范围",
        "evidence": "来源使用不同描述。", "judgment": "需澄清描述。", "suggestion": "请澄清描述。",
        "evidence_refs": ["sources/source-001/extracted.md:p3"],
    }})
    _write_json(case_root / "source-checks/checks.json", [
        {"field": "process.cutoff.zh", "dataset_value": "覆盖比例", "status": "conflict", "source_ref_id": "source-1",
         "evidence": "来源中的范围", "extra": {"reviewed_severity": "advisory", "reviewed_finding_ref": {
             "path": "agent-review/agent-findings.json", "pointer": "/rule_reviews/0",
         }}},
        {"field": "process.time.referenceYear", "status": status,
         "dataset_value": "2024", "source_ref_id": "source-1", "evidence": "2023"},
    ])
    summary = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    assert summary["conclusion"] == conclusion


@pytest.mark.parametrize("origin", ["precheck", "agent", "additional"])
@pytest.mark.parametrize("severity", ["unknown", "", None])
def test_unknown_source_severity_cannot_be_laundered_into_a_manual_opinion(tmp_path, origin, severity):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    issue = {"severity": severity, "location": "产品 / 单位", "evidence": "单位待核实。",
             "judgment": "单位不明确。", "suggestion": "请核对单位。"}
    if origin == "agent":
        _write_agent_findings(case_root, overrides={required_rule_ids("process")[0]: {
            **issue, "verdict": "cannot_judge",
        }})
        ref = {"path": "agent-review/agent-findings.json", "pointer": "/rule_reviews/0"}
    elif origin == "additional":
        _write_agent_findings(case_root)
        path = case_root / "agent-review/agent-findings.json"
        payload = json.loads(path.read_text())
        payload["additional_findings"] = [{"rule_id": "process.example", **issue}]
        _write_json(path, payload)
        ref = {"path": "agent-review/agent-findings.json", "pointer": "/additional_findings/0"}
    else:
        _write_agent_findings(case_root)
        _write_json(case_root / "precheck/precheck.json", {"dataset_type": "process", "findings": [issue]})
        ref = {"path": "precheck/precheck.json", "pointer": "/findings/0"}
    _write_json(case_root / "agent-review/platform-opinions.json", {"items": [{
        "severity": "manual_review", "text": "单位待核实。请核对单位。", "finding_refs": [ref],
    }]})
    with pytest.raises(ValueError, match="severity|actionable|Unknown platform opinion finding_ref"):
        semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)


def test_agent_authored_source_issue_is_not_confused_with_a_tool_limitation(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_agent_findings(case_root)
    path = case_root / "agent-review/agent-findings.json"
    payload = json.loads(path.read_text())
    payload["additional_findings"] = [{
        "rule_id": "source.identity.clarify", "severity": "advisory", "location": "来源 / 署名",
        "evidence": "来源作者姓名缺少中间名。", "judgment": "补齐署名便于检索。", "suggestion": "请补齐姓名。", "evidence_refs": ["sources/source-001/extracted.md"],
    }]
    _write_json(path, payload)
    authored = [{"severity": "advisory", "text": "来源作者姓名缺少中间名。请补齐姓名，便于检索。", "finding_refs": [
        {"path": "agent-review/agent-findings.json", "pointer": "/additional_findings/0"},
    ]}]
    _write_json(case_root / "agent-review/platform-opinions.json", {"items": authored})
    semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    platform = json.loads((case_root / "reports/audit-result.platform.json").read_text())
    assert platform["auditor_notes"].endswith("建议优化\n①" + authored[0]["text"] + "\n")


@pytest.mark.parametrize("override_source", [False, True])
def test_cannot_judge_advisory_cannot_approve_or_downgrade_source_conflict(tmp_path, override_source):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_agent_findings(case_root, overrides={required_rule_ids("process")[0]: {
        "verdict": "cannot_judge", "severity": "advisory", "judgment": "尚未核实该规则。",
    }})
    check = {"field": "process.name.zh", "dataset_value": "叶片制造", "status": "matched", "source_ref_id": "source-1", "evidence": "产品"}
    if override_source:
        check.update({"status": "conflict", "extra": {
            "reviewed_severity": "advisory", "reviewed_finding_ref": {
                "path": "agent-review/agent-findings.json", "pointer": "/rule_reviews/0",
            },
        }})
    _write_json(case_root / "source-checks/checks.json", [check])
    if override_source:
        with pytest.raises(ValueError, match="reviewed_finding_ref"):
            semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    else:
        result = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
        assert result["conclusion"] == "信息不足"
        assert result["agent_review"]["rule_review_errors"]


def test_source_override_requires_original_fail_verdict_not_just_normalized_severity():
    ref = {"path": "agent-review/agent-findings.json", "pointer": "/rule_reviews/0"}
    check = {"extra": {"reviewed_severity": "advisory", "reviewed_finding_ref": ref}}
    pending = {"finding_ref": ref, "severity": "advisory", "verdict": "cannot_judge"}
    with pytest.raises(ValueError, match="reviewed"):
        _source_conflict_severity(check, [pending])


def test_semantic_review_merges_precheck_source_checks_and_agent_gaps(tmp_path):
    _write_skill_contract_files(tmp_path)
    store = CaseStore(tmp_path / "cases")
    manifest = store.create_case(
        review_id="review-1",
        batch_id="20260707-member",
        dataset_id="dataset-1",
        version="01.01.000",
        dataset_type="process",
        name_zh="叶片制造",
        name_en="Blades manufacture",
    )
    case_root = tmp_path / "cases" / manifest.case_dir
    _write_clear_title_check(case_root)
    _write_json(
        case_root / "snapshots/dataset.raw.json",
        {"processDataSet": {"processInformation": {"dataSetInformation": {
            "name": {"baseName": [{"@xml:lang": "zh", "#text": "叶片制造"}]}
        }}}},
    )
    _write_json(case_root / "source-checks/claims.json", {"process.name.zh": "叶片制造", "process.route.en": "Blade diameter 151 m", "process.dataset_type": "Unit process, black box"})
    precheck = {
        "dataset": {
            "id": "dataset-1",
            "version": "01.01.000",
            "name": {"zh": "叶片制造", "en": "Blades manufacture"},
        },
        "dataset_type": "process",
        "findings": [
            {
                "rule_id": "process.flow.semantic_match",
                "severity": "blocking",
                "location": "输入/输出 / 风轮机叶片",
                "evidence": "缺少流类型、流分类。",
                "judgment": "缺失元数据会影响检索、连接或流角色判断。",
                "suggestion": "补充该流的流类型、流分类。",
            }
        ],
        "summary": {"blocking": 1, "advisory": 0, "manual_review": 0, "input_gap": 0},
    }
    _write_json(case_root / "precheck/precheck.json", precheck)
    _write_json(
        case_root / "source-checks/checks.json",
        [
            {
                "field": "process.name.zh",
                "dataset_value": "叶片制造",
                "source_ref_id": "source-1",
                "status": "not_found",
                "notes": "Dataset value was not found in extracted source text",
            },
            {
                "field": "process.route.en",
                "dataset_value": "Blade diameter 151 m",
                "source_ref_id": "source-1",
                "status": "conflict",
                "evidence": "rotor diameter of 151 meters",
                "notes": "Source value is 'rotor diameter of 151 meters'",
            },
            {
                "field": "process.dataset_type",
                "dataset_value": "Unit process, black box",
                "source_ref_id": "source-1",
                "status": "ambiguous",
                "evidence": "process-based life cycle inventory",
                "notes": "Source contains related evidence, but not all required semantic facts were supported",
            },
        ],
    )
    _write_json(
        case_root / "sources/source-001/manifest.json",
        {
            "ref": {"source_id": "source-1"},
            "status": "extracted",
            "extracted_text_path": "extracted.md",
        },
    )
    (case_root / "sources/source-001/extracted.md").write_text(
        "# Page 3\n\nrotor diameter of 151 meters",
        encoding="utf-8",
    )

    summary = semantic_review(
        "review-1",
        root=tmp_path,
        batch_id="20260707-member",
        case_store=store,
    )

    assert summary["conclusion"] == "不通过"
    assert summary["platform_conclusion"] == "rejected"
    assert summary["summary"]["blocking"] == 2
    assert summary["source_consistency"]["conclusion"] == "不一致"
    assert summary["rule_compliance"]["conclusion"] == "不符合规则"
    assert summary["source_summary"]["check_status_counts"] == {
        "ambiguous": 1,
        "conflict": 1,
        "not_found": 1,
    }
    assert summary["source_summary"]["source_document_count"] == 1
    assert summary["agent_review"]["present"] is False
    assert summary["audit_completeness"]["complete"] is False
    assert "agent_review_missing" in summary["audit_completeness"]["missing"]

    semantic = json.loads((case_root / "reports/semantic-review.json").read_text(encoding="utf-8"))
    assert "skill/tiangong-lca-audit/references/process-audit.md" in {
        item["path"] for item in semantic["references_used"]
    }
    assert semantic["source_limitations"][0]["status"] == "not_found"
    assert any(item["status"] == "ambiguous" for item in semantic["source_limitations"])
    assert semantic["source_consistency"]["layer"] == "pdf_source_consistency"
    assert semantic["rule_compliance"]["layer"] == "rule_compliance"
    assert semantic["semantic_context_summary"]["source_document_count"] == 1
    finding_rule_ids = {item["rule_id"] for item in semantic["findings"]}
    assert "semantic.agent_review.missing" in finding_rule_ids
    assert "source.check.ambiguous" in finding_rule_ids
    context = json.loads((case_root / "reports/semantic-context.json").read_text(encoding="utf-8"))
    assert context["references"][0]["content"]
    assert context["rules"][0]["rule_ids"]
    assert context["agent_review_present"] is False
    assert "rotor diameter" in context["source_documents"][0]["text"]

    platform = json.loads(
        (case_root / "reports/audit-result.platform.json").read_text(encoding="utf-8")
    )
    assert platform["conclusion"] == "rejected"
    assert platform["summary"]["source_consistency"]["conclusion"] == "不一致"
    assert platform["summary"]["rule_compliance"]["conclusion"] == "不符合规则"
    assert all("not_found" not in item["title"] for item in platform["findings"])

    updated = store.get_case("review-1", batch_id="20260707-member")
    # Audit inputs are incomplete (no agent review), so the case must not be
    # promoted to reported.
    assert updated.status != "reported"
    assert updated.steps["semantic_reviewed"] is True
    assert updated.steps["reported"] is False
    assert updated.steps["platform_written"] is False
    assert "semantic_context" in updated.artifacts


def test_semantic_review_does_not_downgrade_saved_draft_case(tmp_path):
    _write_skill_contract_files(tmp_path)
    store = CaseStore(tmp_path / "cases")
    manifest = store.create_case(
        review_id="review-1",
        batch_id="20260707-member",
        dataset_id="dataset-1",
        version="01.01.000",
        dataset_type="process",
        name_zh="叶片制造",
    )
    manifest.status = "draft_saved"
    manifest.platform_state = "draft_saved"
    manifest.set_step("platform_written", True)
    store.write_case(manifest)
    case_root = tmp_path / "cases" / manifest.case_dir
    _write_clear_title_check(case_root)
    _write_json(
        case_root / "precheck/precheck.json",
        {
            "dataset_type": "process",
            "findings": [],
            "summary": {"blocking": 0, "advisory": 0, "manual_review": 0, "input_gap": 0},
        },
    )
    _write_json(case_root / "source-checks/checks.json", [])

    semantic_review(
        "review-1",
        root=tmp_path,
        batch_id="20260707-member",
        case_store=store,
    )

    updated = store.get_case("review-1", batch_id="20260707-member")
    assert updated.status == "draft_saved"
    assert updated.steps["semantic_reviewed"] is True
    assert updated.steps["platform_written"] is True


def test_semantic_review_surfaces_related_artifact_requirements(tmp_path):
    _write_skill_contract_files(tmp_path)
    store = CaseStore(tmp_path / "cases")
    manifest = store.create_case(
        review_id="review-1",
        batch_id="20260708-admin",
        dataset_id="dataset-1",
        version="01.01.000",
        dataset_type="process",
        name_zh="叶片制造",
    )
    case_root = tmp_path / "cases" / manifest.case_dir
    _write_clear_title_check(case_root)
    _write_json(
        case_root / "snapshots/dataset.raw.json",
        {"processDataSet": {"processInformation": {"dataSetInformation": {
            "name": {"baseName": [{"@xml:lang": "zh", "#text": "叶片制造"}]}
        }}}},
    )
    _write_json(
        case_root / "precheck/precheck.json",
        {
            "dataset_type": "process",
            "findings": [],
            "summary": {"blocking": 0, "advisory": 0, "manual_review": 0, "input_gap": 0},
        },
    )
    _write_json(case_root / "source-checks/checks.json", [])
    _write_json(
        case_root / "sources/source-001/manifest.json",
        {
            "ref": {"source_id": "source-1"},
            "status": "extracted",
            "extracted_text_path": "extracted.md",
            "related_artifact_requirements": [
                {
                    "kind": "supplementary_material",
                    "reference": "Supplementary Table S8",
                    "status": "requires_followup",
                    "action": "Download Supplementary Table S8 before source judgment.",
                }
            ],
        },
    )
    (case_root / "sources/source-001/extracted.md").write_text(
        "See Supplementary Table S8 for blade material details.",
        encoding="utf-8",
    )

    semantic_review(
        "review-1",
        root=tmp_path,
        batch_id="20260708-admin",
        case_store=store,
    )

    semantic = json.loads((case_root / "reports/semantic-review.json").read_text(encoding="utf-8"))
    assert any(
        item["rule_id"] == "source.related_artifact.requires_followup"
        and "Supplementary Table S8" in item["evidence"]
        for item in semantic["findings"]
    )


def test_complete_agent_review_and_matched_sources_allow_pass(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_json(
        case_root / "source-checks/claims.json",
        {"process.name.zh": "叶片制造", "process.time.referenceYear": "2024"},
    )
    _write_json(
        case_root / "source-checks/checks.json",
        [
            {
                "field": "process.name.zh",
                "dataset_value": "叶片制造",
                "source_ref_id": "source-1",
                "status": "matched",
                "evidence": "blade manufacture",
                "page": 3,
            },
            {
                "field": "process.time.referenceYear",
                "dataset_value": "2024",
                "source_ref_id": "source-1",
                "status": "matched",
                "evidence": "data collected in 2024",
                "page": 4,
            },
        ],
    )
    _write_agent_findings(case_root, verdict="pass")

    summary = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)

    assert summary["agent_review"]["present"] is True
    assert summary["agent_review"]["valid"] is True
    assert summary["audit_completeness"]["complete"] is True
    assert summary["source_consistency"]["conclusion"] == "一致"
    assert summary["conclusion"] == "通过"
    assert summary["platform_conclusion"] == "approved"

    updated = store.get_case("review-1", batch_id="b-1")
    assert updated.status == "reported"
    assert updated.steps["reported"] is True
    assert updated.steps["agent_reviewed"] is True


def test_agent_fail_verdict_becomes_blocking_finding(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_json(case_root / "source-checks/checks.json", [
        {
            "field": "process.name.zh",
            "dataset_value": "叶片制造",
            "source_ref_id": "source-1",
            "status": "matched",
            "evidence": "blade manufacture",
        }
    ])
    overrides = {
        "process.type.boundary_match": {
            "verdict": "fail",
            "severity": "blocking",
            "location": "建模信息 / 数据集类型",
            "evidence": "数据集类型为 LCI result，但清单为单一未聚合过程。",
            "judgment": "数据集类型与边界证据不匹配。",
            "suggestion": "改为 Unit process 或补充聚合层级证据。",
            "evidence_refs": ["snapshots/dataset.raw.json"],
        }
    }
    _write_agent_findings(case_root, verdict="pass", overrides=overrides)

    summary = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)

    assert summary["conclusion"] == "不通过"
    semantic = json.loads((case_root / "reports/semantic-review.json").read_text(encoding="utf-8"))
    finding = next(
        item for item in semantic["findings"]
        if item["rule_id"] == "process.type.boundary_match"
    )
    assert finding["severity"] == "blocking"
    assert finding["source"].startswith("agent-review")
    platform = json.loads(
        (case_root / "reports/audit-result.platform.json").read_text(encoding="utf-8")
    )
    assert any(
        item["rule_id"] == "process.type.boundary_match" for item in platform["findings"]
    )


def test_ambiguous_and_unverified_core_claims_cap_conclusion(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_json(
        case_root / "source-checks/claims.json",
        {
            "process.name.zh": "叶片制造",
            "process.geography.location.zh": "江苏如东",
            "process.exchange.input.1.flow_type": "Product flow",
        },
    )
    _write_json(
        case_root / "source-checks/checks.json",
        [
            {
                "field": "process.name.zh",
                "dataset_value": "叶片制造",
                "source_ref_id": "source-1",
                "status": "ambiguous",
                "evidence": "wind turbine blade production",
            }
        ],
    )
    _write_agent_findings(case_root, verdict="pass")

    summary = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)

    # Even with a complete agent review, ambiguous plus unverified core claims
    # must keep the overall conclusion away from 通过.
    assert summary["conclusion"] == "需人工确认"
    semantic = json.loads((case_root / "reports/semantic-review.json").read_text(encoding="utf-8"))
    rule_ids = {item["rule_id"] for item in semantic["findings"]}
    assert "source.check.ambiguous" in rule_ids
    assert "source.core_claim.unverified" in rule_ids
    core_finding = next(
        item for item in semantic["findings"] if item["rule_id"] == "source.core_claim.unverified"
    )
    # Exchange metadata fields never appear in papers; they must not be
    # counted as unverified core facts.
    assert "flow_type" not in core_finding["evidence"]
    assert "process.geography.location.zh" in core_finding["evidence"]


def test_overall_conclusion_never_beats_source_layer(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    # No checks at all: source layer is 证据不足/未核验 territory.
    _write_agent_findings(case_root, verdict="pass")

    summary = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)

    assert summary["conclusion"] != "通过"
    assert summary["platform_conclusion"] != "approved"


def test_truncated_source_document_requires_read_acknowledgment(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(
        tmp_path,
        extracted_text="A" * (MAX_CONTEXT_TEXT_CHARS + 100),
    )
    _write_json(case_root / "source-checks/checks.json", [
        {
            "field": "process.name.zh",
            "dataset_value": "叶片制造",
            "source_ref_id": "source-1",
            "status": "matched",
            "evidence": "blade manufacture",
        }
    ])
    _write_agent_findings(case_root, verdict="pass")

    summary = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    semantic = json.loads((case_root / "reports/semantic-review.json").read_text(encoding="utf-8"))
    assert any(
        item["rule_id"] == "source.document.truncated_context"
        for item in semantic["findings"]
    )
    assert summary["conclusion"] == "需人工确认"

    # Acknowledging the full read clears the finding.
    _write_agent_findings(
        case_root,
        verdict="pass",
        source_documents_read=["sources/source-001/extracted.md"],
    )
    semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    semantic = json.loads((case_root / "reports/semantic-review.json").read_text(encoding="utf-8"))
    assert not any(
        item["rule_id"] == "source.document.truncated_context"
        for item in semantic["findings"]
    )


def test_invalid_agent_findings_block_pass_with_input_gap(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_json(case_root / "source-checks/checks.json", [
        {
            "field": "process.name.zh",
            "dataset_value": "叶片制造",
            "source_ref_id": "source-1",
            "status": "matched",
            "evidence": "blade manufacture",
        }
    ])
    # fail verdict without severity/suggestion/evidence_refs → contract errors
    payload = {
        "schema_version": "tiangong-audit-agent-findings-v1",
        "review_id": "review-1",
        "dataset_type": "process",
        "reviewed_by": "agent",
        "rule_reviews": [
            {"rule_id": rule_id, "verdict": "fail"}
            for rule_id in required_rule_ids("process")
        ],
        "additional_findings": [],
    }
    _write_json(case_root / "agent-review/agent-findings.json", payload)

    summary = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)

    assert summary["agent_review"]["valid"] is False
    assert summary["conclusion"] in {"信息不足", "不通过"}
    semantic = json.loads((case_root / "reports/semantic-review.json").read_text(encoding="utf-8"))
    assert any(
        item["rule_id"] == "semantic.agent_review.invalid" for item in semantic["findings"]
    )


def _write_clear_title_check(case_root: Path, raw: dict | None = None) -> None:
    row = {
        "id": "dataset-1", "version": "01.01.000",
        "json": {"processDataSet": {"processInformation": {"dataSetInformation": {
            "name": {"baseName": [{"@xml:lang": "zh", "#text": "叶片制造"}]}
        }}}},
    }

    if raw is not None:
        row['json'] = raw

    class SearchAPI:
        def search_title(self, dataset_type, language, title):
            return [row]

    check = check_title_duplicates(row, "process", SearchAPI())
    _write_json(case_root / "snapshots/title-duplicate-check.json", check)
    _write_json(case_root / "snapshots/dataset.raw.json", row["json"])


def _create_clean_process_case(tmp_path: Path, *, extracted_text: str = "blade manufacture 2024\n# Page 4\ndata collected in 2024", claims: dict | None = None):
    store = CaseStore(tmp_path / "cases")
    manifest = store.create_case(
        review_id="review-1",
        batch_id="b-1",
        dataset_id="dataset-1",
        version="01.01.000",
        dataset_type="process",
        name_zh="叶片制造",
        name_en="Blades manufacture",
    )
    case_root = tmp_path / "cases" / manifest.case_dir
    _write_clear_title_check(case_root,
        {"processDataSet": {"processInformation": {"dataSetInformation": {
            "name": {"baseName": [{"@xml:lang": "zh", "#text": "叶片制造"}]}
        }}, "modellingAndValidation": {
            "LCIMethodAndAllocation": {"typeOfDataSet": "Unit process, single operation"},
            "dataSourcesTreatmentAndRepresentativeness": {
                "dataCutOffAndCompletenessPrinciples": "已复核全部原料与能耗，无截断。"}},
        "exchanges": {"exchange": {"@dataSetInternalID": "0", "exchangeDirection": "Output",
            "referenceToFlowDataSet": {"@refObjectId": "f1", "@version": "v1"},
            "flowDataSet": {"flowInformation": {"dataSetInformation": {"UUID": "f1"}},
                "administrativeInformation": {"publicationAndOwnership": {"dataSetVersion": "v1"}}}}}}},
    )
    _write_json(
        case_root / "precheck/precheck.json",
        {
            "dataset_type": "process",
            "findings": [],
            "summary": {"blocking": 0, "advisory": 0, "manual_review": 0, "input_gap": 0},
        },
    )
    _write_json(
        case_root / "sources/source-001/manifest.json",
        {
            "ref": {"source_id": "source-1"},
            "status": "extracted",
            "extracted_text_path": "extracted.md",
        },
    )
    (case_root / "sources/source-001/extracted.md").write_text(
        "# Page 3\nblade manufacture\n" + extracted_text, encoding="utf-8"
    )
    _write_json(case_root / "source-checks/claims.json", claims if claims is not None else {"process.name.zh": "叶片制造"})
    return store, case_root


def _write_agent_findings(
    case_root: Path,
    *,
    verdict: str = "pass",
    overrides: dict | None = None,
    source_documents_read: list[str] | None = None,
) -> None:
    overrides = overrides or {}
    rule_reviews = []
    for rule_id in required_rule_ids("process"):
        if rule_id in overrides:
            review = {"rule_id": rule_id, **overrides[rule_id]}
        else:
            review = {
                "rule_id": rule_id,
                "verdict": verdict,
                "location": "过程信息",
                "evidence": "字段与 source 摘录一致。",
                "judgment": "该规则在现有证据下满足。",
                "suggestion": "",
                "severity": "",
                "evidence_refs": ["sources/source-001/extracted.md:p3"],
            }
        rule_reviews.append(review)
    payload = {
        "schema_version": "tiangong-audit-agent-findings-v1",
        "review_id": "review-1",
        "dataset_id": "dataset-1",
        "dataset_version": "01.01.000",
        "dataset_snapshot_sha256": _current_snapshot_sha256(case_root),
        "dataset_type": "process",
        "reviewed_by": "agent",
        "source_documents_read": source_documents_read or [],
        "rule_reviews": rule_reviews,
        "additional_findings": [],
    }
    raw = json.loads((case_root / "snapshots/dataset.raw.json").read_text())
    payload["execution"] = execution_plan("process", raw)
    reviews = {review["rule_id"]: review for review in rule_reviews}
    for layer in payload["execution"].values():
        for row in layer["rows"]:
            row.update(reason="合成过程范围", evidence_refs=["snapshots/dataset.raw.json"])
            if row["mode"] == "conditional":
                row.update(screen="not_triggered", objects=[])
                continue
            outcome = reviews.get(row["rule_id"], {}).get("verdict", "pass")
            row["verdict"] = outcome
            step = "skipped" if outcome == "not_applicable" else outcome
            for obj in row["objects"]:
                obj.update(steps=[step] * 3, fact="合成数据", judgment="核对原始交换",
                           action="按证据处理", evidence_refs=row["evidence_refs"])
    _write_json(case_root / "agent-review/agent-findings.json", payload)


def _current_snapshot_sha256(case_root: Path) -> str:
    return dataset_snapshot_sha256(
        json.loads((case_root / "snapshots/dataset.raw.json").read_text(encoding="utf-8"))
    )


def _write_skill_contract_files(root: Path) -> None:
    files = {
        "skill/tiangong-lca-audit/SKILL.md": "# Skill\n",
        "skill/tiangong-lca-audit/references/input-contract.md": "# Input\n",
        "skill/tiangong-lca-audit/references/audit-policy.md": "# Policy\n",
        "skill/tiangong-lca-audit/references/output-contract.md": "# Output\n",
        "skill/tiangong-lca-audit/references/process-audit.md": "# Process\n",
        **{f"skill/tiangong-lca-audit/rules/{filename}": (DEFAULT_RULES_DIR / filename).read_text()
           for filename in ("common.json", "process.json")},
    }
    for relative_path, value in files.items():
        path = root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(value, str):
            path.write_text(value, encoding="utf-8")
        else:
            path.write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")


@pytest.mark.parametrize("fault", ["missing", "legacy", "duplicate"])
def test_execution_catalog_cannot_be_silently_bypassed(tmp_path, fault):
    _write_skill_contract_files(tmp_path)
    store, _ = _create_clean_process_case(tmp_path)
    path = tmp_path / "skill/tiangong-lca-audit/rules/process.json"
    bundle = json.loads(path.read_text())
    if fault == "missing":
        bundle["rules"].pop()
    elif fault == "legacy":
        for rule in bundle["rules"]:
            del rule["execution"]
    else:
        bundle["rules"][1]["execution"]["code"] = bundle["rules"][0]["execution"]["code"]
    _write_json(path, bundle)
    with pytest.raises(ValueError, match="审核执行规则目录"):
        semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


@pytest.mark.parametrize("mixed", [False, True])
def test_invalid_blocking_record_is_isolated_but_valid_blocker_survives(tmp_path, mixed):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    ids = required_rule_ids("process")
    issue = {"verdict": "fail", "severity": "blocking", "location": "单位",
             "evidence": "", "judgment": "不一致", "suggestion": "修正单位",
             "evidence_refs": ["snapshots/dataset.raw.json"]}
    overrides = {ids[0]: issue}
    if mixed:
        overrides[ids[1]] = {**issue, "evidence": "来源单位为kg，数据集为t"}
    _write_agent_findings(case_root, overrides=overrides)
    _write_json(case_root / "source-checks/checks.json", [{"field": "process.name", "status": "matched"}])
    result = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    assert result["conclusion"] == ("不通过" if mixed else "信息不足")
    assert result["summary"]["blocking"] == int(mixed)
    assert result["agent_review"]["required_covered"] == len(ids) - 1
    report = json.loads((case_root / "reports/semantic-review.json").read_text())
    assert not any(item["rule_id"] == ids[0] for item in report["findings"])


def test_invalid_additional_blocker_does_not_become_formal_finding(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_agent_findings(case_root)
    path = case_root / "agent-review/agent-findings.json"
    payload = json.loads(path.read_text())
    payload["additional_findings"] = [{"rule_id": "agent.invalid", "severity": "blocking", "location": "单位"}]
    _write_json(path, payload)
    _write_json(case_root / "source-checks/checks.json", [{"field": "process.name", "status": "matched"}])
    result = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    assert result["conclusion"] == "信息不足"
    assert result["summary"]["blocking"] == 0


@pytest.mark.parametrize("missing", ["evidence", "source_ref_id"])
def test_source_conflict_without_evidence_or_source_is_quarantined(tmp_path, missing):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_agent_findings(case_root)
    check = {"field": "process.name", "status": "conflict", "evidence": "名称不同", "source_ref_id": "source-1"}
    check.pop(missing)
    _write_json(case_root / "source-checks/checks.json", [check])
    result = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    assert result["conclusion"] == "信息不足"
    assert result["summary"]["blocking"] == 0


@pytest.mark.parametrize("file_error", ["schema_version", "reviewed_by", "dataset_type", "rule_reviews", "additional_findings"])
def test_file_errors_isolate_all_agent_records(tmp_path, file_error):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_agent_findings(case_root, overrides={required_rule_ids("process")[0]: {
        "verdict": "fail", "severity": "blocking", "location": "单位", "evidence": "单位不同",
        "judgment": "不一致", "suggestion": "核对单位", "evidence_refs": ["snapshots/dataset.raw.json"],
    }})
    path = case_root / "agent-review/agent-findings.json"
    payload = json.loads(path.read_text())
    payload[file_error] = "wrong" if file_error != "reviewed_by" else ""
    _write_json(path, payload)
    _write_json(case_root / "source-checks/checks.json", [{"field": "process.name", "status": "matched"}])
    result = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    assert result["conclusion"] == "信息不足"
    assert result["summary"]["blocking"] == 0
    assert result["agent_review"]["required_covered"] == 0


def test_non_object_agent_file_is_diagnosed_as_invalid_input(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_json(case_root / "agent-review/agent-findings.json", ["invalid"])
    _write_json(case_root / "source-checks/checks.json", [{"field": "process.name", "status": "matched"}])
    result = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    assert result["conclusion"] == "信息不足"
    assert result["agent_review"]["file_errors"] == ["agent findings payload must be a JSON object"]


def test_valid_source_downgrade_survives_unrelated_invalid_record(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path, claims={"process.cutoff.zh": "覆盖比例"}, extracted_text="费用比例")
    ids = required_rule_ids("process")
    _write_agent_findings(case_root, overrides={
        ids[0]: {"verdict": "fail", "severity": "advisory", "location": "描述",
                 "evidence": "原文是费用比例", "judgment": "需澄清", "suggestion": "澄清比例",
                 "evidence_refs": ["sources/source-001/extracted.md:p3"]},
        ids[1]: {"verdict": "pass", "evidence": "", "evidence_refs": []},
    })
    _write_json(case_root / "source-checks/checks.json", [{
        "field": "process.cutoff.zh", "dataset_value": "覆盖比例", "status": "conflict", "source_ref_id": "source-1",
        "evidence": "费用比例", "extra": {"reviewed_severity": "advisory", "reviewed_finding_ref": {
            "path": "agent-review/agent-findings.json", "pointer": "/rule_reviews/0",
        }},
    }])
    result = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    assert result["conclusion"] == "信息不足"
    assert result["source_consistency"]["advisory_conflict_count"] == 1
    assert result["summary"]["blocking"] == 0


def test_additional_admission_preserves_original_pointer(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_agent_findings(case_root)
    path = case_root / "agent-review/agent-findings.json"
    payload = json.loads(path.read_text())
    payload["additional_findings"] = [
        {"severity": "blocking"},
        {"rule_id": "agent.valid", "severity": "blocking", "location": "单位",
         "evidence": "单位不同", "judgment": "不一致", "suggestion": "核对单位", "evidence_refs": ["snapshots/dataset.raw.json"]},
    ]
    _write_json(path, payload)
    _write_json(case_root / "source-checks/checks.json", [{"field": "process.name", "status": "matched"}])
    result = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    assert result["conclusion"] == "不通过"
    report = json.loads((case_root / "reports/semantic-review.json").read_text())
    finding = next(item for item in report["findings"] if item["rule_id"] == "agent.valid")
    assert finding["finding_ref"]["pointer"] == "/additional_findings/1"


def test_all_na_reviews_never_produce_complete_pass(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_agent_findings(case_root, verdict='not_applicable')
    summary = semantic_review('review-1', root=tmp_path, batch_id='b-1', case_store=store)
    assert summary['conclusion'] == '信息不足'
    assert not summary['agent_review']['valid']
    assert summary['agent_review']['required_covered'] == 2


def test_dqr_scope_exception_cannot_waive_complete_review(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_agent_findings(case_root, overrides={
        'process.metadata.dqr_completeness': {
            'verdict': 'not_applicable', 'evidence': '平台未展示DQR。',
            'judgment': '本轮仅看清单内容。', 'evidence_refs': ['snapshots/dataset.raw.json'],
        },
    })
    summary = semantic_review('review-1', root=tmp_path, batch_id='b-1', case_store=store)
    assert summary['conclusion'] == '信息不足'
    assert summary['agent_review']['required_covered'] == len(required_rule_ids('process')) - 1


@pytest.mark.parametrize('change', ['missing_agent_ref', 'wrong_review', 'wrong_dataset', 'unknown_source', 'missing_source', 'p999', 'unknown_field', 'wrong_value', 'empty_excerpt', 'unsupported_na', 'unknown_status', 'list_status', 'dict_status'])
def test_context_rejects_unverified_judgments(tmp_path, change):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_agent_findings(case_root)
    _write_json(case_root / 'source-checks/claims.json', {'process.name.zh': '叶片制造'})
    check = {'field': 'process.name.zh', 'dataset_value': '叶片制造', 'status': 'matched', 'source_ref_id': 'source-1', 'evidence': 'blade manufacture', 'page': 3}
    agent_path = case_root / 'agent-review/agent-findings.json'
    agent = json.loads(agent_path.read_text())
    if change == 'missing_agent_ref':
        agent['rule_reviews'][0]['evidence_refs'] = ['missing.json#/x']
    elif change == 'wrong_review':
        agent['review_id'] = 'another-review'
    elif change == 'wrong_dataset':
        agent['dataset_id'] = 'another-dataset'
    elif change == 'unknown_source':
        check['source_ref_id'] = 'source-404'
    elif change == 'missing_source':
        (case_root / 'sources/source-001/extracted.md').unlink()
    elif change == 'p999':
        check['page'] = 999
    elif change == 'unknown_field':
        check['field'] = 'process.unknown'
    elif change == 'wrong_value':
        check['dataset_value'] = '另一值'
    elif change == 'empty_excerpt':
        check.update(status='conflict', evidence='')
    elif change == 'unsupported_na':
        check.update(status='not_applicable', evidence='')
    else:
        check['status'] = {'list_status': [], 'dict_status': {}}.get(change, 'invented')
    _write_json(agent_path, agent)
    _write_json(case_root / 'source-checks/checks.json', [check])
    result = semantic_review('review-1', root=tmp_path, batch_id='b-1', case_store=store)
    assert result['conclusion'] == '信息不足'
    semantic = json.loads((case_root / 'reports/semantic-review.json').read_text())
    assert not any(f['rule_id'] == 'source.field.conflict' for f in semantic['findings'])
    context = json.loads((case_root / 'reports/semantic-context.json').read_text())
    assert context['source_checks'] == [check]


def test_source_document_paths_cannot_escape_or_fallback(tmp_path):
    from tiangong_audit.workflows.semantic_review import _read_source_documents, _path_acknowledged
    case = tmp_path / 'case'
    source = case / 'sources/source-001'
    source.mkdir(parents=True)
    (source / 'extracted.md').write_text('wrong fallback')
    outside = tmp_path / 'extracted.md'
    outside.write_text('private')
    (source / 'escape.md').symlink_to(outside)
    for path in (str(outside), '../../../extracted.md', 'missing/extracted.md', 'escape.md'):
        assert _read_source_documents(case, [{'_manifest_path': str(source / 'manifest.json'), 'extracted_text_path': path}]) == []
    assert _read_source_documents(case, [{'_manifest_path': str(source / 'manifest.json'), 'extracted_text_path': str(source / 'extracted.md')}])
    assert not _path_acknowledged('sources/source-001/extracted.md', ['extracted.md'])
    assert not _path_acknowledged('sources/source-001/extracted.md', ['other/sources/source-001/extracted.md'])


def test_source_manifest_symlink_cannot_import_outside_source_metadata(tmp_path):
    from tiangong_audit.workflows.semantic_review import _read_source_artifacts
    case = tmp_path / 'case'
    (case / 'sources').mkdir(parents=True)
    outside = tmp_path / 'private'
    outside.mkdir()
    _write_json(outside / 'manifest.json', {'secret': 'not case evidence'})
    (case / 'sources/source-001').symlink_to(outside, target_is_directory=True)
    assert _read_source_artifacts(case) == []


@pytest.mark.parametrize('status, conclusion', [('matched', '通过'), ('conflict', '不通过'), ('not_applicable', '通过')])
def test_source_json_pointer_and_block_refs_admit_supported_statuses(tmp_path, status, conclusion):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_agent_findings(case_root)
    _write_json(case_root / 'sources/source-001/result.json', {'result': [{'page_number': 3, 'text': 'blade manufacture'}], 'false': False})
    _write_json(case_root / 'source-checks/checks.json', [42, {
        'field': 'process.name.zh', 'status': status, 'checked_source_id': 'source-1',
        'dataset_value': '叶片制造', 'evidence': 'blade manufacture',
        'confidence_reason': '来源标注产品身份；当前引用可定位，语义由审核员判断。',
        'evidence_refs': ['sources/source-001/result.json#/false', 'sources/source-001/result.json:p3:b1'],
    }])
    # Malformed record is retained and isolated; it cannot suppress a valid
    # blocker, or shift that blocker's finding pointer from original index 1.
    result = semantic_review('review-1', root=tmp_path, batch_id='b-1', case_store=store)
    assert result['conclusion'] == ('不通过' if status == 'conflict' else '信息不足')
    report = json.loads((case_root / 'reports/semantic-review.json').read_text())
    if status == 'conflict':
        conflict = next(item for item in report['findings'] if item['rule_id'] == 'source.field.conflict')
        assert conflict['finding_ref']['pointer'] == '/1'
    assert result['source_consistency']['check_status_counts'] == {status: 1}
    assert result['audit_completeness']['complete'] is False
    checks_path = case_root / 'source-checks/checks.json'
    _write_json(checks_path, json.loads(checks_path.read_text())[1:])
    result = semantic_review('review-1', root=tmp_path, batch_id='b-1', case_store=store)
    assert result['conclusion'] == conclusion


def test_agent_findings_bound_to_another_snapshot_are_stale(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_json(case_root / "source-checks/checks.json", [{
        "field": "process.name.zh", "dataset_value": "叶片制造", "source_ref_id": "source-1",
        "status": "matched", "evidence": "blade manufacture", "page": 3,
    }])
    _write_agent_findings(case_root, verdict="pass")
    agent_path = case_root / "agent-review/agent-findings.json"
    agent = json.loads(agent_path.read_text(encoding="utf-8"))
    assert semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)["agent_review"]["valid"] is True

    agent["dataset_snapshot_sha256"] = "0" * 64
    _write_json(agent_path, agent)
    summary = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)

    assert summary["agent_review"]["valid"] is False
    assert any("stale" in error for error in summary["agent_review"]["file_errors"])
    assert summary["conclusion"] != "通过"


def test_source_check_without_dataset_value_is_not_admitted(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_json(case_root / "source-checks/checks.json", [{
        "field": "process.name.zh", "source_ref_id": "source-1",
        "status": "matched", "evidence": "blade manufacture", "page": 3,
    }])
    _write_agent_findings(case_root, verdict="pass")

    summary = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    semantic = json.loads((case_root / "reports/semantic-review.json").read_text(encoding="utf-8"))
    invalid = [item for item in semantic["findings"] if item["rule_id"] == "semantic.source_checks.invalid"]
    assert invalid and "dataset_value is required" in invalid[0]["evidence"]
    assert summary["conclusion"] != "通过"


def test_platform_result_carries_snapshot_binding(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_agent_findings(case_root, verdict="pass")
    semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    platform = json.loads((case_root / "reports/audit-result.platform.json").read_text(encoding="utf-8"))
    assert platform["dataset_snapshot_sha256"] == _current_snapshot_sha256(case_root)


def _passing_case(tmp_path):
    _write_skill_contract_files(tmp_path)
    store, case_root = _create_clean_process_case(tmp_path)
    _write_json(case_root / "source-checks/claims.json",
                {"process.name.zh": "叶片制造", "process.time.referenceYear": "2024"})
    _write_json(case_root / "source-checks/checks.json", [
        {"field": "process.name.zh", "dataset_value": "叶片制造", "source_ref_id": "source-1",
         "status": "matched", "evidence": "blade manufacture", "page": 3},
        {"field": "process.time.referenceYear", "dataset_value": "2024", "source_ref_id": "source-1",
         "status": "matched", "evidence": "data collected in 2024", "page": 4},
    ])
    _write_agent_findings(case_root, verdict="pass")
    return store, case_root


def _update_source_manifest(case_root, **changes):
    path = case_root / "sources/source-001/manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest.update(changes)
    _write_json(path, manifest)


def _write_parser_bundle(case_root):
    import hashlib

    source_dir = case_root / "sources/source-001"
    files = {}
    for name in ("result.json", "extracted.md", "fulltext.txt", "request.json", "openapi.json"):
        path = source_dir / "parsing" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = (source_dir / "extracted.md").read_bytes() if name == "extracted.md" else f"{name}\n".encode()
        path.write_bytes(data)
        files[name] = {"path": f"parsing/{name}", "sha256": hashlib.sha256(data).hexdigest()}
    return {"files": files}


def test_complete_core_review_is_reported_complete(tmp_path):
    store, case_root = _passing_case(tmp_path)
    summary = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    assert summary["conclusion"] == "通过"
    assert summary["audit_completeness"]["core_review_complete"] is True
    assert summary["audit_completeness"]["core_gaps"] == []
    assert store.get_case("review-1", batch_id="b-1").status == "reported"


def test_unverified_core_claim_keeps_core_review_open(tmp_path):
    store, case_root = _passing_case(tmp_path)
    _write_json(case_root / "source-checks/claims.json", {
        "process.name.zh": "叶片制造", "process.time.referenceYear": "2024", "process.geography.location.zh": "江苏",
    })
    summary = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    completeness = summary["audit_completeness"]
    assert completeness["report_inputs_complete"] is True
    assert completeness["complete"] is False
    assert "core_claims_unverified" in completeness["missing"]
    manifest = store.get_case("review-1", batch_id="b-1")
    assert manifest.status == "reported_incomplete"
    assert manifest.steps["reported"] is False


@pytest.mark.parametrize("manifest_changes, with_bundle, gap_expected", [
    ({"file_path": "original.pdf", "content_type": "application/pdf"}, False, True),
    ({"file_path": "original.pdf", "extraction_method": "document-granular-decompose"}, False, True),
    ({"file_path": "original.pdf", "extraction_method": "document-granular-decompose"}, True, False),
    ({"file_path": "notes.txt", "content_type": "text/plain"}, False, False),
])
def test_rich_documents_need_verified_high_fidelity_extraction(tmp_path, manifest_changes, with_bundle, gap_expected):
    store, case_root = _passing_case(tmp_path)
    changes = dict(manifest_changes)
    if with_bundle:
        changes["extraction_bundle"] = _write_parser_bundle(case_root)
    _update_source_manifest(case_root, **changes)

    summary = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    semantic = json.loads((case_root / "reports/semantic-review.json").read_text(encoding="utf-8"))
    gaps = [item for item in semantic["findings"] if item["rule_id"] == "source.document.basic_extraction_only"]
    assert bool(gaps) is gap_expected
    if gap_expected:
        assert gaps[0]["severity"] == "manual_review"
        assert gaps[0]["platform_actionable"] is False
        assert summary["conclusion"] == "需人工确认"
        assert "high_fidelity_extraction_missing" in summary["audit_completeness"]["missing"]
    else:
        assert summary["conclusion"] == "通过"


def test_tampered_parser_bundle_is_not_high_fidelity_evidence(tmp_path):
    store, case_root = _passing_case(tmp_path)
    bundle = _write_parser_bundle(case_root)
    _update_source_manifest(case_root, file_path="original.pdf",
                            extraction_method="document-granular-decompose", extraction_bundle=bundle)
    (case_root / "sources/source-001/parsing/result.json").write_text("changed", encoding="utf-8")

    summary = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    assert summary["conclusion"] == "需人工确认"
    semantic = json.loads((case_root / "reports/semantic-review.json").read_text(encoding="utf-8"))
    gap = next(item for item in semantic["findings"] if item["rule_id"] == "source.document.basic_extraction_only")
    assert "哈希不一致" in gap["evidence"]


def _with_supplement_requirement(case_root):
    _update_source_manifest(case_root, related_artifact_requirements=[{
        "kind": "supplementary_material", "reference": "Supplementary Table S8",
        "status": "requires_followup", "action": "Download Supplementary Table S8.",
    }])


@pytest.mark.parametrize("resolution, open_rule, conclusion", [
    (None, "source.related_artifact.requires_followup", "需人工确认"),
    ({"status": "resolved", "judgment": "已取得表 S8 并核对材料清单。",
      "evidence_refs": ["sources/source-001/extracted.md:p3"]}, None, "通过"),
    ({"status": "not_applicable", "judgment": "表 S8 仅为敏感性分析，不支撑任何被核验字段。"}, None, "通过"),
    ({"status": "resolved", "judgment": "已取得。"}, "source.related_artifact.resolution_invalid", "信息不足"),
    ({"status": "unavailable", "judgment": "出版商页面不提供补充材料。",
      "affected_fields": ["process.time.referenceYear"]}, "source.related_artifact.unavailable", "信息不足"),
])
def test_supplementary_follow_ups_close_only_with_evidence(tmp_path, resolution, open_rule, conclusion):
    store, case_root = _passing_case(tmp_path)
    _with_supplement_requirement(case_root)
    if resolution is not None:
        _write_json(case_root / "source-checks/related-artifacts.json", {
            "schema_version": "tiangong-audit-related-artifacts-v1",
            "items": [{"source_dir": "source-001", "reference": "supplementary  table s8", **resolution}],
        })

    summary = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    semantic = json.loads((case_root / "reports/semantic-review.json").read_text(encoding="utf-8"))
    related = {item["rule_id"] for item in semantic["findings"] if item["rule_id"].startswith("source.related_artifact.")}
    if open_rule is None:
        assert related == set()
        assert summary["audit_completeness"]["complete"] is True
    else:
        assert open_rule in related
    assert summary["conclusion"] == conclusion


def test_record_related_artifact_resolution_validates_reference_and_evidence(tmp_path):
    from tiangong_audit.workflows.source import record_related_artifact_resolution

    store, case_root = _passing_case(tmp_path)
    _with_supplement_requirement(case_root)
    kwargs = dict(root=tmp_path, source_dir_name="source-001", case_store=store, batch_id="b-1")

    with pytest.raises(ValueError, match="no supplementary follow-up"):
        record_related_artifact_resolution("review-1", reference="Appendix Z", status="not_applicable",
                                           judgment="无关", **kwargs)
    with pytest.raises(ValueError, match="evidence_refs"):
        record_related_artifact_resolution("review-1", reference="Supplementary Table S8", status="resolved",
                                           judgment="已取得", **kwargs)

    record_related_artifact_resolution("review-1", reference="Supplementary Table S8", status="not_applicable",
                                       judgment="仅敏感性分析。", **kwargs)
    record_related_artifact_resolution("review-1", reference="Supplementary Table S8", status="resolved",
                                       judgment="已取得并核对。", evidence_refs=["sources/source-001/extracted.md:p3"], **kwargs)
    payload = json.loads((case_root / "source-checks/related-artifacts.json").read_text(encoding="utf-8"))
    assert [item["status"] for item in payload["items"]] == ["resolved"]
    assert semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)["conclusion"] == "通过"


def test_cannot_judge_rule_keeps_core_review_incomplete(tmp_path):
    store, case_root = _passing_case(tmp_path)
    first_rule = required_rule_ids("process")[0]
    _write_agent_findings(case_root, overrides={
        first_rule: {
            "verdict": "cannot_judge", "severity": "manual_review",
            "location": "边界", "evidence": "材料缺少系统边界说明。",
            "judgment": "证据不足以判断边界。", "suggestion": "补充边界说明。",
        }
    })
    summary = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    assert summary["conclusion"] == "需人工确认"
    assert summary["audit_completeness"]["complete"] is False
    assert "agent_rules_cannot_judge" in summary["audit_completeness"]["missing"]
    assert store.get_case("review-1", batch_id="b-1").status == "reported_incomplete"


def test_unavailable_supplement_keeps_core_review_incomplete(tmp_path):
    store, case_root = _passing_case(tmp_path)
    _with_supplement_requirement(case_root)
    _write_json(case_root / "source-checks/related-artifacts.json", {
        "schema_version": "tiangong-audit-related-artifacts-v1",
        "items": [{
            "source_dir": "source-001", "reference": "Supplementary Table S8",
            "status": "unavailable", "judgment": "出版商未提供补充材料。",
            "affected_fields": ["process.time.referenceYear"],
        }],
    })
    summary = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    assert summary["conclusion"] == "信息不足"
    assert summary["audit_completeness"]["complete"] is False
    assert "related_artifacts_unavailable" in summary["audit_completeness"]["missing"]
    assert store.get_case("review-1", batch_id="b-1").status == "reported_incomplete"


@pytest.mark.parametrize("check_status", ["ambiguous", "not_found"])
def test_ambiguous_or_not_found_source_check_keeps_core_review_incomplete(tmp_path, check_status):
    store, case_root = _passing_case(tmp_path)
    _write_json(case_root / "source-checks/checks.json", [
        {"field": "process.name.zh", "dataset_value": "叶片制造", "source_ref_id": "source-1",
         "status": "matched", "evidence": "blade manufacture", "page": 3},
        {"field": "process.time.referenceYear", "dataset_value": "2024", "source_ref_id": "source-1",
         "status": check_status, "evidence": "year unclear"},
    ])
    summary = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    assert summary["conclusion"] == "需人工确认"
    assert summary["audit_completeness"]["complete"] is False
    assert "source_verification_incomplete" in summary["audit_completeness"]["missing"]
    assert store.get_case("review-1", batch_id="b-1").status == "reported_incomplete"


def test_verified_blocking_failure_still_completes_core_review(tmp_path):
    store, case_root = _passing_case(tmp_path)
    first_rule = required_rule_ids("process")[0]
    _write_agent_findings(case_root, overrides={
        first_rule: {
            "verdict": "fail", "severity": "blocking",
            "location": "边界", "evidence": "声明为摇篮到大门，但清单包含使用阶段。",
            "judgment": "系统边界与清单存在明确矛盾。", "suggestion": "修正系统边界或移除使用阶段交换。",
            "evidence_refs": ["snapshots/dataset.raw.json"],
        }
    })
    summary = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    assert summary["conclusion"] == "不通过"
    assert summary["audit_completeness"]["complete"] is True
    assert summary["audit_completeness"]["core_gaps"] == []
    assert store.get_case("review-1", batch_id="b-1").status == "reported"


def test_unclassified_precheck_manual_review_keeps_core_review_incomplete(tmp_path):
    store, case_root = _passing_case(tmp_path)
    _write_json(case_root / "precheck/precheck.json", {
        "dataset_type": "process",
        "findings": [{
            "rule_id": "process.inventory.water_balance_boundary", "severity": "manual_review",
            "location": "输入/输出 / 水边界", "evidence": "存在水输入和废水输出。",
            "judgment": "水边界待确认。", "suggestion": "补充水量平衡说明。",
        }],
        "summary": {"blocking": 0, "advisory": 0, "manual_review": 1, "input_gap": 0},
    })
    summary = semantic_review("review-1", root=tmp_path, batch_id="b-1", case_store=store)
    assert summary["conclusion"] == "需人工确认"
    assert summary["audit_completeness"]["complete"] is False
    assert "manual_review_unresolved" in summary["audit_completeness"]["missing"]
    assert store.get_case("review-1", batch_id="b-1").status == "reported_incomplete"
