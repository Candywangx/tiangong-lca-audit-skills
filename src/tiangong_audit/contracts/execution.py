"""Snapshot-derived checklists. Coverage proves that work was recorded, not its truth."""
from __future__ import annotations

from collections import Counter
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re

from .evidence_ref import EvidenceReferenceError, resolve_evidence_ref
from .rule_catalog import load_rule_catalog
from .fields import FIELD_RULE, FLOW_RULE, ROOTS, field_records


def _obj(value):
    return value if isinstance(value, dict) else {}


def _many(value):
    return value if isinstance(value, list) else ([] if value is None else [value])


def _field_texts(value):
    """Read localized strings without treating a language tag as field content."""
    if isinstance(value, dict):
        for key, child in value.items():
            if not key.startswith("@") and key not in ("lang", "language", "xml:lang"):
                yield from _field_texts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _field_texts(child)
    elif isinstance(value, str) and value.strip():
        yield value.strip().casefold()


def _explicit_process_triggers(raw: dict) -> set[str]:
    # The precheck engine imports the agent contract at startup. Share its
    # placeholder vocabulary at runtime without making import order significant.
    from tiangong_audit.rule_engine.engine import _is_placeholder_text

    modelling = _obj(_obj(raw.get("processDataSet")).get("modellingAndValidation"))
    method = _obj(modelling.get("LCIMethodAndAllocation"))
    treatment = _obj(modelling.get("dataSourcesTreatmentAndRepresentativeness"))
    triggered = set()
    if any(" ".join(text.split()) in ("partly terminated system", "部分终止系统")
           for text in _field_texts(method.get("typeOfDataSet"))):
        triggered.add("P04")
    cutoff = [section.get("dataCutOffAndCompletenessPrinciples") for section in (treatment, method)]
    if not any(not _is_placeholder_text(text) and not re.fullmatch(r"[-‐‑–—－…\s]+", text)
               for text in _field_texts(cutoff)):
        triggered.add("P08")
    return triggered


def _objects(raw: dict) -> dict[str, list[str]]:
    process = _obj(raw.get("processDataSet"))
    exchanges = _many(_obj(process.get("exchanges")).get("exchange"))
    ids = [f"exchange/{i}" for i in range(len(exchanges))]
    model = _obj(raw.get("lifeCycleModelDataSet"))
    info = _obj(model.get("lifeCycleModelInformation"))
    nodes = _many(_obj(_obj(info.get("technology")).get("processes")).get("processInstance"))
    instances = [f"instance/{i}" for i in range(len(nodes))]
    edges = []
    for i, node in enumerate(nodes):
        outputs = _many(_obj(_obj(node).get("connections")).get("outputExchange"))
        for j, output in enumerate(outputs):
            targets = _many(_obj(output).get("downstreamProcess"))
            edges.extend(f"edge/{i}/{j}/{k}" for k in range(max(1, len(targets))))
    # Position, not an internal label or UUID. Repeated instances and even
    # malformed/duplicate internal IDs still require independent records.
    return {"C07": (ids if process else instances) or ["dataset"],
            "P13": ids, "P17": ids, "P24": ids + ["dataset"] if ids else [],
            "M03": instances + edges, "M04": instances, "M05": instances}


