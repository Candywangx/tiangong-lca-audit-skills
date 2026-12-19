from copy import deepcopy
import json

import pytest

from tiangong_audit.contracts.agent_review import admit_agent_findings, new_agent_findings_template
from tiangong_audit.contracts.execution import execution_plan, review_execution


def completed(root, kind="process"):
    raw = {"processDataSet": {
        "exchanges": {"exchange": [{"@dataSetInternalID": "1"}] * 2},
        "modellingAndValidation": {"dataSourcesTreatmentAndRepresentativeness": {
            "dataCutOffAndCompletenessPrinciples": "覆盖全部工序，未排除任何已知物料。"}},
    }}
    (root / "raw.json").write_text(json.dumps(raw))
    payload = new_agent_findings_template(review_id="a", dataset_type=kind, dataset_raw=raw)
    payload["reviewed_by"] = "fixture"
    for review in payload["rule_reviews"]:
        review.update(verdict="pass", evidence_refs=["raw.json"], evidence="测试原值")
    for layer in payload["execution"].values():
        for row in layer["rows"]:
            row.update(reason="脱敏测试", evidence_refs=["raw.json"])
            if row["mode"] == "conditional":
                row.update(screen="not_triggered", objects=[])
            else:
                row["verdict"] = "pass"
                for item in row["objects"]:
                    item.update(steps=["pass"] * 3, evidence_refs=["raw.json"],
                                fact="两条交换分别记录", judgment="测试")
    return payload, raw


def find(payload, code, layer="tiangong"):
    return next(r for r in payload["execution"][layer]["rows"] if r["code"] == code)


def test_repeated_instance_and_connections_are_not_collapsed():
    node = {"@dataSetInternalID": "1", "connections": {"outputExchange": {"downstreamProcess": [{}, {}]}}}
    raw = {"lifeCycleModelDataSet": {"lifeCycleModelInformation": {
        "technology": {"processes": {"processInstance": [node, node]}}}}}
    ledger = {"execution": execution_plan("model", raw)}
    assert len(find(ledger, "M03")["objects"]) == 6
    assert len(find(ledger, "M05")["objects"]) == 2


@pytest.mark.parametrize("dataset_type", [
    "Partly terminated system", "  PARTLY   TERMINATED System ",
    [{"@xml:lang": "zh", "#text": "部分终止系统"}, {"@xml:lang": "en", "#text": ""}],
    {"zh": "未知", "en": "Partly terminated system"},
])
def test_explicit_type_forces_p04_independently_of_precheck(tmp_path, dataset_type):
    payload, raw = completed(tmp_path)
    raw["processDataSet"]["modellingAndValidation"]["LCIMethodAndAllocation"] = {"typeOfDataSet": dataset_type}
    report = review_execution(payload, "process", raw, case_root=tmp_path)["tiangong"]
    assert not report["complete"] and not report["rules"]["P04"]["valid"]
    assert report["rules"]["P08"]["valid"]


@pytest.mark.parametrize("cutoff", [
    None, "", " ", [], {}, "—", "---", "N/A", "无", "N/A\n无",
    [{"@xml:lang": "zh", "#text": "不适用"}, {"@xml:lang": "en", "#text": "-"}],
    {"@xml:lang": "en"}, {"zh": " ", "en": "none"},
])
def test_missing_or_placeholder_cutoff_forces_p08(tmp_path, cutoff):
    payload, raw = completed(tmp_path)
    modelling = raw["processDataSet"]["modellingAndValidation"]
    treatment = modelling["dataSourcesTreatmentAndRepresentativeness"]
    if cutoff is None:
        treatment.clear()
    else:
        treatment["dataCutOffAndCompletenessPrinciples"] = cutoff
    report = review_execution(payload, "process", raw, case_root=tmp_path)["tiangong"]
    assert not report["complete"] and not report["rules"]["P08"]["valid"]


@pytest.mark.parametrize("section", ["LCIMethodAndAllocation", "dataSourcesTreatmentAndRepresentativeness"])
def test_p08_respects_substantive_text_in_any_language_or_location(tmp_path, section):
    payload, raw = completed(tmp_path)
    field = "dataCutOffAndCompletenessPrinciples"
    modelling = raw["processDataSet"]["modellingAndValidation"]
    modelling["LCIMethodAndAllocation"] = {"typeOfDataSet": "Not a partly terminated system"}
    modelling["dataSourcesTreatmentAndRepresentativeness"][field] = "-"
    modelling[section][field] = [{"@xml:lang": "en", "#text": "N/A"},
                                {"@xml:lang": "zh", "#text": "无截断，所有投入均计入。"}]
    assert review_execution(payload, "process", raw, case_root=tmp_path)["tiangong"]["complete"]


