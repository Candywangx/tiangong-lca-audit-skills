from __future__ import annotations

import json

import pytest

from tiangong_audit.normalizer import normalize_dataset
from tiangong_audit.rule_engine import run_deterministic_checks
from tiangong_audit.workflows.linked_flows import LinkedFlowResolver, exchange_flow_refs

FLOW_ID = "flow-1"
FLOW_VERSION = "01.00.001"


def _process(flow_version=FLOW_VERSION):
    return {"processDataSet": {
        "processInformation": {
            "dataSetInformation": {"common:UUID": "p1", "name": {"baseName": [{"@xml:lang": "zh", "#text": "钢材"}]}},
            "quantitativeReference": {"referenceToReferenceFlow": "1"},
        },
        "modellingAndValidation": {"LCIMethodAndAllocation": {"typeOfDataSet": "Unit process, black box"}},
        "administrativeInformation": {"publicationAndOwnership": {"common:dataSetVersion": "01.00.000"}},
        "exchanges": {"exchange": [{
            "@dataSetInternalID": "1", "exchangeDirection": "Output", "meanAmount": "1",
            "referenceToFlowDataSet": {
                "@refObjectId": FLOW_ID, "@version": flow_version, "@type": "flow data set",
                "common:shortDescription": [{"@xml:lang": "zh", "#text": "钢材"}],
            },
        }]},
    }}


def _flow_row():
    return {"id": FLOW_ID, "version": FLOW_VERSION, "json": {"flowDataSet": {
        "flowInformation": {
            "dataSetInformation": {
                "common:UUID": FLOW_ID,
                "name": {"baseName": [{"@xml:lang": "zh", "#text": "钢材"}]},
                "classificationInformation": {"common:classification": {"common:class": [
                    {"@level": "0", "#text": "金属"},
                ]}},
            },
            "quantitativeReference": {"referenceToReferenceFlowProperty": "0"},
        },
        "modellingAndValidation": {"LCIMethod": {"typeOfDataSet": "Product flow"}},
        "administrativeInformation": {"publicationAndOwnership": {"common:dataSetVersion": FLOW_VERSION}},
        "flowProperties": {"flowProperty": {
            "@dataSetInternalID": "0", "meanValue": "1",
            "referenceToFlowPropertyDataSet": {"@refObjectId": "mass", "@version": "03.00.003",
                                               "common:shortDescription": [{"@xml:lang": "en", "#text": "Mass"}]},
        }},
    }}}


class FakeDatasetAPI:
    def __init__(self, *, flow="ok", unit_group="ok"):
        self.flow = flow
        self.unit_group = unit_group
        self.calls = []

    def get_flow(self, flow_id, version):
        self.calls.append(("flow", flow_id, version))
        if self.flow == "error":
            raise RuntimeError("network down")
        if self.flow == "missing" or version != FLOW_VERSION:
            return None
        return _flow_row()

    def get_flow_property(self, property_id, version):
        self.calls.append(("property", property_id, version))
        return {"id": property_id, "version": version, "json": {"flowPropertyDataSet": {
            "flowPropertiesInformation": {"quantitativeReference": {
                "referenceToReferenceUnitGroup": {"@refObjectId": "mass-units", "@version": "03.00.003"},
            }},
        }}}

    def get_unit_group(self, group_id, version):
        self.calls.append(("unit_group", group_id, version))
        if self.unit_group == "error":
            raise RuntimeError("timeout")
        return {"id": group_id, "version": version, "json": {"unitGroupDataSet": {
            "unitGroupInformation": {"quantitativeReference": {"referenceToReferenceUnit": "0"}},
            "units": {"unit": [{"@dataSetInternalID": "0", "name": "kg"}, {"@dataSetInternalID": "1", "name": "t"}]},
        }}}


def _check(tmp_path, api, payload=None):
    payload = payload or _process()
    resolver = LinkedFlowResolver(api, case_root=tmp_path, root=tmp_path)
    normalized = normalize_dataset(payload, linked_flows=resolver.resolve(payload))
    resolver.write_index()
    return normalized, run_deterministic_checks(normalized)


def test_exchange_flow_refs_skip_embedded_flows():
    payload = _process()
    assert exchange_flow_refs(payload) == [(FLOW_ID, FLOW_VERSION)]
    payload["processDataSet"]["exchanges"]["exchange"][0]["flowDataSet"] = _flow_row()["json"]["flowDataSet"]
    assert exchange_flow_refs(payload) == []


