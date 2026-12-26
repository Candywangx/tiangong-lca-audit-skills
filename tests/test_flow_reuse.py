"""A search result, a missing page and an interchangeable flow are different facts."""
import json
from copy import deepcopy

import pytest

from tiangong_audit.contracts.agent_review import new_agent_findings_template, validate_agent_findings
from tiangong_audit.contracts.fields import FLOW_RULE
from tiangong_audit.integrations.tiangong_api import DatasetAPI
from tiangong_audit.workflows.flow_reuse import (
    FlowLibrary, exchange_conversion_checks, flow_evidence_gaps, review_flow, write_flow_reviews,
)
from tiangong_audit.workflows.intake import intake_review
from tiangong_audit.workflows.linked_flows import LinkedFlowResolver

V = "01.00.001"


def flow_row(uid="new", state=20, version=V, kind="Product flow"):
    return {"id": uid, "version": version, "state_code": state, "json": {"flowDataSet": {
        "flowInformation": {"dataSetInformation": {
            "common:UUID": uid, "name": {"baseName": [{"@xml:lang": "zh", "#text": "合成材料"}]},
            "common:synonyms": {"#text": "Test Resin；样例树脂"},
            "classificationInformation": {"common:classification": {"common:class": {"@classId": "X"}}}},
            "quantitativeReference": {"referenceToReferenceFlowProperty": 0}},
        "administrativeInformation": {"publicationAndOwnership": {"common:dataSetVersion": version}},
        "modellingAndValidation": {"LCIMethod": {"typeOfDataSet": kind}},
        "flowProperties": {"flowProperty": {"@dataSetInternalID": 0, "meanValue": 1,
            "referenceToFlowPropertyDataSet": {"@refObjectId": "mass", "@version": V}}}}}}


def name(uid="existing", name="合成材料", state=100, **kw):
    return dict(id=uid, version=kw.pop("version", V), state_code=state, base=name, **kw)


class Api:
    def __init__(self, kind="Product flow"):
        self.kind = kind

    def get_flow(self, uid, version):
        return flow_row(uid, 20 if uid == "new" else 100, version,
                        self.kind if uid == "existing" else "Product flow")

    def get_flow_property(self, uid, version):
        return {"id": uid, "version": version, "json": {"flowPropertyDataSet": {
            "flowPropertiesInformation": {"quantitativeReference": {
                "referenceToReferenceUnitGroup": {"@refObjectId": "units", "@version": V}}}}}}

    def get_unit_group(self, uid, version):
        return {"id": uid, "version": version, "json": {"unitGroupDataSet": {
            "unitGroupInformation": {"quantitativeReference": {"referenceToReferenceUnit": 0}},
            "units": {"unit": {"@dataSetInternalID": 0, "name": "kg"}}}}}


def test_search_multilingual_aliases_versions_access_and_cas():
    lib = FlowLibrary([name("new"), name("new", version="01.00.000"),
                       name("alias", "TEST resin"), name("reverse", "other", synonyms="Other;样例树脂"),
                       name("restricted", state=200), name("cas", "another", cas="123-45-6"),
                       name("related", "上位词"), name("input-typo", "无关")])
    raw = flow_row()["json"]["flowDataSet"]
    raw["flowInformation"]["dataSetInformation"]["CASNumber"] = "123-45-6"
    result = lib.search(raw, ("new", V), extra_terms=["上位词"])
    assert result["status"] == "complete"
    hits = {c["id"]: c for c in result["candidates"]}
    assert set(hits) == {"new", "alias", "reverse", "restricted", "cas", "related"}
    assert hits["new"]["same_uuid"] and hits["new"]["version"] == "01.00.000"
    assert hits["restricted"]["scope"] == "commercial"
    assert hits["cas"]["matched_by"] == ["cas/cas:123-45-6"]


@pytest.mark.parametrize("given, catalog", [
    ("000123-45-6", "123-45-6"),
    ("123-45-6", "000123-45-6"),
])
def test_cas_lookup_allows_first_block_padding_without_rewriting_evidence(given, catalog):
    from tiangong_audit.workflows.flow_reuse import comparison

    library = FlowLibrary([name("other", "另一名称", cas=catalog),
                           name("isomer", "不同编号", cas="123-54-6"),
                           name("suffix", "末位不同", cas="123-45-0")])
    raw = flow_row()["json"]["flowDataSet"]
    data = raw["flowInformation"]["dataSetInformation"]
    data["CASNumber"] = given
    hits = library.search(raw, ("new", V))["candidates"]
    assert [c["id"] for c in hits] == ["other"]
    assert data.pop("CASNumber") == given
    hits = library.search(raw, ("new", V), extra_terms=[given])["candidates"]
    assert [c["id"] for c in hits] == ["other"]
    assert comparison({"cas": given}, {"cas": catalog})["cas"] == "different"


