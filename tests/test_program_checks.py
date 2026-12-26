"""Program audit trail tests use synthetic case-local snapshots only."""
import json

import pytest

from tiangong_audit.rule_engine.program_checks import program_checks
from tiangong_audit.workflows.model_review import INDEX_SCHEMA_VERSION, dataset_snapshot_sha256
from tiangong_audit.workflows.title_duplicate import check_title_duplicates


def save(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def snapshot(root, kind, raw):
    class Catalog:
        def search_title(self, *args):
            return [row]

    row = {"id": "example", "version": "01", "json": raw}
    save(root / "case.json", {"dataset_id": "example", "version": "01"})
    save(root / "snapshots/dataset-row.json", row)
    save(root / "snapshots/dataset.raw.json", raw)
    save(root / "snapshots/title-duplicate-check.json", check_title_duplicates(row, kind, Catalog()))


def process():
    return {"processDataSet": {
        "processInformation": {"dataSetInformation": {
            "common:UUID": "example", "name": {"baseName": {"@xml:lang": "zh", "#text": "测试过程"}},
        }},
        "modellingAndValidation": {"LCIMethodAndAllocation": {"typeOfDataSet": "Unit process, black box"}},
        "administrativeInformation": {
            "publicationAndOwnership": {
                "common:dataSetVersion": "01", "common:permanentDataSetURI": "urn:example",
                "common:referenceToOwnershipOfDataSet": {"@refObjectId": "owner"},
            },
            "dataEntryBy": {
                "common:referenceToDataSetFormat": {"@refObjectId": "format"},
                "common:referenceToPersonOrEntityEnteringTheData": {"@refObjectId": "editor"},
            },
        },
        "exchanges": {"exchange": [{
            "@dataSetInternalID": str(i), "referenceToFlowDataSet": {"@refObjectId": "f", "@version": "01"},
        } for i in range(2)]},
    }}


def flow():
    return {
        "flowInformation": {"dataSetInformation": {"common:UUID": "f"}},
        "administrativeInformation": {"publicationAndOwnership": {"common:dataSetVersion": "01"}},
    }


@pytest.mark.parametrize("target,version,available", [
    (0, "01", True), (["0"], "01", True), (["0", "1"], "01", False), ("0", "02", False),
])
def test_reference_names_only_for_a_single_bound_exchange(tmp_path, target, version, available):
    raw = process()
    body = raw["processDataSet"]
    body["processInformation"]["quantitativeReference"] = {"referenceToReferenceFlow": target}
    dataset = flow()
    dataset["administrativeInformation"]["publicationAndOwnership"]["common:dataSetVersion"] = version
    dataset["flowInformation"]["dataSetInformation"]["name"] = {
        "baseName": [{"@xml:lang": "en", "#text": "Example"}, {"@xml:lang": "zh", "#text": "测试产品"}]}
    for entry in body["exchanges"]["exchange"]:
        entry["flowDataSet"] = dataset
    snapshot(tmp_path, "process", raw)
    result = program_checks("process", raw, {}, tmp_path, [], core_complete=True)["P19"]
    assert ("reference_names" in result) == available
    if available:
        assert result["reference_names"]["baseName.zh"] == {"process": ["测试过程"], "flow": ["测试产品"]}
        assert result["reference_names"]["baseName.en"]["process"] == []
        assert result["status"] == "checked"


def test_program_results_keep_every_exchange_even_when_flow_is_reused(tmp_path):
    raw = process()
    raw["processDataSet"].update({"optional": None, "empty": "  ", "zero": 0, "flag": False})
    snapshot(tmp_path, "process", raw)
    path = "snapshots/flows/f.json"
    save(tmp_path / path, {"flow": {"id": "f", "version": "01", "json": {"flowDataSet": flow()}}})
    save(tmp_path / "snapshots/linked-flows.json", {
        "flows": [{"flow_uuid": "f", "flow_version": "01", "status": "fetched", "path": path}],
    })
    result = program_checks("process", raw, {}, tmp_path, [], core_complete=True)
    assert set(result) == {"C02", "C05", "C08", "P01", "P19", "P22", "P33"}
    assert all(row["status"] == "checked" and not row["action"] for row in result.values())
    assert "/optional(null)" in result["C02"]["evidence"]
    assert "/empty(空)" in result["C02"]["evidence"]
    assert "/zero" not in result["C02"]["evidence"]
    assert "/flag" not in result["C02"]["evidence"]
    assert "2/2" in result["P19"]["evidence"]
    assert "#0" in result["P19"]["evidence"] and "#1" in result["P19"]["evidence"]
    assert "owner" not in result["P33"]["evidence"] and "editor" not in result["P33"]["evidence"]
    raw["processDataSet"]["exchanges"]["exchange"].pop()
    save(tmp_path / "snapshots/dataset.raw.json", raw)
    assert program_checks("process", raw, {}, tmp_path, [], core_complete=True)["C05"]["status"] == "gap"


@pytest.mark.parametrize(("status", "message"), [
    ("fetch_failed", "审核侧取数失败"), ("not_found", "平台未找到该版本"), ("fetched", "身份不符或不全"),
])
def test_flow_identity_distinguishes_lookup_failures_and_mismatches(tmp_path, status, message):
    raw = process()
    raw["processDataSet"]["exchanges"]["exchange"][0]["flowDataSet"] = flow()
    path = "snapshots/flows/f.json"
    wrong = flow()
    wrong["administrativeInformation"]["publicationAndOwnership"]["common:dataSetVersion"] = "02"
    save(tmp_path / path, {"flow": {"id": "f", "version": "01", "json": {"flowDataSet": wrong}}})
    save(tmp_path / "snapshots/linked-flows.json", {
        "flows": [{"flow_uuid": "f", "flow_version": "01", "status": status, "path": path}],
    })
    record = program_checks("process", raw, {}, tmp_path, [], core_complete=True)["P19"]
    assert record["status"] == "gap" and message in record["evidence"]
    assert "1/2" in record["evidence"] and "隔离" in record["action"]


def test_equal_length_projection_mismatch_and_optional_status_are_not_submitter_findings(tmp_path):
    raw = process()
    del raw["processDataSet"]["administrativeInformation"]["dataEntryBy"]
    snapshot(tmp_path, "process", raw)
    save(tmp_path / "snapshots/dataset.normalized.json",
         {"exchanges": {"inputs": [{"internal_id": "0"}], "outputs": [{"internal_id": "0"}]}})
    save(tmp_path / "agent-review/platform-opinions.json", {"items": [{"text": "输入流未审核，请更换。"}]})
    findings = [{"rule_id": "common.optional.empty", "severity": "advisory"}]
    result = program_checks("process", raw, {}, tmp_path, findings, core_complete=False)
    assert result["C05"]["status"] == "review"
    assert result["P01"]["status"] == "gap" and "缺少 ['1']" in result["P01"]["evidence"]
    assert result["P33"]["status"] == "gap" and "录入角色" in result["P33"]["evidence"]
    assert result["C02"]["status"] == result["P22"]["status"] == "review"
    assert len(findings) == 1


def test_model_uses_instances_not_unique_process_ids_and_keeps_version_gaps(tmp_path):
    def node(key):
        return {"@dataSetInternalID": key, "@multiplicationFactor": "1",
                "referenceToProcess": {"@refObjectId": "p", "@version": "01"}}

    nodes = [node("a"), node("b")]
    nodes[0]["connections"] = {"outputExchange": {
        "@flowUUID": "x", "downstreamProcess": {"@id": "b", "@flowUUID": "y"},
    }}
    raw = {"lifeCycleModelDataSet": {"lifeCycleModelInformation": {
        "dataSetInformation": {"name": {"baseName": {"@xml:lang": "zh", "#text": "测试模型"}}},
        "quantitativeReference": {"referenceToReferenceProcess": "b"},
        "technology": {"processes": {"processInstance": nodes}},
    }}}
    snapshot(tmp_path, "model", raw)
    gap = program_checks("model", raw, {}, tmp_path, [], core_complete=False)
    assert set(gap) == {"C02", "C05", "C08", "M01"}
    assert gap["M01"]["status"] == "gap"
    assert "2 个实例、1 条连接" in gap["M01"]["evidence"]
    assert "实例 a" in gap["M01"]["evidence"] and "实例 b" in gap["M01"]["evidence"]
    linked = process()
    info = linked["processDataSet"]["processInformation"]
    info["dataSetInformation"]["common:UUID"] = "p"
    info["quantitativeReference"] = {"referenceToReferenceFlow": "1"}
    linked["processDataSet"]["exchanges"]["exchange"][1]["meanAmount"] = "1"
    path = "snapshots/linked-processes/p.json"
    save(tmp_path / path, linked)
    save(tmp_path / "snapshots/unit.json", {"unit": "kg"})
    save(tmp_path / "agent-review/model-process-audits.json", {
        "schema_version": INDEX_SCHEMA_VERSION,
        "process_audits": [{
            "process_id": "p", "version": "01", "snapshot_path": path,
            "snapshot_sha256": dataset_snapshot_sha256(linked),
            "reference_unit": {"unit": "kg", "evidence_refs": ["snapshots/unit.json#/unit"]},
        }],
    })
    findings = [{"rule_id": "model.linked_process.audit", "severity": "input_gap", "location": "实例 a"}]
    assert program_checks("model", raw, {}, tmp_path, findings, core_complete=False)["M01"]["status"] == "gap"
    assert program_checks("model", raw, {}, tmp_path, [], core_complete=True)["M01"]["status"] == "checked"
    (tmp_path / "snapshots/unit.json").unlink()
    assert "单位依据" in program_checks("model", raw, {}, tmp_path, [], core_complete=False)["M01"]["evidence"]
    nodes[1]["referenceToProcess"]["@version"] = "02"
    assert program_checks("model", raw, {}, tmp_path, [], core_complete=False)["M01"]["status"] == "gap"