def test_explicit_triggers_require_review_but_are_not_errors_by_themselves(tmp_path):
    payload, raw = completed(tmp_path)
    raw["processDataSet"]["modellingAndValidation"] = {
        "LCIMethodAndAllocation": {"typeOfDataSet": "Partly terminated system"}}
    (tmp_path / "raw.json").write_text(json.dumps(raw))
    plan = {"execution": execution_plan("process", raw)}
    for code, fact in [("P04", "已核实合并负荷和需外接的投入"), ("P08", "边界附录列出了排除项与覆盖率")]:
        row = find(plan, code)
        assert row["screen"] == "triggered"
        row.update(reason="由原始字段触发", evidence_refs=["raw.json"], verdict="pass")
        row["objects"][0].update(steps=["pass"] * 3, fact=fact, judgment="已有替代依据", evidence_refs=["raw.json"])
        find(payload, code).update(row)
        payload["rule_reviews"].append({"rule_id": row["rule_id"], "verdict": "pass"})
    assert review_execution(payload, "process", raw, case_root=tmp_path)["tiangong"]["complete"]


@pytest.mark.parametrize("action,valid", [
    ("跳过", False), ("继续复查", False), ("第3步不适用。", False), ("N/A", False),
    ("该步骤不适用", False), ("无法判断，暂时跳过", False), ("因证据不足跳过。", False),
    ("No evidence, skip this step.", False),
    ("第3步不适用，未声明 ILCD 参考流符合性。", True),
    ("不涉及再生料投料，无需比较替代率。", True),
    ("No ILCD conformity claim, mapping does not apply.", True),
])
def test_mixed_pass_and_skipped_needs_an_exception_basis(tmp_path, action, valid):
    payload, raw = completed(tmp_path)
    item = find(payload, "P17")["objects"][0]
    item.update(steps=["pass", "pass", "skipped"], action=action)
    result = review_execution(payload, "process", raw, case_root=tmp_path)["tiangong"]
    assert result["complete"] is valid
    assert ("exchange/0" in result["rules"]["P17"]["checked"]) is valid


@pytest.mark.parametrize("code", ["P10", "P28"])
def test_allowed_whole_rule_exception_retains_not_applicable(tmp_path, code):
    payload, raw = completed(tmp_path)
    row = find(payload, code)
    row["verdict"] = "not_applicable"
    row["objects"][0].update(steps=["skipped"] * 3, action="确认过程不涉及该项声明或折算。")
    next(r for r in payload["rule_reviews"] if r["rule_id"] == row["rule_id"])["verdict"] = "not_applicable"
    assert review_execution(payload, "process", raw, case_root=tmp_path)["tiangong"]["complete"]


@pytest.mark.parametrize("fault", ["missing", "duplicate", "unknown", "partial", "unresolved",
                                    "wrong-rule", "fake", "bad-hash", "untriggered", "triggered", "skip"])
def test_no_silent_gaps(tmp_path, fault):
    payload, raw = completed(tmp_path)
    def review():
        return review_execution(payload, "process", raw, case_root=tmp_path)
    assert review()["tiangong"]["complete"]
    assert review()["ilcd"]["complete"]
    row = find(payload, "P17")
    obj = row["objects"][0]
    if fault == "missing":
        row["objects"].pop()
    elif fault == "skip":
        obj.update(steps=["skipped"] * 3, action="漏审")
    elif fault == "duplicate":
        row["objects"][1] = deepcopy(obj)
    elif fault == "unknown":
        find(payload, "C03")["screen"] = "unknown"
    elif fault == "partial":
        obj["steps"].pop()
    elif fault == "unresolved":
        obj.update(steps=["pass", "cannot_judge", "pass"], action="复查")
    elif fault == "wrong-rule":
        row["rule_id"] = "other"
    elif fault == "fake":
        obj["evidence_refs"] = ["raw.json#/no"]
    elif fault == "bad-hash":
        payload["execution"]["tiangong"]["catalog_sha256"] = "old"
    elif fault == "untriggered":
        row.update(screen="not_triggered", objects=[], verdict="")
    elif fault == "triggered":
        find(payload, "C03").update(screen="triggered", verdict="pass")
    assert not review()["tiangong"]["valid"]


def test_trial_deviation_and_missing_record_never_change_local_coverage(tmp_path):
    payload, raw = completed(tmp_path)
    row = find(payload, "N01", "ilcd")
    row.update(verdict="fail")
    row["objects"][0].update(steps=["pass", "fail", "pass"], action="核对情景")
    result = review_execution(payload, "process", raw, case_root=tmp_path)
    assert result["ilcd"]["counts"]["fail"] == 1 and result["tiangong"]["complete"]
    del payload["execution"]["ilcd"]
    result = review_execution(payload, "process", raw, case_root=tmp_path)
    assert not result["ilcd"]["valid"] and result["tiangong"]["complete"]


def test_additional_finding_cannot_override_a_pass(tmp_path):
    payload, raw = completed(tmp_path)
    payload["additional_findings"] = [{"rule_id": find(payload, "P17")["rule_id"], "severity": "blocking"}]
    result = review_execution(payload, "process", raw, case_root=tmp_path)
    assert not result["tiangong"]["rules"]["P17"]["valid"]
    assert result["tiangong"]["rules"]["P13"]["valid"]


@pytest.mark.parametrize("field", ["rule_reviews", "additional_findings"])
def test_trial_cannot_be_submitted_as_a_blocker(tmp_path, field):
    payload, _ = completed(tmp_path)
    payload[field].append(dict(rule_id="ilcd.scenario", severity="blocking", verdict="fail",
                               location="x", evidence="x", judgment="x", suggestion="x", evidence_refs=["raw.json"]))
    assert any("ILCD trial" in error for error in admit_agent_findings(payload).errors)