def test_seek_paging_keeps_all_versions_despite_server_cap():
    class Picker:
        def select(self, table, *, filters, columns, limit, offset):
            assert table == "flows" and filters["state_code"] == "in.(100,200)"
            assert "synonyms" in columns and limit == 1000
            rows = [name("a", version="v1"), name("a", version="v2"), name("b")]
            return [r for r in rows if r["id"] >= filters.get("id", "gte.")[4:]][offset:offset+1]
    result = list(DatasetAPI(Picker()).published_flow_names())
    assert [(r["id"], r["version"]) for r in result] == [("a", "v1"), ("a", "v2"), ("b", V)]


def test_invalid_or_partial_results_do_not_look_like_zero_matches():
    def broken():
        yield name()
        raise TimeoutError()

    raw = flow_row()["json"]["flowDataSet"]
    for rows in (broken(), [], [name(), name()], [name(state=0)], [name(name="")]):
        assert FlowLibrary(rows).search(raw, ("new", V))["status"] in ("failed", "incomplete")
    miss = FlowLibrary([name(name="unrelated")]).search(raw, ("new", V))
    assert miss["status"] == "complete" and not miss["candidates"]
    assert FlowLibrary([name()]).search({}, ("new", V))["status"] == "unsearchable"


def assessment(tmp_path, kind="Product flow", rows=None):
    resolver = LinkedFlowResolver(Api(kind), case_root=tmp_path, root=tmp_path)
    resolver.resolve_one("new", V)
    resolver.write_index()
    raw = flow_row()["json"]
    write_flow_reviews(resolver, raw, library=FlowLibrary(rows if rows is not None else [name()]))
    answer = json.loads((tmp_path / "agent-review/flow-decisions.template.json").read_text())
    decision = answer["decisions"][0]
    decision.update(basis="同一对象及用途，质量单位一致，已查说明和规格", decision="recommend_reuse",
                    selected={"id": "existing", "version": V},
                    evidence_refs=["precheck/flow-reuse.json#/flows/0"])
    decision["fields"] = {k: "按合成字段核对" for k in decision["fields"]}
    return raw, answer, tmp_path / "agent-review/flow-decisions.json"


def test_new_flow_checks_and_snapshot_bound_decision(tmp_path):
    raw, answer, path = assessment(tmp_path)
    assert flow_evidence_gaps(tmp_path, raw)
    path.write_text(json.dumps(answer))
    assert flow_evidence_gaps(tmp_path, raw) == []
    changed = deepcopy(raw)
    changed["flowDataSet"]["extra"] = True
    assert flow_evidence_gaps(tmp_path, changed)
    hit = json.loads((tmp_path / "precheck/flow-reuse.json").read_text())["flows"][0]
    assert hit["search"]["candidates"][0]["comparison"]["unit"] == "same_value"
    assert hit["fields"]["fields"] and hit["profile"]["unit"] == "kg"
    (tmp_path / hit["search"]["candidates"][0]["profile"]["path"]).unlink()
    assert flow_evidence_gaps(tmp_path, raw)


@pytest.mark.parametrize("problem", ["wrong_version", "omitted_field", "no_basis", "stale_digest",
                                    "duplicate", "restricted", "wrong_role", "unavailable", "hidden_hit"])
def test_unsupported_substitutions_or_skips_do_not_clear(tmp_path, problem):
    rows = [] if problem == "unavailable" else [name()]
    if problem == "restricted":
        rows = [name(state=200), name(uid="a", name="其他")]
    raw, answer, path = assessment(tmp_path, "Waste flow" if problem == "wrong_role" else "Product flow", rows)
    decision = answer["decisions"][0]
    if problem == "wrong_version":
        decision["selected"]["version"] = "02.00.000"
    if problem == "omitted_field":
        decision["fields"].popitem()
    if problem == "no_basis":
        decision["basis"] = " "
    if problem == "stale_digest":
        answer["evidence_sha256"] = "old"
    if problem == "duplicate":
        answer["decisions"].append(decision)
    if problem == "hidden_hit":
        decision.update(decision="no_match", selected=None)
    path.write_text(json.dumps(answer))
    assert flow_evidence_gaps(tmp_path, raw)


