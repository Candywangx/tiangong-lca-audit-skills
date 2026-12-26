"""Case-local audit trail for program checks. These records are not findings."""
from __future__ import annotations

from collections import Counter, defaultdict
import json
from pathlib import Path
import re
from typing import Any

from tiangong_audit.contracts.evidence_ref import resolve_evidence_ref
from tiangong_audit.normalizer.projected import _flow_binding
from tiangong_audit.contracts.fields import field_review


def _record(status: str, evidence: str, action: str = "") -> dict[str, str]:
    return {"status": status, "evidence": evidence, "action": action}


def _obj(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _rows(value: Any) -> list[dict]:
    if value is None:
        return []
    return [_obj(item) for item in value] if isinstance(value, list) else [_obj(value)]


def _read(root: Path, name: str) -> dict:
    """Resolve paths from evidence indexes within this case, never a sibling case."""
    try:
        ref = resolve_evidence_ref(name, case_root=root)
        if any(part is not None for part in (ref.pointer, ref.page, ref.block)):
            return {}
        return _obj(json.loads(ref.path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def _field(item: dict, key: str) -> Any:
    return item.get("common:" + key, item.get(key))


def _empty_paths(value: Any, path: str = ""):
    if isinstance(value, (dict, list)) and value:
        for key, child in (value.items() if isinstance(value, dict) else enumerate(value)):
            token = str(key).replace("~", "~0").replace("/", "~1")
            yield from _empty_paths(child, f"{path}/{token}")
    elif value is None or value in ([], {}) or (isinstance(value, str) and not value.strip()):
        yield f"{path or '/'}({'null' if value is None else '空'})"


def _empty_check(raw: dict, body: dict, kind: str, findings: list[dict]) -> dict:
    core = {
        "process": ("processInformation", "modellingAndValidation", "exchanges"),
        "model": ("lifeCycleModelInformation",),
    }.get(kind, ())
    absent = [key for key in core if key not in body]
    empty = list(_empty_paths(raw))
    questions = [str(i) for i, row in enumerate(findings, 1)
                 if row.get("rule_id") == "common.optional.empty" and row.get("platform_actionable", True)]
    evidence = (f"原始快照显式空值 {len(empty)} 处（含空容器）{'、'.join(empty)}。"
                f"核心窗口缺键 {'、'.join(absent) or '无'}。已排除数值 0 和布尔假。")
    if not body:
        return _record("gap", evidence, "先取得完整原始快照，投影缺键不能证明提交内容为空。")
    if questions:
        return _record("review", evidence + f" 涉及空值的发现序号 {'、'.join(questions)}。",
                       "复核对应版本的必填性、可空性和替代证据，撤下仅凭选填空值提出的要求。")
    return _record("checked", evidence + " 空值只做登记，核心影响见材料齐备性检查。")


def _scope(root: Path, kind: str, complete: bool, findings: list[dict]) -> dict:
    # Reuse the exact version/content gate that preceded semantic review.
    from tiangong_audit.workflows.title_duplicate import require_title_duplicate_clearance

    case = _read(root, "case.json")
    try:
        require_title_duplicate_clearance(root, case.get("dataset_id"), case.get("version"), kind)
    except (OSError, ValueError):
        return _record("gap", "未能核实本版本的查重放行依据。", "审核方应重新完成题目查重，暂停出结论。")
    counts = Counter(row.get("severity") for row in findings)
    evidence = (f"本版本题目查重已放行，天工核心审核{'已完成' if complete else '未完成'}。"
                f"阻断 {counts['blocking']}，信息缺口 {counts['input_gap']}，"
                f"人工确认 {counts['manual_review']}。ILCD 单列。")
    if not complete:
        return _record("review", evidence, "按覆盖记录补审缺项或限定结论范围，保留已证实的阻断。")
    return _record("checked", evidence)


def _process_inputs(process: dict, exchanges: list[dict], root: Path, precheck: dict) -> tuple[dict, dict]:
    info = _obj(process.get("processInformation"))
    data = _obj(info.get("dataSetInformation"))
    modelling = _obj(process.get("modellingAndValidation"))
    admin = _obj(process.get("administrativeInformation"))
    publication = _obj(admin.get("publicationAndOwnership"))
    entry = _obj(admin.get("dataEntryBy"))
    commission = _obj(_field(admin, "commissionerAndGoal"))
    uuid = _field(data, "UUID") or data.get("@UUID")
    version = _field(publication, "dataSetVersion")
    case = _read(root, "case.json")
    identity = _obj(precheck.get("dataset"))
    conflicts = []
    for label, a, b, c in (("ID", uuid, case.get("dataset_id"), identity.get("id")),
                            ("版本", version, case.get("version"), identity.get("version"))):
        if len({str(x) for x in (a, b, c) if x}) > 1:
            conflicts.append(label + "不一致")
    fields = {
        "过程 ID": uuid or case.get("dataset_id"),
        "过程版本": version or case.get("version"),
        "过程信息": info,
        "基本名称": _obj(data.get("name")).get("baseName"),
        "建模信息": modelling,
        "类型": _obj(modelling.get("LCIMethodAndAllocation")).get("typeOfDataSet"),
        "输入输出": exchanges,
    }
    missing = [name for name, value in fields.items() if not value] + conflicts
    ids = [str(row.get("@dataSetInternalID", row.get("dataSetInternalID", ""))).strip() for row in exchanges]
    duplicates = [key for key, n in Counter(ids).items() if n > 1]
    if "" in ids or "None" in ids or duplicates:
        missing.append("交换编号缺失或重复")
    normalized = _read(root, "snapshots/dataset.normalized.json")
    if normalized:
        view = _obj(normalized.get("exchanges"))
        visible = Counter(str(row.get("internal_id", "")) for side in ("inputs", "outputs")
                          for row in _rows(view.get(side)))
        if visible != Counter(ids):
            missing.append(f"投影缺少 {list((Counter(ids) - visible).elements())}，多出 {list((visible - Counter(ids)).elements())}")
    coverage = _record(
        "gap" if missing else "checked",
        f"原始交换 {len(ids)} 笔，编号 {'、'.join(ids) or '无'}。"
        f"窗口及身份待补核 {'、'.join(missing) or '无'}。流版本见 P19，单位链见 P09，来源见 P24、P25。",
        "审核方先核对同版本的原件、窗口及完整清单。" if missing else "",
    )

    def linked(container: dict, key: str) -> bool:
        return any(ref.get("@refObjectId") or ref.get("refObjectId") for ref in _rows(_field(container, key)))

    publication_fields = {
        "UUID": uuid, "版本": version, "永久地址": _field(publication, "permanentDataSetURI"),
        "格式引用": linked(entry, "referenceToDataSetFormat"),
        "录入角色": linked(entry, "referenceToPersonOrEntityEnteringTheData"),
        "所有或委托角色": linked(publication, "referenceToOwnershipOfDataSet")
        or linked(commission, "referenceToCommissioner"),
    }
    unresolved = [key for key, value in publication_fields.items() if not value] + conflicts
    readiness = _record(
        "gap" if unresolved else "checked",
        f"发布身份字段及引用标识待核 {'、'.join(unresolved) or '无'}。仅核可定位性，未认证角色或发布资格。",
        "发布前核对适用契约及管理原件，内容初审不据此退回。" if unresolved else "",
    )
    return coverage, readiness


def _name_comparison(info: dict, flow: dict) -> dict:
    """Expose same-language name components to P02 without making a semantic decision."""
    def parts(data: dict) -> dict:
        result = defaultdict(list)
        name = _obj(_obj(data.get("dataSetInformation")).get("name"))
        for field in ("baseName", "treatmentStandardsRoutes", "mixAndLocationTypes",
                      "functionalUnitFlowProperties", "flowProperties"):
            key = "quantitative" if field in {"functionalUnitFlowProperties", "flowProperties"} else field
            values = name.get(field, [])
            for value in values if isinstance(values, list) else [values]:
                lang = str(_obj(value).get("@xml:lang") or "und")
                text = value if isinstance(value, str) else _obj(value).get("#text")
                if isinstance(text, str) and text.strip():
                    result[f"{key}.{lang}"].append(" ".join(text.split()))
        return result

    process, reference = parts(info), parts(_obj(flow.get("flowInformation")))
    return {key: {"process": process.get(key, []), "flow": reference.get(key, [])}
            for key in sorted(process.keys() | reference.keys())}


def _flow_identities(exchanges: list[dict], root: Path, info: dict) -> dict:
    index = _read(root, "snapshots/linked-flows.json")
    entries = defaultdict(list)
    snapshots = {}
    for item in _rows(index.get("flows")):
        entries[(str(item.get("flow_uuid", "")), str(item.get("flow_version", "")))].append(item)
    matches = 0
    details = []
    target = _obj(info.get("quantitativeReference")).get("referenceToReferenceFlow")
    if isinstance(target, list) and len(target) == 1:
        target = target[0]
    comparison = None
    targets = 0
    for pos, row in enumerate(exchanges, 1):
        ref = _obj(row.get("referenceToFlowDataSet"))
        flow = _obj(row.get("flowDataSet"))
        reference = _flow_binding(ref, {})
        key = (reference["reference_uuid"], reference["reference_version"])
        source = "内嵌"
        failure = ""
        if not all(key):
            failure = "引用标识或版本缺失"
        elif not flow:
            source = "关联索引"
            found = entries.get(key, [])
            if len(found) != 1:
                failure = "无精确版本记录" if not found else "索引记录重复"
            elif found[0].get("status") != "fetched":
                failure = {"not_found": "平台未找到该版本", "fetch_failed": "审核侧取数失败"}.get(
                    str(found[0].get("status")), "取证未完成")
            else:
                if key not in snapshots:
                    snapshots[key] = _obj(_read(root, found[0].get("path")).get("flow"))
                snapshot = snapshots[key]
                source = found[0].get("path") or source
                flow = _obj(_obj(snapshot.get("json_ordered")).get("flowDataSet")
                            or _obj(snapshot.get("json")).get("flowDataSet"))
                if any(snapshot.get(k) and snapshot[k] != v for k, v in zip(("id", "version"), key)):
                    failure = "平台行标识或版本冲突"
        if not failure:
            try:
                binding = _flow_binding(ref, flow)
                if binding["status"] != "matched":
                    actual = f"{binding['embedded_uuid'] or '?'}@{binding['embedded_version'] or '?'}"
                    failure = f"快照 {actual} 身份不符或不全"
            except AttributeError:
                failure = "快照身份结构不可读取"
        matches += int(not failure)
        label = row.get("@dataSetInternalID", row.get("dataSetInternalID", "?"))
        if isinstance(target, (str, int)) and str(label) == str(target) and str(target).strip():
            targets += 1
            if not failure:
                comparison = _name_comparison(info, flow)
        details.append(f"第{pos}笔 #{label} {key[0] or '?'}@{key[1] or '?'}（{source}）{failure or '相符'}")
    complete = bool(exchanges) and matches == len(exchanges)
    result = _record(
        "checked" if complete else "gap",
        f"同标识同版本核实 {matches}/{len(exchanges)} 笔。" + "。".join(details),
        "" if complete else "隔离未核实的流元数据，审核方补取准确版本后复查 P09、P17 和 P23。",
    )
    if targets == 1 and comparison:
        result["reference_names"] = comparison
    return result


def _status_opinions(findings: list[dict], root: Path) -> dict:
    opinions = _rows(_read(root, "agent-review/platform-opinions.json").get("items"))
    flagged = []
    for category, rows in (("发现", findings), ("意见", opinions)):
        for i, row in enumerate(rows, 1):
            if row.get("platform_actionable") is False:
                continue
            text = " ".join(str(row.get(k, "")) for k in ("text", "location", "evidence", "judgment", "suggestion"))
            if (row.get("rule_id") == "process.flow.review_status"
                    or (re.search("流|flow", text, re.I) and re.search(
                        r"未(?:通过|经)?审[核查]|待审|审核状态|unreviewed|not reviewed|review status", text, re.I))):
                flagged.append(f"{category} {i}")
    if flagged:
        return _record("review", f"{'、'.join(flagged)} 涉及流审核状态。",
                       "逐条回看所涉交换及独立内容证据，撤下仅以状态为据的意见。")
    return _record("checked", f"已筛查 {len(findings)} 条发现和 {len(opinions)} 条拟发意见，未命中流状态用语。")


def _model_inputs(model: dict, root: Path, findings: list[dict]) -> dict:
    # Reuse review_model's identity and quantity checks. Full report admission
    # remains there: an index row alone cannot establish a completed review.
    from tiangong_audit.workflows.model_review import (
        INDEX_PATH, INDEX_SCHEMA_VERSION, _reference_quantity, _snapshot_identity, dataset_snapshot_sha256,
    )

    info = _obj(model.get("lifeCycleModelInformation"))
    nodes = _rows(_obj(_obj(info.get("technology")).get("processes")).get("processInstance"))
    target = _obj(info.get("quantitativeReference")).get("referenceToReferenceProcess")
    if type(target) is int and target >= 0:
        target = str(target)
    index = _read(root, INDEX_PATH)
    versions = defaultdict(list)
    for row in _rows(index.get("process_audits")):
        versions[(str(row.get("process_id")), str(row.get("version")))].append(row)
    missing = [str(row.get("location")) for row in findings if row.get("severity") == "input_gap"
               and row.get("rule_id") in ("model.core.input_coverage", "model.linked_process.audit")]
    ids = [str(node.get("@dataSetInternalID", "")) for node in nodes]
    if index.get("schema_version") != INDEX_SCHEMA_VERSION:
        missing.append("关联审核索引缺失或版本不符")
    if len(set(ids)) != len(ids):
        missing.append("实例编号重复")
    if not target or ids.count(str(target)) != 1:
        missing.append("参考实例无法唯一定位")
    if not _obj(_obj(info.get("dataSetInformation")).get("name")).get("baseName"):
        missing.append("模型名称")
    paths = []
    snapshots = {}
    count = 0
    for node, key in zip(nodes, ids):
        ref = _obj(node.get("referenceToProcess"))
        pair = (str(ref.get("@refObjectId") or ""), str(ref.get("@version") or ""))
        if node.get("@multiplicationFactor") in (None, ""):
            missing.append(f"实例 {key} 缩放系数")
        if not key or not all(pair) or len(versions[pair]) != 1:
            missing.append(f"实例 {key or '?'} 引用或版本索引不唯一")
        else:
            entry = versions[pair][0]
            if pair not in snapshots:
                row = _read(root, entry.get("snapshot_path"))
                snapshots[pair] = row if (_snapshot_identity(row, *pair)
                                          and entry.get("snapshot_sha256") == dataset_snapshot_sha256(row)) else {}
            row = snapshots[pair]
            if not row:
                missing.append(f"实例 {key} 缺少同版本同内容过程快照")
            elif key == target and not _reference_quantity(row, entry, root)[0]:
                missing.append(f"参考实例 {key} 缺少基准交换、数量或单位依据")
        outputs = _rows(_obj(node.get("connections")).get("outputExchange"))
        targets = [str(entry.get("@id") or "?") for out in outputs for entry in _rows(out.get("downstreamProcess"))]
        count += len(targets)
        paths.append(f"#{key}→{pair[0]}@{pair[1]}，下游 {'、'.join(targets) or '无'}")
    evidence = (f"参考实例 {target or '未知'}，{len(nodes)} 个实例、{count} 条连接。"
                + "。".join(paths) + "。基准交换、单位及审核依据待核位置 " + "、".join(missing or ["无"]) + "。")
    if missing:
        return _record("gap", evidence, "按实例补取结构或关联版本审核证据，交 M03 至 M05 复核。")
    # review_model has already checked whether excluded nodes have evidence.
    # A disconnected, documented non-key node does not invalidate the graph.
    return _record("checked", evidence)


def program_checks(dataset_type: str, raw: dict, precheck: dict, case_root: Path,
                   findings: list[dict], *, core_complete: bool) -> dict[str, dict]:
    """Run after title clearance, source admission, review_model and coverage checks."""
    raw = _obj(raw)
    name = {"process": "processDataSet", "model": "lifeCycleModelDataSet"}.get(dataset_type, "")
    body = _obj(raw.get(name))
    from tiangong_audit.workflows.flow_reuse import flow_evidence_gaps

    fields = field_review({name: body})
    gaps = flow_evidence_gaps(case_root, raw)
    records = {
        "C08": _record("gap" if gaps else "checked",
                       f"逐栏展开 {len(fields['fields'])} 处，{fields['cue_count']} 处需对照字段用途复核。"
                       + "、".join(gaps),
                       "审核方补齐检索证据和逐流判断，不要求提交者修复取证失败。" if gaps else ""),
        "C02": _empty_check(raw, body, dataset_type, findings),
        "C05": _scope(case_root, dataset_type, core_complete, findings),
    }
    if dataset_type == "process":
        exchanges = _rows(_obj(body.get("exchanges")).get("exchange"))
        records["P01"], records["P33"] = _process_inputs(body, exchanges, case_root, precheck)
        records["P19"] = _flow_identities(exchanges, case_root, _obj(body.get("processInformation")))
        records["P22"] = _status_opinions(findings, case_root)
    elif dataset_type == "model":
        records["M01"] = _model_inputs(body, case_root, findings)
    return records