def execution_plan(dataset_type: str, raw: dict, *, rules_dir: Path | None = None) -> dict:
    objects = _objects(raw)
    triggered = _explicit_process_triggers(raw) if dataset_type == "process" else set()
    layers = {}
    catalog = load_rule_catalog(dataset_type, rules_dir=rules_dir)
    if dataset_type in ROOTS and dataset_type not in {"process", "model"}:
        applicable = {FIELD_RULE, "common.fields.evidence"}
        if dataset_type == "flow":
            applicable.add(FLOW_RULE)
        catalog = {key: rule for key, rule in catalog.items() if key in applicable}
    if FIELD_RULE in catalog:
        if dataset_type not in ROOTS:
            return {}
        root = ROOTS[dataset_type][0]
        raw_body = {root: _obj(raw.get(root))}
        records = field_records(raw_body, specs=catalog[FIELD_RULE]["field_specs"])
        objects["C06"] = ["field" + r["path"] for r in records]
    for rule in catalog.values():
        card = rule.get("execution")
        if not card or card["mode"] == "program":
            continue
        layer = layers.setdefault(card["layer"], {"rows": []})
        code = card["code"]
        units = objects.get(code, ["dataset"])
        layer["rows"].append({
            "code": code, "rule_id": rule["id"], "mode": card["mode"],
            "screen": "triggered" if card["mode"] == "always" or code in triggered else "",
            "reason": "", "evidence_refs": [], "verdict": "",
            "objects": [{"id": key, "steps": ["pending"] * len(card["steps"]),
                         "fact": "", "judgment": "", "action": "", "evidence_refs": []}
                        for key in units],
        })
    for name, layer in layers.items():
        cards = [rule for rule in catalog.values()
                 if rule.get("execution", {}).get("layer") == name]
        layer["catalog_sha256"] = sha256(json.dumps(cards, sort_keys=True).encode()).hexdigest()
    return layers


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _has_skip_basis(action: str) -> bool:
    """Screen for a stated exception, not the truth of that explanation."""
    if re.search(r"无法(?:判断|确认|核实)|待(?:核|查)|漏审|(?:证据|资料|信息)不足|无(?:证据|资料|依据)"
                 r"|\b(?:unknown|pending|cannot judge|(?:no|missing|insufficient) (?:evidence|data))\b", action, re.I):
        return False
    text = re.sub(r"(?:第\s*)?[一二三123]\s*步|(?:步骤|step)\s*[一二三123]|[本该此](?:步骤|步|项)", "",
                  action, flags=re.I)
    marker = (r"不适用|无需|无须|不涉及|不需要|不存在|不含|未(?:声明|声称|采用|涉及|使用)|无|没有|因|理由|依据"
              r"|\b(?:not applicable|does not apply|no|not required|because|since|reason|n/?a)\b")
    if not re.search(marker, text, re.I):
        return False
    basis = re.sub(marker + r"|跳过|略过|豁免|skip(?:ped)?", "", text, flags=re.I)
    return any(ch.isalnum() for ch in basis)


def _index(rows, key, errors, label):
    result = {}
    if not isinstance(rows, list):
        errors.append(f"{label}: expected list")
        return result
    for item in rows:
        name = _obj(item).get(key)
        if not _text(name) or name in result:
            errors.append(f"{label}: missing or duplicate {key} {name!r}")
            continue
        result[name] = item
    return result