def test_published_flow_does_not_trigger_creation_demand(tmp_path):
    resolver = LinkedFlowResolver(Api(), case_root=tmp_path, root=tmp_path)
    key = ("existing", V)
    entry = resolver.resolve_one(*key)
    assert review_flow(entry, key, FlowLibrary([]), resolver)["status"] == "published"


def test_standalone_flow_intake_never_calls_a_process_or_model(tmp_path):
    class Client:
        def rpc(self, name, payload):
            assert name == "qry_review_get_items"
            return [{"id": "r", "data_id": "new", "data_version": V, "json": {"data": {"table": "flows"}}}]

        def select(self, table, *, filters, **kwargs):
            getter = {"flows": Api().get_flow, "flowproperties": Api().get_flow_property,
                      "unitgroups": Api().get_unit_group}[table]
            return [getter(filters["id"][3:], filters["version"][3:])]

    result = intake_review("r", root=tmp_path, client=Client(), flow_library=FlowLibrary([name()]))
    assert result["dataset_type"] == "flow"
    assert result["flow_review"]["review_count"] == 1
    folder = tmp_path / "cases" / result["case_dir"]
    assert (folder / "precheck/fields.json").exists()
    assert not (folder / "reports/audit-result.platform.json").exists()


def test_reuse_alone_is_never_a_blocker():
    payload = new_agent_findings_template(review_id="r", dataset_type="process")
    payload["reviewed_by"] = "fixture"
    for r in payload["rule_reviews"]:
        r.update(verdict="pass", evidence="测试", evidence_refs=["data.json"])
    rule = next(r for r in payload["rule_reviews"] if r["rule_id"] == FLOW_RULE)
    rule.update(verdict="fail", severity="blocking", suggestion="换用已有流")
    assert any("advisory only" in e for e in validate_agent_findings(payload))
    rule.update(severity="advisory")
    assert not validate_agent_findings(payload)


def test_platform_cannot_clear_reuse_after_losing_its_snapshot(tmp_path):
    folder = tmp_path / "snapshots"
    folder.mkdir()
    (folder / "review-task.json").write_text("{}")
    payload = new_agent_findings_template(review_id="r", dataset_type="process")
    payload["reviewed_by"] = "fixture"
    for r in payload["rule_reviews"]:
        r.update(verdict="pass", evidence="样例", evidence_refs=["snapshots/review-task.json"])
    assert any("missing platform snapshot" in e for e in validate_agent_findings(payload, case_root=tmp_path))


def test_scope_and_declared_previous_identity_are_kept_separate():
    raw = flow_row()["json"]["flowDataSet"]
    raw["administrativeInformation"]["publicationAndOwnership"]["common:referenceToPrecedingDataSetVersion"] = {
        "@refObjectId": "old", "@version": V}
    catalog = FlowLibrary([name("old", "旧称"), name("excluded"), name("keep")],
                          excluded_keys=[("excluded", V)])
    result = catalog.search(raw, ("new", V))
    assert result["catalog"]["counts"] == {"open": 2, "excluded": 1}
    hits = {c["id"]: c for c in result["candidates"]}
    assert set(hits) == {"old", "keep"}
    assert hits["old"]["matched_by"] == ["declared_predecessor"]
    assert not hits["old"]["same_uuid"]


def test_broader_electricity_search_preserves_role_difference(tmp_path):
    resolver = LinkedFlowResolver(Api(), case_root=tmp_path, root=tmp_path)
    new = flow_row()
    new["json"]["flowDataSet"]["flowInformation"]["dataSetInformation"]["name"]["baseName"] = "工序用电量（示例）"
    lib = FlowLibrary([name("supply", "Electricity, at user", flow_type="Product flow"),
                       name("waste", "电力", flow_type="Waste flow")])
    r = review_flow(resolver.attach(new, "new", V), ("new", V), lib, resolver)
    assert {c["id"]: c["status"] for c in r["search"]["candidates"]} == {
        "supply": "read", "waste": "different_role"}
    assert ("waste", V) not in resolver.lookup
    assert ("supply", V) in resolver.lookup