def test_fetched_exact_version_flow_supplies_type_classification_and_unit(tmp_path):
    normalized, precheck = _check(tmp_path, FakeDatasetAPI())

    exchange = normalized["exchanges"]["outputs"][0]
    assert exchange["flow_binding"]["status"] == "matched"
    assert exchange["flow_type"] == "Product flow"
    assert exchange["classification"] == [{"level": "0", "name": "金属"}]
    assert exchange["reference_unit"]["raw"] == "kg"
    assert exchange["flow_lookup"]["status"] == "fetched"
    rule_ids = {item["rule_id"] for item in precheck["findings"]}
    assert "process.flow.version_identity" not in rule_ids
    assert "process.flow.semantic_match" not in rule_ids
    index = json.loads((tmp_path / "snapshots/linked-flows.json").read_text(encoding="utf-8"))
    assert index["flows"][0]["unit_status"] == "resolved"
    assert (tmp_path / index["flows"][0]["path"]).exists()


def test_exact_lookup_miss_needs_access_check_before_submitter_action(tmp_path):
    _, precheck = _check(tmp_path, FakeDatasetAPI(flow="missing"))

    findings = [item for item in precheck["findings"] if item["rule_id"].startswith("process.flow.")]
    assert [item["rule_id"] for item in findings] == ["process.flow.version_identity"]
    assert "平台中未找到" in findings[0]["evidence"]
    assert "改为引用平台中实际存在的流版本" in findings[0]["suggestion"]
    assert "确认引用失效后" in findings[0]["suggestion"]
    assert findings[0]["platform_actionable"] is False


def test_flow_fetch_failure_is_an_auditor_side_gap(tmp_path):
    _, precheck = _check(tmp_path, FakeDatasetAPI(flow="error"))

    findings = [item for item in precheck["findings"] if item["rule_id"].startswith("process.flow.")]
    assert [item["rule_id"] for item in findings] == ["process.flow.version_identity"]
    assert findings[0]["severity"] == "input_gap"
    assert findings[0]["platform_actionable"] is False
    assert "不要求提交者修改" in findings[0]["suggestion"]


def test_unit_group_fetch_failure_keeps_unit_gap_internal(tmp_path):
    normalized, precheck = _check(tmp_path, FakeDatasetAPI(unit_group="error"))

    assert normalized["exchanges"]["outputs"][0]["flow_lookup"]["unit_status"] == "fetch_failed"
    unit_gap = next(item for item in precheck["findings"] if item["rule_id"] == "process.flow.semantic_match")
    assert unit_gap["platform_actionable"] is False
    assert "参考单位" in unit_gap["evidence"]


def test_without_lookup_behaviour_is_unchanged(tmp_path):
    precheck = run_deterministic_checks(normalize_dataset(_process()))
    identity = next(item for item in precheck["findings"] if item["rule_id"] == "process.flow.version_identity")
    assert "missing" in identity["evidence"]
    assert "platform_actionable" not in identity


@pytest.mark.parametrize("shared_calls", [True])
def test_property_and_unit_group_lookups_are_cached(tmp_path, shared_calls):
    payload = _process()
    second = json.loads(json.dumps(payload["processDataSet"]["exchanges"]["exchange"][0]))
    second["@dataSetInternalID"] = "2"
    second["referenceToFlowDataSet"]["@version"] = "01.00.002"
    payload["processDataSet"]["exchanges"]["exchange"].append(second)
    api = FakeDatasetAPI()
    resolver = LinkedFlowResolver(api, case_root=tmp_path, root=tmp_path)
    lookup = resolver.resolve(payload)

    assert lookup[(FLOW_ID, "01.00.002")]["status"] == "not_found"
    assert [call[0] for call in api.calls].count("unit_group") == 1


def test_embedded_flow_still_needs_platform_publication_check(tmp_path):
    payload = _process()
    payload["processDataSet"]["exchanges"]["exchange"][0]["flowDataSet"] = _flow_row()["json"]["flowDataSet"]
    api = FakeDatasetAPI()
    resolver = LinkedFlowResolver(api, case_root=tmp_path, root=tmp_path)
    assert (FLOW_ID, FLOW_VERSION) in resolver.resolve(payload)
    assert api.calls[0] == ("flow", FLOW_ID, FLOW_VERSION)