def review_execution(payload: dict, dataset_type: str, raw: dict, *, case_root: Path,
                     rules_dir: Path | None = None) -> dict:
    """Validate each layer separately. Only Tiangong coverage can restrict approval."""
    plan = execution_plan(dataset_type, raw, rules_dir=rules_dir)
    reviews = {r["rule_id"]: r for r in _many(payload.get("rule_reviews"))
               if _text(_obj(r).get("rule_id"))}
    records = _obj(payload.get("execution"))
    adverse = {r["rule_id"] for r in _many(payload.get("additional_findings"))
               if _text(_obj(r).get("rule_id")) and r.get("severity") in ("blocking", "advisory")}

    @lru_cache(maxsize=None)
    def resolves(ref):
        try:
            resolve_evidence_ref(ref, case_root=case_root)
        except EvidenceReferenceError:
            return False
        return True

    def valid_refs(refs):
        return isinstance(refs, list) and bool(refs) and all(_text(r) and resolves(r) for r in refs)

    results = {}
    for name, layer in plan.items():
        errors, pending, details = [], [], {}
        submitted = _obj(records.get(name))
        if submitted.get("catalog_sha256") != layer["catalog_sha256"]:
            errors.append(f"{name}: missing or stale rule catalog")
        rows = _index(submitted.get("rows"), "code", errors, name)
        for expect in layer["rows"]:
            code, rid = expect["code"], expect["rule_id"]
            row = rows.pop(code, {})
            before = len(errors)
            screen, verdict = row.get("screen"), row.get("verdict")
            detail = details[code] = {"rule_id": rid, "screen": screen, "verdict": verdict, "valid": False,
                                      "expected": [], "checked": [], "unresolved": [], "missing": []}
            if row.get("rule_id") != rid or row.get("mode") != expect["mode"]:
                errors.append(f"{code}: missing or mismatched rule")
            if name == "tiangong" and rid in adverse and verdict != "fail":
                errors.append(f"{code}: additional finding contradicts rule verdict")
            if expect["screen"] == "triggered" and screen != "triggered":
                errors.append(f"{code}: rule or snapshot requires triggered review")
            if (screen not in ("triggered", "not_triggered", "unknown")
                    or not _text(row.get("reason")) or not valid_refs(row.get("evidence_refs"))):
                errors.append(f"{code}: screening requires reason and evidence")
            if screen == "not_triggered":
                if row.get("objects") != [] or verdict or (name == "tiangong" and rid in reviews):
                    errors.append(f"{code}: untriggered rule cannot have a verdict or objects")
            else:
                if verdict not in ("pass", "fail", "cannot_judge", "not_applicable"):
                    errors.append(f"{code}: missing verdict")
                if verdict == "not_applicable" and code not in ("P10", "P28"):
                    errors.append(f"{code}: not_applicable disallowed")
                if screen == "unknown" and verdict != "cannot_judge":
                    errors.append(f"{code}: unknown trigger needs cannot_judge")
                if name == "tiangong" and reviews.get(rid, {}).get("verdict") != verdict:
                    errors.append(f"{code}: missing or inconsistent rule_reviews verdict")
                required = {item["id"]: item for item in expect["objects"]}
                detail["expected"] = list(required)
                if not required and verdict != "cannot_judge":
                    errors.append(f"{code}: no inventory, cannot establish coverage")
                actual = _index(row.get("objects"), "id", errors, code)
                outcomes = set()
                for key, template in required.items():
                    item = actual.pop(key, {})
                    steps = item.get("steps")
                    if (not isinstance(steps, list) or len(steps) != len(template["steps"])
                            or not all(v in ("pass", "fail", "cannot_judge", "skipped") for v in steps)
                            or not all(_text(item.get(k)) for k in ("fact", "judgment"))
                            or not valid_refs(item.get("evidence_refs"))
                            or (any(v != "pass" for v in steps) and not _text(item.get("action")))):
                        errors.append(f"{code}/{key}: incomplete steps, evidence or action")
                        detail["missing"].append(key)
                        continue
                    if set(steps) == {"skipped"} and code not in ("P10", "P28"):
                        errors.append(f"{code}/{key}: cannot skip the entire object")
                        detail["missing"].append(key)
                        continue
                    if set(steps) == {"pass", "skipped"} and not _has_skip_basis(item["action"]):
                        errors.append(f"{code}/{key}: explain in action why skipped steps do not apply")
                        detail["missing"].append(key)
                        continue
                    outcomes.update(steps)
                    detail["unresolved" if "cannot_judge" in steps else "checked"].append(key)
                if actual:
                    errors.append(f"{code}: unexpected objects {sorted(actual)}")
                expected_verdict = ("fail" if "fail" in outcomes else
                                    "cannot_judge" if "cannot_judge" in outcomes or not required else
                                    "not_applicable" if outcomes == {"skipped"} else "pass")
                if verdict != expected_verdict:
                    errors.append(f"{code}: steps require {expected_verdict}")
                if detail["unresolved"] or verdict == "cannot_judge":
                    pending.append(code)
            detail["valid"] = (len(errors) == before
                               and submitted.get("catalog_sha256") == layer["catalog_sha256"])
        if rows:
            errors.append(f"{name}: unexpected rules {sorted(rows)}")
        counts = Counter((d["verdict"] or d["screen"]) if d["valid"] else "missing"
                         for d in details.values())
        results[name] = {"catalog_sha256": layer["catalog_sha256"], "total": len(details),
                         "valid": not errors, "complete": not errors and not pending,
                         "counts": dict(counts), "errors": errors, "unresolved": pending, "rules": details}
    return results