def test_exact_prefetch_with_missing_and_restricted_rows_falls_back():
    a, b = "1" * 36, "2" * 36

    class Client:
        def __init__(self):
            self.calls = []

        def select(self, table, *, filters, **kwargs):
            self.calls.append(filters)
            if filters["id"].startswith("in."):
                assert filters["state_code"] == "eq.100"
                return [flow_row(a, 100), flow_row(b, 200)]
            return [flow_row(b, 200)]

    client = Client()
    api = DatasetAPI(client)
    api.prefetch_open_flows([(a, V), (b, V)])
    assert api.get_flow(a, V)["state_code"] == 100
    assert len(client.calls) == 1
    assert api.get_flow(b, V)["state_code"] == 200
    assert client.calls[-1]["id"] == "eq." + b


@pytest.mark.parametrize("what", ["unit", "role", "classification", "cas", "status"])
def test_snapshot_content_and_candidate_state_are_bound(tmp_path, what):
    from tiangong_audit.cli import main

    raw, answer, path = assessment(tmp_path)
    (tmp_path / "snapshots/dataset.raw.json").write_text(json.dumps(raw))
    (tmp_path / "snapshots/review-task.json").write_text("{}")
    path.write_text(json.dumps(answer))
    cmd = ["check-flow-decisions", "--case-root", str(tmp_path)]
    assert main(cmd) == 0
    evidence = json.loads((tmp_path / "precheck/flow-reuse.json").read_text())
    other = evidence["flows"][0]["search"]["candidates"][0]
    snap = tmp_path / other["profile"]["path"]
    archived = json.loads(snap.read_text())
    if what == "unit":
        archived["unit_group"]["json"]["unitGroupDataSet"]["units"]["unit"]["name"] = "L"
    elif what == "status":
        archived["flow"]["state_code"] = 200
    else:
        archived["flow"]["json"]["flowDataSet"][what] = "changed"
    snap.write_text(json.dumps(archived))
    assert main(cmd) == 1


def test_decision_cannot_lose_a_flow_or_contradict_recommendation(tmp_path):
    raw, answers, path = assessment(tmp_path)
    path.write_text(json.dumps(answers))
    assert flow_evidence_gaps(tmp_path, raw, recommended=False)
    assert not flow_evidence_gaps(tmp_path, raw, recommended=True)
    index = tmp_path / "snapshots/linked-flows.json"
    index.write_text('{"flows": []}')
    assert flow_evidence_gaps(tmp_path, raw)


def test_missing_unit_chain_prevents_recommendation_even_if_symbols_match(tmp_path):
    class Broken(Api):
        def get_unit_group(self, uid, version):
            row = super().get_unit_group(uid, version)
            row["json"]["unitGroupDataSet"]["unitGroupInformation"]["dataSetInformation"] = {
                "common:UUID": "wrong-group"}
            return row

    resolver = LinkedFlowResolver(Broken(), case_root=tmp_path, root=tmp_path)
    assert resolver.resolve_one("new", V)["unit_status"] == "unit_group_identity_conflict"


def test_no_search_match_is_scoped_and_does_not_override_matching_entries(tmp_path):
    raw, answer, path = assessment(tmp_path, rows=[name("other", "另一物质")])
    answer["decisions"][0].update(decision="no_match", selected=None, basis="复核检索范围，未看到相符对象")
    path.write_text(json.dumps(answer))
    assert not flow_evidence_gaps(tmp_path, raw)
    assert flow_evidence_gaps(tmp_path, raw, recommended=True)


def test_broader_search_handles_numeric_grade_without_splitting_chemical_locants():
    raw = flow_row()["json"]["flowDataSet"]
    data = raw["flowInformation"]["dataSetInformation"]
    data["name"]["baseName"] = "示例金属，99.9%"
    data["common:synonyms"] = "1,2-二氯乙烷；1, 2-二氯乙烷"
    lib = FlowLibrary([name("metal", "示例金属"), name("wrong", "2-二氯乙烷"), name("digit", "1")])
    result = lib.search(raw, ("new", V))
    assert [c["id"] for c in result["candidates"]] == ["metal"]
    assert result["terms"]["aliases"] == ["1,2-二氯乙烷"]
    assert result["terms"]["base"] == ["示例金属,99.9%"]


