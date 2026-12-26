"""Required content, not just key presence. All examples are synthetic."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from tiangong_audit.cli import main
from tiangong_audit.contracts.execution import execution_plan
from tiangong_audit.contracts.fields import ROOTS, FIELD_RULE, field_review, field_records
from tiangong_audit.contracts.rule_catalog import load_rule_catalog, DEFAULT_RULES_DIR


def field(raw, suffix):
    return next(r for r in field_records(raw) if r["path"].endswith("/" + suffix))


def sample(kind="process", base="水泥", quant="抗压强度 42.5 MPa"):
    root, info = ROOTS[kind]
    return {root: {info: {"dataSetInformation": {"name": {
        "baseName": [{"@xml:lang": "zh", "#text": base}],
        "treatmentStandardsRoutes": "粉磨",
        "mixAndLocationTypes": "单一过程，在工厂",
        "flowProperties" if kind == "flow" else "functionalUnitFlowProperties": quant,
    }}}}}


def test_specs_match_schema_and_each_scope_is_unambiguous():
    specs = load_rule_catalog("process")[FIELD_RULE]["field_specs"]
    schema = json.loads((DEFAULT_RULES_DIR / "schema.json").read_text())["$defs"]["fieldSpec"]
    paths = set()
    for spec in specs:
        assert set(spec) == set(schema["required"])
        assert spec["shape"] in schema["properties"]["shape"]["enum"]
        assert spec["requirement"] in schema["properties"]["requirement"]["enum"]
        assert spec["label"].strip() and spec["meaning"].strip()
        for kind in spec["applies_to"]:
            key = kind, spec["path"]
            assert kind in ROOTS and key not in paths
            paths.add(key)
    for kind, (root, _) in ROOTS.items():
        r = field_review({root: {}})
        assert r["dataset_type"] == kind and r["fields"]
        assert all(f["path"].startswith("/" + root + "/") for f in r["fields"])


@pytest.mark.parametrize("kind", ["process", "model", "flow"])
def test_name_roles_and_missing_optional_quantitative_attributes(kind):
    good = sample(kind)
    attribute = "flowProperties" if kind == "flow" else "functionalUnitFlowProperties"
    for name in ("baseName", "treatmentStandardsRoutes", "mixAndLocationTypes", attribute):
        assert field(good, name)["cues"] == []
    bad = sample(kind, "1 吨水泥（从摇篮到大门）", "1 t 水泥")
    assert field(bad, "baseName")["cues"]
    assert field(bad, attribute)["cues"]
    assert not any(r["label"].endswith("定量属性") for r in field_records(sample(kind, quant="")))
    assert field_review(bad)["status"] == "precheck"
    assert "conclusion" not in field_review(bad)


@pytest.mark.parametrize("name", ["1,2-二氯乙烷", "CO₂", "钢筋 HRB400", "3D 打印服务", "水泥"])
def test_industry_name_not_rejected_by_numeric_or_technical_qualifier(name):
    assert not field(sample(base=name), "baseName")["cues"]


def test_name_language_tags_and_misplaced_route_and_missing_mix():
    raw = sample()
    name = raw["processDataSet"]["processInformation"]["dataSetInformation"]["name"]
    name.update(treatmentStandardsRoutes="水泥", mixAndLocationTypes="在工厂")
    assert field(raw, "treatmentStandardsRoutes")["cues"]
    assert field(raw, "mixAndLocationTypes")["cues"]
    for value, state in [([{"@xml:lang": "zh"}], "empty"), ([], "empty"), (None, "null"),
                         (" N/A ", "placeholder"), ({"en": "cement"}, "present")]:
        name["baseName"] = value
        assert field(raw, "baseName")["state"] == state
    del name["baseName"]
    assert field(raw, "baseName")["state"] == "absent"
    assert field(raw, "baseName")["pointer"].endswith("/name")
    with pytest.raises(ValueError, match="projection"):
        field_review({"categories": []})


def test_zero_false_and_applicability_survive_expansion():
    raw = sample()
    process = raw["processDataSet"]
    process["administrativeInformation"] = {"publicationAndOwnership": {"copyright": False}}
    process["exchanges"] = {"exchange": [{"@dataSetInternalID": 0, "meanAmount": 0, "resultingAmount": 0},
                                        {"@dataSetInternalID": 1, "meanAmount": "2.0", "resultingAmount": 3}]}
    process["processInformation"]["quantitativeReference"] = {"referenceToReferenceFlow": 0}
    assert field(raw, "copyright")["value"] is False
    assert not field(raw, "copyright")["cues"]
    assert not field(raw, "referenceToReferenceFlow")["cues"]
    assert field(raw, "0/meanAmount")["state"] == "present"
    assert not field(raw, "0/resultingAmount")["cues"]
    assert field(raw, "1/resultingAmount")["cues"]
    process["exchanges"]["exchange"][1]["referenceToVariable"] = "factor"
    assert "未在本过程唯一定位" in field(raw, "1/resultingAmount")["cues"][0]
    process["processInformation"]["mathematicalRelations"] = {
        "variableParameter": {"@name": "factor", "meanValue": "1.5"}}
    assert not field(raw, "1/resultingAmount")["cues"]
    process["processInformation"]["mathematicalRelations"]["variableParameter"]["meanValue"] = 2
    assert "乘变量值" in field(raw, "1/resultingAmount")["cues"][0]
    plan = execution_plan("process", raw)["tiangong"]["rows"]
    assert [obj["id"] for obj in next(r for r in plan if r["code"] == "C07")["objects"]] == [
        "exchange/0", "exchange/1"]
    assert len(next(r for r in plan if r["code"] == "C06")["objects"]) == len(field_records(raw))


def test_flow_property_reference_is_unique_and_not_assumed_to_be_first():
    raw = sample("flow")
    flow = raw["flowDataSet"]
    flow["flowInformation"]["quantitativeReference"] = {"referenceToReferenceFlowProperty": 0}
    props = [{"@dataSetInternalID": "3", "meanValue": "28.2"}, {"@dataSetInternalID": 0, "meanValue": 1}]
    flow["flowProperties"] = {"flowProperty": props}
    assert not field(raw, "0/meanValue")["cues"]
    assert not field(raw, "1/meanValue")["cues"]
    assert not field(raw, "referenceToReferenceFlowProperty")["cues"]
    props[1].update(meanValue="1.0000000000000000001", uncertaintyDistributionType="triangular")
    assert "不等于 1" in field(raw, "1/meanValue")["cues"][0]
    assert field(raw, "1/minimumValue")["state"] == "absent"
    props.append(deepcopy(props[1]))
    assert field(raw, "referenceToReferenceFlowProperty")["cues"]
    assert field(raw, "2/@dataSetInternalID")["cues"]
    assert not field(raw, "1/meanValue")["cues"]


def test_flow_references_and_elementary_classification():
    raw = sample("flow")
    flow = raw["flowDataSet"]
    flow["flowInformation"]["dataSetInformation"]["classificationInformation"] = {
        "common:elementaryFlowCategorization": {"common:category": {"@catId": "air", "#text": "air"}}}
    flow["flowProperties"] = {"flowProperty": {
        "referenceToFlowPropertyDataSet": {"@refObjectId": "mass"},
        "minimumValue": 5, "maximumValue": 3, "meanValue": 4}}
    assert not field(raw, "classificationInformation")["cues"]
    assert field(raw, "referenceToFlowPropertyDataSet")["cues"]
    assert field(raw, "meanValue")["cues"]


def test_field_cli_accepts_a_row_and_declines_projection(tmp_path):
    path = tmp_path / "input.json"
    out = tmp_path / "fields.json"
    path.write_text(json.dumps({"json_tg": sample("model")}))
    assert main(["check-fields", "--input", str(path), "--output", str(out)]) == 0
    assert json.loads(out.read_text())["dataset_type"] == "model"
    path.write_text('{"categories":[]}')
    assert main(["check-fields", "--input", str(path)]) == 1


def test_role_specific_cues_and_swapped_translations():
    raw = sample("flow", "树脂；成型；在工厂")
    names = raw["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"]
    names.update(treatmentStandardsRoutes="用于玩具生产", mixAndLocationTypes=[
        {"@xml:lang": "zh", "#text": "Production mix, at plant"},
        {"@xml:lang": "en", "#text": "生产混合，在工厂"},
    ])
    assert "通用名称" in field(raw, "baseName")["meaning"]
    assert "拼入" in field(raw, "baseName")["cues"][0]
    assert "用途" in field(raw, "treatmentStandardsRoutes")["cues"][0]
    assert "填反" in field(raw, "mixAndLocationTypes")["cues"][0]
    names["mixAndLocationTypes"] = {"zh": "生产混合，在工厂", "en": "Production mix, at plant"}
    assert not field(raw, "mixAndLocationTypes")["cues"]
    names["baseName"] = {"zh": "PVC", "en": "PVC"}
    assert not field(raw, "baseName")["cues"]
    names["baseName"] = False
    assert field(raw, "baseName")["cues"]


def test_conditional_allocations_bounds_and_missing_data():
    raw = sample()
    exchanges = [{"@dataSetInternalID": i, "meanAmount": 0, "resultingAmount": 0,
                  "exchangeDirection": "Output" if i else "Input",
                  "dataDerivationTypeStatus": "Missing important"} for i in range(3)]
    raw["processDataSet"]["exchanges"] = {"exchange": exchanges}
    assert not any("allocation" in r["path"] or "maximumAmount" in r["path"] for r in field_records(raw))
    assert not field(raw, "0/dataDerivationTypeStatus")["cues"]
    exchanges[0].update(meanAmount="2", resultingAmount=2, minimumAmount=3, uncertaintyDistributionType="uniform")
    exchanges[0]["allocations"] = {"allocation": [
        {"@internalReferenceToCoProduct": 1, "@allocatedFraction": 60},
        {"@internalReferenceToCoProduct": 2, "@allocatedFraction": 40}]}
    assert field(raw, "0/dataDerivationTypeStatus")["cues"]
    assert field(raw, "0/resultingAmount")["cues"]
    assert field(raw, "0/maximumAmount")["cues"]
    assert not field(raw, "0/allocations/allocation")["cues"]
    exchanges[0]["allocations"]["allocation"][1] = {
        "@internalReferenceToCoProduct": 5, "@allocatedFraction": 35}
    assert len(field(raw, "0/allocations/allocation")["cues"]) == 2


@pytest.mark.parametrize("kind", ["flow", "flowproperty", "source", "contact", "unitgroup"])
def test_supporting_plan_has_own_paths_and_no_process_or_model_checks(kind):
    root, _ = ROOTS[kind]
    raw = {root: {}}
    plan = execution_plan(kind, raw)
    assert set(plan) == {"tiangong"}
    rows = {r["code"]: r for r in plan["tiangong"]["rows"]}
    assert set(rows) == ({"C06", "C07"} if kind == "flow" else {"C06"})
    assert [obj["id"] for obj in rows["C06"]["objects"]] == [
        "field" + entry["path"] for entry in field_records(raw)]


def test_legacy_output_allocation_and_targeted_per_exchange_are_not_interchangeable():
    raw = sample()
    rows = [{"@dataSetInternalID": i, "exchangeDirection": "Output",
             "allocations": {"allocation": {"@allocatedFraction": q}}}
            for i, q in enumerate(["10%", "55.5", "34.5", 0])]
    raw["processDataSet"]["exchanges"] = {"exchange": rows}

    def notes():
        return [c for r in field_records(raw) if r["label"] == "联产品与分配比例" for c in r["cues"]]

    assert not notes()
    rows[1]["allocations"]["allocation"]["@allocatedFraction"] = 53
    assert any("合计" in c for c in notes())
    rows[1]["allocations"]["allocation"]["@allocatedFraction"] = "55.499"
    assert not notes()
    rows[3]["exchangeDirection"] = "Input"
    assert any("只适用于产出" in c for c in notes())
    rows[3]["allocations"]["allocation"] = {"@internalReferenceToCoProduct": 0, "@allocatedFraction": 100}
    assert any("混用" in c for c in notes())
    for row in rows[:3]:
        row.pop("allocations")
    assert not notes()
    rows[3]["allocations"]["allocation"]["@internalReferenceToCoProduct"] = 3
    assert any("产出" in c for c in notes())


@pytest.mark.parametrize("name", ["年产三万吨水泥", "1t水泥", "1 kg material"])
def test_amount_or_annual_output_and_route_content(name):
    raw = sample(base=name)
    fields = raw["processDataSet"]["processInformation"]["dataSetInformation"]["name"]
    assert field(raw, "baseName")["cues"]
    fields["treatmentStandardsRoutes"] = "50 kg"
    assert field(raw, "treatmentStandardsRoutes")["cues"]
    fields["treatmentStandardsRoutes"] = "Unspecified"
    assert field(raw, "treatmentStandardsRoutes")["state"] == "placeholder"
    fields["treatmentStandardsRoutes"] = "按标准加工，具体方法未指定"
    assert not field(raw, "treatmentStandardsRoutes")["cues"]


def test_optional_exchange_uncertainty_and_provenance_are_checked_only_when_filled():
    raw = sample()
    row = {"@dataSetInternalID": 0, "meanAmount": 0, "resultingAmount": 0}
    raw["processDataSet"]["exchanges"] = {"exchange": row}
    assert not any(f["path"].endswith(("relativeStandardDeviation95In", "dataSourceType"))
                   for f in field_records(raw))
    row.update(relativeStandardDeviation95In="-2", dataSourceType="Primary")
    assert field(raw, "relativeStandardDeviation95In")["cues"]
    assert field(raw, "dataSourceType")["value"] == "Primary"
    row.update(relativeStandardDeviation95In=0)
    assert not field(raw, "relativeStandardDeviation95In")["cues"]


def test_imported_formula_placeholder_is_not_a_material_specification():
    raw = sample("flow")
    data = raw["flowDataSet"]["flowInformation"]["dataSetInformation"]
    data["sumFormula"] = "NaN"
    assert field(raw, "sumFormula")["state"] == "placeholder"
    data["sumFormula"] = "NaNO3"
    assert not field(raw, "sumFormula")["cues"]
    del data["sumFormula"]
    assert not any(r["path"].endswith("sumFormula") for r in field_records(raw))


def test_offline_commands_expose_content_without_auto_rejection(tmp_path):
    path = tmp_path / "raw.json"
    out = tmp_path / "precheck.json"
    path.write_text(json.dumps(sample(base="1 吨树脂；混合；在工厂")))
    assert main(["check-rules", "--input", str(path), "--output", str(out)]) == 0
    result = json.loads(out.read_text())
    assert result["field_review"]["cue_count"]
    assert all(f["rule_id"] != FIELD_RULE for f in result["findings"])
    folder = tmp_path / "bundle"
    assert main(["audit", "--input", str(path), "--output-dir", str(folder)]) == 0
    assert "字段内容复核" in (folder / "precheck.md").read_text()
    assert "field_review.fields" in (folder / "agent-review-request.md").read_text()


def test_check_declared_net_heat_against_other_flow_property_only():
    raw = sample("flow", "示例燃料", quant="净热值 15 MJ/kg")
    flow = raw["flowDataSet"]
    flow["flowInformation"]["quantitativeReference"] = {"referenceToReferenceFlowProperty": 0}
    energy = {"@dataSetInternalID": 1, "meanValue": 16,
              "referenceToFlowPropertyDataSet": {"common:shortDescription": "Net calorific value"}}
    flow["flowProperties"] = {"flowProperty": [energy, {"@dataSetInternalID": 0, "meanValue": 1}]}
    assert "15 MJ/kg" in field(raw, "0/meanValue")["cues"][0]
    energy["meanValue"] = 15
    assert not field(raw, "0/meanValue")["cues"]
    energy["referenceToFlowPropertyDataSet"]["common:shortDescription"] = "Gross calorific value"
    energy["meanValue"] = 16
    assert not field(raw, "0/meanValue")["cues"]
    energy["meanValue"] = 1
    assert "非参考属性" in field(raw, "0/meanValue")["cues"][0]
    assert not field(raw, "1/meanValue")["cues"]


def test_partial_language_placeholder_and_unreported_field_are_distinct():
    raw = sample(kind="flow")
    data = raw["flowDataSet"]["flowInformation"]["dataSetInformation"]
    data["name"]["mixAndLocationTypes"] = {"zh": "不知道", "en": "I don't know"}
    result = field(raw, "mixAndLocationTypes")
    assert result["state"] == "placeholder" and result["cues"]
    data["name"]["treatmentStandardsRoutes"] = {"zh": "湿磨", "en": "/"}
    result = field(raw, "treatmentStandardsRoutes")
    assert result["state"] == "present" and any("一个语言栏" in v for v in result["cues"])
    data["name"]["treatmentStandardsRoutes"] = {"zh": "湿磨"}
    assert not field(raw, "treatmentStandardsRoutes")["cues"]


def test_testing_context_is_reviewed_without_banning_industrial_testing():
    assert field(sample(base="验收测试，请勿发布"), "baseName")["cues"]
    assert field(sample(base="仅用于平台验收测试"), "baseName")["cues"]
    assert field(sample(base="Software acceptance testing only"), "baseName")["cues"]
    assert not field(sample(base="设备验收测试服务"), "baseName")["cues"]
    assert not field(sample(base="测试与调试服务"), "baseName")["cues"]
    assert field(sample(base="Do not publish this dataset"), "baseName")["cues"]
    raw = sample()
    raw["processDataSet"]["processInformation"]["dataSetInformation"]["common:generalComment"] = (
        "The official figures do not publish a breakdown by product."
    )
    assert not field(raw, "common:generalComment")["cues"]
    raw["processDataSet"]["processInformation"]["dataSetInformation"]["common:generalComment"] = (
        "Operating sample collected during acceptance testing at the factory."
    )
    assert not field(raw, "common:generalComment")["cues"]


@pytest.mark.parametrize("text", [
    "1,000 kg 树脂（纯度 99%）", "1 kg resin (95% solids)", "1 t*km 公路货运", "厂界交付 1.0 MJ 热量",
    "1 kg 5N 高纯金属锭/片",
])
def test_grade_does_not_obscure_a_reference_quantity(text):
    assert field(sample(quant=text), "functionalUnitFlowProperties")["cues"]


@pytest.mark.parametrize("text", ["950 kg/m³", "950 kg per m³", "25 MJ/kg", "98.5% 含量"])
def test_rate_or_property_alone_is_not_a_reference_quantity(text):
    assert not field(sample(quant=text), "functionalUnitFlowProperties")["cues"]


def test_treatment_and_annual_volume_are_checked_against_the_same_version():
    raw = sample()
    treatment = "dataTreatmentAndExtrapolationsPrinciples"
    sources = {"annualSupplyOrProductionVolume": "500 kg/年", treatment: "按能量分配，年供应量字段留空。"}
    method = {"LCIMethodApproaches": "Allocation - mass"}
    raw["processDataSet"]["modellingAndValidation"] = {
        "LCIMethodAndAllocation": method, "dataSourcesTreatmentAndRepresentativeness": sources,
    }
    hints = field(raw, treatment)["cues"]
    assert len(hints) == 2 and all(any(word in h for h in hints) for word in ["年量", "质量分配"])
    sources[treatment] = "按质量分配，按 500 kg/年计算。"
    assert not field(raw, treatment)["cues"]
    sources[treatment] = "Annual production volume is left blank."
    assert field(raw, treatment)["cues"]
    sources["annualSupplyOrProductionVolume"] = []
    assert not field(raw, treatment)["cues"]
    method["LCIMethodApproaches"] = ["Allocation - mass", "Allocation - volume"]
    sources[treatment] = "一段按质量分配，二段按体积分配。"
    assert not field(raw, treatment)["cues"]
    sources[treatment] = ""
    assert all(not c["path"].endswith(treatment) for c in field_records(raw))


def test_optional_coverage_aliases_and_source_context():
    raw = sample()
    rate = "percentageSupplyOrProductionCovered"
    legacy = "deviationsFromTreatmentAndExtrapolationPrinciples"
    sources = {rate: 0, legacy: "一条旧线沿用上年数据。"}
    raw["processDataSet"]["modellingAndValidation"] = {"dataSourcesTreatmentAndRepresentativeness": sources}
    assert field(raw, legacy)["pointer"].endswith("/" + legacy)
    assert not field(raw, rate)["cues"]
    sources[rate] = 101
    assert field(raw, rate)["cues"]
    source = {"sourceDataSet": {"sourceInformation": {"dataSetInformation": {
        "sourceDescriptionOrComment": "样本取自表 2。"
    }}}}
    assert field(source, "sourceDescriptionOrComment")["value"] == "样本取自表 2。"


def test_classification_retains_path_and_searches_additional_broader_terms(tmp_path, capsys):
    raw = sample(base="示例配送服务")
    info = raw["processDataSet"]["processInformation"]["dataSetInformation"]
    info["common:synonyms"] = {"zh": "公路货运；公路货物运输", "en": "Road freight"}
    info["classificationInformation"] = {
        "common:classification": {"common:class": [{"@classId": code} for code in ("C", "27", "271", "2710")]}
    }
    path = tmp_path / "data.json"
    path.write_text(json.dumps(raw))
    assert main(["check-fields", "--input", str(path), "--classification-term", "公路货物运输",
                 "--classification-term", "其他陆路运输"]) == 0
    result = json.loads(capsys.readouterr().out)["classification"]
    assert result["exact"][0]["codes"].endswith("2710")
    hits = {q["term"]: q for q in result["queries"]}
    assert len(result["queries"]) == len(hits)
    assert "其他陆路运输" in hits and hits["示例配送服务"]["path_count"] == 0
    assert hits["公路货物运输"]["candidates"][0]["codes"] == "H > 49 > 492 > 4923"
    assert hits["公路货物运输"]["candidates"][0]["match"] == "leaf"


def test_classification_keeps_different_systems_and_incomplete_paths_separate(tmp_path):
    from tiangong_audit.contracts.classification import classification_lookup

    lookup = classification_lookup("flow", ["1"], ["排放到水体", "电能", "排放"])
    assert {row["system"] for row in lookup["exact"]} == {"CFIA basic flow classification", "CPC Ver. 2.1"}
    assert lookup["queries"][0]["candidates"][0]["codes"] == "1 > 1.1"
    assert lookup["queries"][2]["path_count"] > len(lookup["queries"][2]["candidates"]) == 8
    incomplete = classification_lookup("model", ["D", "35", "351", "no-such-code"], ["火星货运"])
    assert incomplete["status"] == "searched" and not incomplete["exact"]
    assert incomplete["ancestor"][0]["codes"] == "D > 35 > 351"
    assert incomplete["queries"][0]["candidates"] == []
    assert classification_lookup("flow", [], ["排放"], source=tmp_path / "missing")["status"] == "unavailable"
    assert "classification" not in field_review({"contactDataSet": {}})


def test_parameters_are_conditional_and_use_their_own_range_and_identity():
    raw = sample()
    assert not any("variableParameter" in f["path"] for f in field_records(raw))
    info = raw["processDataSet"]["processInformation"]
    info["mathematicalRelations"] = {"variableParameter": [
        {"@name": "factor", "meanValue": 0, "uncertaintyDistributionType": "log-normal"},
        {"name": "factor", "meanValue": 2, "minimumValue": 3, "uncertaintyDistributionType": "uniform"},
        {"@name": "CAP", "formula": " - "},
        {"@name": "cap", "formula": "3 / 4"},
        {"@name": "单位：吨", "meanValue": "1"},
        {"meanValue": 1},
    ]}
    assert "名称重复" in field(raw, "0/@name")["cues"][0]
    assert "名称重复" in field(raw, "1/name")["cues"][0]
    assert field(raw, "0/meanValue")["state"] == "present"
    assert "应为正" in field(raw, "0/uncertaintyDistributionType")["cues"][0]
    assert "参数区间" in field(raw, "1/meanValue")["cues"][0]
    assert field(raw, "1/maximumValue")["state"] == "absent"
    assert field(raw, "2/meanValue")["state"] == "absent"
    assert not field(raw, "3/@name")["cues"]
    assert not any(f["path"].endswith("/3/meanValue") for f in field_records(raw))
    assert "单位说明" in field(raw, "4/@name")["cues"][0]
    assert field(raw, "5/@name")["state"] == "absent"


def test_formula_and_exchange_are_compared_separately():
    raw = sample()
    body = raw["processDataSet"]
    param = {"@name": "part", "formula": "12.5 / 50", "meanValue": ".25"}
    body["processInformation"]["mathematicalRelations"] = {"variableParameter": param}
    exchange = {"referenceToVariable": "part", "meanAmount": "1", "resultingAmount": ".25"}
    body["exchanges"] = {"exchange": exchange}
    assert not field(raw, "formula")["cues"]
    assert not field(raw, "resultingAmount")["cues"]
    exchange["meanAmount"] = ".25"
    assert "乘变量值" in field(raw, "resultingAmount")["cues"][0]
    param["meanValue"] = 2
    assert "公式结果" in field(raw, "formula")["cues"][0]
    param["formula"] = "3/0"
    assert "分母为零" in field(raw, "formula")["cues"][0]
    param["formula"] = "other_factor * 4"
    assert "需复核" in field(raw, "formula")["cues"][0]
    exchange.pop("resultingAmount")
    exchange["referenceToVariable"] = "missing"
    assert "唯一定位" in field(raw, "referenceToVariable")["cues"][0]


def test_review_history_preserves_nested_indices_and_does_not_create_a_compliance_claim():
    raw = sample("model")
    raw["lifeCycleModelDataSet"]["modellingAndValidation"] = {"validation": {"review": [
        {"common:scope": [{"common:method": [{"@name": "a"}, {"@name": "b"}]}],
         "common:dataQualityIndicators": {"common:dataQualityIndicator": [
             {"@name": "accuracy", "@value": "unknown"}]}},
        {"scope": {"method": {"name": "c"}}},
    ]}}
    assert field(raw, "review/0/common:scope/0/common:method/1/@name")["value"] == "b"
    assert field(raw, "review/1/scope/method/name")["value"] == "c"
    assert field(raw, "common:dataQualityIndicator/0/@value")["label"] == "数据质量等级"
    assert not any("complianceDeclarations" in f["path"] for f in field_records(raw))


@pytest.mark.parametrize("text, limited", [
    ("仅供内部建模使用", True), ("Local working draft", True), ("公开用于科研和教学", False),
])
def test_stated_access_limits_are_reviewer_questions(text, limited):
    raw = sample("flow")
    raw["flowDataSet"]["administrativeInformation"] = {
        "publicationAndOwnership": {"common:accessRestrictions": [{"#text": text}]}}
    row = field(raw, "common:accessRestrictions")
    assert row["requirement"] == "optional"
    assert bool(row["cues"]) is limited


def test_subsets_locations_and_distributions_use_separate_evidence():
    path = Path(__file__).parent / "fixtures/field-review/conditional-fields.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    body = raw["processDataSet"]
    labels = {"子数据集标识符", "子地点代表性说明", "参数分布", "参数相对标准偏差", "注册号",
              "交换量相对标准偏差", "交换量下限", "交换量上限"}
    records = [r for r in field_records(raw) if r["label"] in labels]
    assert {r["label"] for r in records} == labels
    assert all(r["state"] == "present" and not r["cues"] for r in records)
    assert field(raw, "1/descriptionOfRestrictions")["value"] == "仅含第二生产线。"
    assert field(raw, "0/resultingAmount")["cues"] == []
    assert not any(r["path"].endswith("/1/maximumAmount") for r in records)
    info = body["processInformation"]
    info["dataSetInformation"]["common:identifierOfSubDataSet"] = "-"
    info["geography"]["subLocationOfOperationSupplyOrProduction"][1]["descriptionOfRestrictions"] = "待填"
    info["mathematicalRelations"]["variableParameter"][0]["relativeStandardDeviation95In"] = -1
    body["administrativeInformation"]["publicationAndOwnership"]["common:registrationNumber"] = "—"
    x, y = body["exchanges"]["exchange"]
    x["minimumAmount"] = 1.7
    y["relativeStandardDeviation95In"] = -10
    assert "区间" in field(raw, "0/resultingAmount")["cues"][0]
    x.pop("maximumAmount")
    assert field(raw, "0/maximumAmount")["state"] == "absent"
    assert field(raw, "0/descriptionOfRestrictions")["cues"] == []
    assert field(raw, "1/descriptionOfRestrictions")["state"] == "placeholder"
    assert field(raw, "common:registrationNumber")["state"] == "placeholder"
    assert field(raw, "common:identifierOfSubDataSet")["state"] == "placeholder"
    assert "为负" in field(raw, "0/relativeStandardDeviation95In")["cues"][0]
    assert "为负" in field(raw, "1/relativeStandardDeviation95In")["cues"][0]