@pytest.mark.parametrize("factor, stated, accepted", [
    (15, 15, True), (16, 15, False), (15, 12, False), (None, 15, False),
])
def test_non_reference_conversions_are_resolved_and_compared(tmp_path, factor, stated, accepted):
    class EnergyApi(Api):
        def get_flow(self, uid, version):
            value = super().get_flow(uid, version)
            if uid == "new":
                data = value["json"]["flowDataSet"]["flowInformation"]["dataSetInformation"]
                data["name"]["flowProperties"] = f"低位热值 {stated} MJ/kg"
            elif factor is None:
                return value
            group = value["json"]["flowDataSet"]["flowProperties"]
            group["flowProperty"] = [group["flowProperty"], {
                "@dataSetInternalID": 1, "meanValue": 15 if uid == "new" else factor,
                "referenceToFlowPropertyDataSet": {"@refObjectId": "heat", "@version": V,
                                                   "common:shortDescription": "低位热值"}}]
            return value

        def get_flow_property(self, uid, version):
            row = super().get_flow_property(uid, version)
            if uid == "heat":
                ref = row["json"]["flowPropertyDataSet"]["flowPropertiesInformation"]["quantitativeReference"]
                ref["referenceToReferenceUnitGroup"]["@refObjectId"] = "energy"
            return row

        def get_unit_group(self, uid, version):
            row = super().get_unit_group(uid, version)
            if uid == "energy":
                row["json"]["unitGroupDataSet"]["units"]["unit"]["name"] = "MJ"
            return row

    api = EnergyApi()
    resolver = LinkedFlowResolver(api, case_root=tmp_path, root=tmp_path)
    raw = api.get_flow("new", V)["json"]
    resolved = resolver.resolve_one("new", V)
    assert resolved["reference_unit"] == "kg"
    assert resolved["other_properties"][0]["reference_unit"] == "MJ"
    resolver.write_index()
    write_flow_reviews(resolver, raw, library=FlowLibrary([name()]))
    answer = json.loads((tmp_path / "agent-review/flow-decisions.template.json").read_text())
    choice = answer["decisions"][0]
    choice.update(basis="核对质量和热值基准", decision="recommend_reuse", selected={"id": "existing", "version": V},
                  evidence_refs=["precheck/flow-reuse.json#/flows/0"])
    choice["fields"] = {k: "已比对名称、单位和系数" for k in choice["fields"]}
    (tmp_path / "agent-review/flow-decisions.json").write_text(json.dumps(answer))
    assert (not flow_evidence_gaps(tmp_path, raw)) is accepted


def test_explicit_reference_to_published_flow_is_a_lead_not_an_unrelated_identifier():
    old = "a" * 8 + "-aaaa-aaaa-aaaa-" + "a" * 12
    other = old.replace("a", "b")
    lib = FlowLibrary([name(old, "旧产品"), name(other, "非流描述引用"), name("synonym", "别名", cas="123-45-6")])
    raw = flow_row()["json"]["flowDataSet"]
    data = raw["flowInformation"]["dataSetInformation"]
    data["common:generalComment"] = f"原始流 {old}，所用属性 {other}。"
    result = lib.search(raw, ("new", V))
    assert result["terms"]["cited_ids"] == [old]
    assert [c["id"] for c in result["candidates"]] == [old]
    assert result["candidates"][0]["matched_by"] == ["cited_flow_id"]
    del data["common:generalComment"]
    result = lib.search(raw, ("new", V), extra_terms=[old, "123-45-6"])
    assert {c["id"] for c in result["candidates"]} == {old, "synonym"}
    assert not lib.search(raw, ("new", V))["candidates"]


@pytest.mark.parametrize("blank", ["待核", "pending", 1, "　", "待填", "不适用"])
def test_creation_reason_requires_a_substantive_record(tmp_path, blank):
    raw, answer, path = assessment(tmp_path)
    answer["decisions"][0]["basis"] = blank
    path.write_text(json.dumps(answer))
    assert flow_evidence_gaps(tmp_path, raw)


def test_unrelated_snapshot_is_not_evidence_of_this_search(tmp_path):
    raw, answer, path = assessment(tmp_path)
    answer["decisions"][0]["evidence_refs"] = ["snapshots/linked-flows.json"]
    path.write_text(json.dumps(answer))
    assert flow_evidence_gaps(tmp_path, raw)


@pytest.mark.parametrize("left, right, ok", [("Co", "CO", False), ("H₂O", "H2O", True)])
def test_formula_keeps_element_case_and_allows_subscript_notation(tmp_path, left, right, ok):
    class FormulaApi(Api):
        def get_flow(self, uid, version):
            row = super().get_flow(uid, version)
            data = row["json"]["flowDataSet"]["flowInformation"]["dataSetInformation"]
            data["sumFormula"] = left if uid == "new" else right
            if uid != "new":
                data["classificationInformation"]["common:classification"]["@name"] = "test"
            return row

    api = FormulaApi()
    resolver = LinkedFlowResolver(api, case_root=tmp_path, root=tmp_path)
    raw = api.get_flow("new", V)["json"]
    resolver.resolve_one("new", V)
    resolver.write_index()
    write_flow_reviews(resolver, raw, library=FlowLibrary([name()]))
    comparison = json.loads((tmp_path / "precheck/flow-reuse.json").read_text())["flows"][0]["search"]["candidates"][0]
    assert comparison["comparison"]["classification_codes"] == "same_value"
    assert comparison["comparison"]["classification"] == "different"
    answer = json.loads((tmp_path / "agent-review/flow-decisions.template.json").read_text())
    choice = answer["decisions"][0]
    choice.update(basis="已查物质名称、组成及单位", decision="recommend_reuse",
                  selected={"id": "existing", "version": V},
                  evidence_refs=["precheck/flow-reuse.json#/flows/0/search"])
    choice["fields"] = {k: "已核对本版原值及适用条件" for k in choice["fields"]}
    (tmp_path / "agent-review/flow-decisions.json").write_text(json.dumps(answer))
    assert (not flow_evidence_gaps(tmp_path, raw)) is ok


def _conversion_inputs(comment):
    exchange = {"@dataSetInternalID": 0, "referenceToFlowDataSet": {"@refObjectId": "gas", "@version": V},
                "generalComment": comment}
    props = [
        {"index": 1, "unit_status": "resolved", "property_name": ["Mass"], "reference_unit": "kg", "factor": "0.8"},
        {"index": 2, "unit_status": "resolved", "property_name": ["净热值"], "reference_unit": "MJ", "factor": 30},
    ]
    record = {"id": "gas", "version": V, "status": "published", "profile": {
        "status": "verified", "unit_status": "resolved", "unit": "m3", "factor": 1, "other_properties": props,
    }}
    return exchange, record


def test_exchange_factors_are_compared_in_context_for_the_exact_version():
    row, record = _conversion_inputs([
        {"@xml:lang": "zh", "#text": "按0.75 kg/m³计算，低位热值30 MJ/m3、高位热值32 MJ/m3"},
        {"@xml:lang": "en", "#text": "Density 0.75 kg/m3, net calorific value 30 MJ/m3"},
    ])
    other = deepcopy(row)
    other["referenceToFlowDataSet"]["@version"] = "other"
    raw = {"processDataSet": {"exchanges": {"exchange": [other, row]}}}
    checks = exchange_conversion_checks(raw, [record])
    assert [(c["unit"], c["comparison"]) for c in checks] == [("kg/m3", "different"), ("MJ/m3", "same_value")]
    assert checks[0]["internal_id"] == "0" and checks[0]["exchange"].endswith("/exchange/1")
    assert checks[0]["factor"] == "0.8" and checks[0]["property_index"] == 1
    row["generalComment"] = "29 MJ/m3 低位热值"
    assert exchange_conversion_checks(raw, [record])[0]["comparison"] == "different"


@pytest.mark.parametrize("comment", ["0.75 kg/Nm³", "0.75 kg/m²", "1,000 kg/m³", "HHV 34 MJ/m3", "30 MJ/m3"])
def test_different_or_unknown_basis_is_not_a_conversion_error(comment):
    row, record = _conversion_inputs(comment)
    assert not exchange_conversion_checks({"exchanges": {"exchange": row}}, [record])


def test_factor_check_requires_bound_units_and_total_mass():
    row, record = _conversion_inputs("0.75 kg/m3")
    raw = {"processDataSet": {"exchanges": {"exchange": row}}}
    assert exchange_conversion_checks(raw, [record])[0]["exchange"].endswith("/exchange")
    mass = record["profile"]["other_properties"][0]
    mass["unit_status"] = "unverified"
    assert not exchange_conversion_checks(raw, [record])
    mass.update(unit_status="resolved", property_name=["Carbon mass"])
    assert not exchange_conversion_checks(raw, [record])


@pytest.mark.parametrize(("quantity", "message", "expected", "value"), [
    ("100.02", "用气 100.02 m³，低位热值 3,001 MJ", "within_rounding", "3000.60"),
    ("100.02", "100.02 m3 of gas (3,001.0 MJ LHV)", "different", "3000.60"),
    ("2", "2 m³，低位热值 61 MJ", "different", "60"),
])
def test_energy_totals_use_the_result_and_the_precision_of_the_stated_heat(quantity, message, expected, value):
    row, record = _conversion_inputs(message)
    row.update(resultingAmount=quantity, meanAmount="1")
    checks = exchange_conversion_checks({"exchanges": {"exchange": row}}, [record])
    assert len(checks) == 1 and checks[0]["kind"] == "energy_total"
    assert checks[0]["comparison"] == expected and checks[0]["calculated_mj"] == value
    assert checks[0]["property_index"] == 2 and checks[0]["basis"] == "net"
    del row["resultingAmount"]
    assert not exchange_conversion_checks({"exchanges": {"exchange": row}}, [record])


@pytest.mark.parametrize("comment", [
    "2 Nm³，低位热值 60 MJ", "2 m³，低位热值 60 MJ/t", "2 m³，低位热值 50 MJ，余热 10 MJ",
    "2 m³，高位热值 62 MJ", "2 m³，燃烧供热 60 MJ", "2 kg，低位热值 60 MJ", "2 m³，LHV 30–32 MJ",
    "原始年耗 100 m³，低位热值 3,000 MJ", "两台锅炉各 2 m³ 和 4 m³，低位热值 180 MJ",
])
def test_heat_total_is_skipped_when_the_basis_or_total_is_ambiguous(comment):
    row, record = _conversion_inputs(comment)
    row["resultingAmount"] = 2
    assert not exchange_conversion_checks({"exchanges": {"exchange": row}}, [record])


@pytest.mark.parametrize(("advice", "expected"), [
    ("参考流 a0be1200 使用流属性 c0ffee88 和单位组 b0be1100", ["property"]),
    ("Reference flow a0be1200, flow property a0be1100, unit group c0ffee88", ["unit_group"]),
    ("基准流a0be1200，流属性a0be1100，单位组b0be1100", []),
    ("参考流 d0be1200，单位组 c0ffee88", []),
    ("参考流 a0be1200 和参考流 c0ffee88 比较，单位组 c0ffee88", []),
    ("沿用单位组 c0ffee88", []),
])
def test_reference_advice_uses_the_unique_bound_exchange(tmp_path, advice, expected):
    class RefApi(Api):
        def get_flow(self, uid, version):
            row = flow_row(uid, 100, version)
            prop = row["json"]["flowDataSet"]["flowProperties"]["flowProperty"]
            prop["referenceToFlowPropertyDataSet"]["@refObjectId"] = "a0be1100"
            return row

        def get_flow_property(self, uid, version):
            row = super().get_flow_property(uid, version)
            info = row["json"]["flowPropertyDataSet"]["flowPropertiesInformation"]
            info["quantitativeReference"]["referenceToReferenceUnitGroup"]["@refObjectId"] = "b0be1100"
            return row

    row = {"@dataSetInternalID": 0, "referenceToFlowDataSet": {"@refObjectId": "a0be1200", "@version": V}}
    body = {"processInformation": {"quantitativeReference": {"referenceToReferenceFlow": "0"}},
            "exchanges": {"exchange": [row]},
            "modellingAndValidation": {"dataSourcesTreatmentAndRepresentativeness": {
                "useAdviceForDataSet": [{"@xml:lang": "zh", "#text": advice}]}}}
    resolver = LinkedFlowResolver(RefApi(), case_root=tmp_path, root=tmp_path)
    resolver.resolve_one("a0be1200", V)
    library = FlowLibrary([])

    def lookup():
        write_flow_reviews(resolver, {"processDataSet": body}, library=library)
        result = json.loads((tmp_path / "precheck/flow-reuse.json").read_text())
        return [c["part"] for c in result.get("reference_advice_checks", [])]

    assert lookup() == expected
    body["exchanges"]["exchange"].append(deepcopy(row))
    assert not lookup()
    body["exchanges"]["exchange"].pop()
    row["referenceToFlowDataSet"]["@version"] = "other"
    assert not lookup()
