"""Read-only flow discovery. A search hit is never an equivalence decision."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal, DecimalException
import hashlib
import json
from pathlib import Path
import re
import unicodedata
from typing import Any, Iterable

from tiangong_audit.contracts.fields import (
    FLOW_RULE, _classification_values, _placeholder, as_dict, conflicting_net_heat, digest,
    field_review, heat_basis, items, number, scalar, texts,
)
from tiangong_audit.normalizer.projected import _flow_binding
from .linked_flows import LinkedFlowResolver, _get, _payload, _ref_identity, exchange_flow_refs

FLOW_REVIEW_PATH = "precheck/flow-reuse.json"
DECISIONS_PATH = "agent-review/flow-decisions.json"
PICKER_STATES = {100: "open", 200: "commercial"}
FLOW_ROLES = frozenset({"Elementary flow", "Product flow", "Waste flow"})
_ID = r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}"
_CITED_FLOW = re.compile(
    r"(?:原始流|来源流|原流|已有流|原平台流|(?:source|original|upstream|existing|same physical)\s*flow(?:\s+as)?"
    r"|sourceUUID|upstreamUUID)(?:\s*(?:标识符?|编号|UUID|ID))?[\s\"'：:＝=]*(" + _ID + r")(?![a-f0-9])",
    re.I,
)


def _term(name: str) -> str:
    normalized = unicodedata.normalize("NFKC", name).casefold()
    return re.sub(r"\s+", "", normalized).strip(" ,;。")


def _usable(s: str) -> bool:
    return bool(s) and not _placeholder(s, "base") and s not in {
        "na/", "notspecified", "notreported", "notknown", "notavailable", "idon'tknow", "idonotknow",
    }


def _names(base: Any, synonyms: Any) -> tuple[set[str], set[str]]:
    names = {_term(s) for s in texts(base)}
    # Semicolons are the ILCD separator. Keep locants such as 1,2- intact.
    aliases = {_term(s) for line in texts(synonyms)
               for s in re.split(r"[;；、\n]|(?<!\d)[,，]|[,，](?!\s*\d)", line)}
    return {n for n in names if _usable(n)}, {n for n in aliases if _usable(n)}


def _stems(names: set[str]) -> set[str]:
    """Only use broader terms for discovery, never to replace a chemical identifier."""
    result = set()
    for name in names:
        stem = re.split(r"[(、;]|(?<!\d),|,(?!\d)", name, maxsplit=1)[0]
        if stem != name and (len(stem) >= 4 or re.search("[一-鿿]", stem)):
            result.add(stem)
        # A workshop, equipment tag or a usage suffix often masks the commodity.
        if re.fullmatch(r"电|电能|.*(?:用电量?|耗电量?|电力)|electricity(?:use|consumption)?", stem):
            result.update(("电力", "电能", "electricity"))
        if re.fullmatch(r".*(?:用热量?|热量|热能)|heat", stem):
            result.update(("热能", "热量", "heat"))
    return result - names


def _cas(value: Any) -> str:
    """Use unpadded first blocks for lookup only. Keep the supplied ID in evidence."""
    s = scalar(value)
    if not re.fullmatch(r"[0-9]{2,7}-[0-9]{2}-[0-9]", s):
        return ""
    unpadded = s.lstrip("0")
    return unpadded if len(unpadded.split("-", 1)[0]) >= 2 else s


class FlowLibrary:
    """One lazy index per batch. Materialize the small searchable columns only."""

    def __init__(self, rows: Iterable[dict], *, as_of: str | None = None,
                 excluded_keys: Iterable[tuple[str, str]] = ()):
        self._rows = rows
        self._excluded = frozenset(excluded_keys)
        self._index: dict[str, list[int]] = defaultdict(list)
        self._records: list[tuple] = []
        self._status = "pending"
        self.meta: dict = {"as_of": as_of or datetime.now(timezone.utc).isoformat()}

    def _load(self) -> None:
        if self._status != "pending":
            return
        counts = Counter()
        seen = set()
        checksum = hashlib.sha256()
        try:
            for row in self._rows:
                key = (scalar(row.get("id")), scalar(row.get("version")))
                state = row.get("state_code")
                if not all(key) or key in seen or state not in PICKER_STATES:
                    raise ValueError("Duplicate or invalid catalog identity")
                seen.add(key)
                if key in self._excluded:
                    counts["excluded"] += 1
                    continue
                base, aliases = _names(row.get("base"), row.get("synonyms"))
                cas = _cas(row.get("cas"))
                if not base and not aliases and not cas:
                    counts["unnamed"] += 1
                checksum.update(digest(row).encode())
                position = len(self._records)
                counts[PICKER_STATES[state]] += 1
                self._records.append((*key, state, tuple(texts(row.get("base"))), row.get("flow_type")))
                self._index["id:" + key[0]].append(position)
                for term in base:
                    self._index["base:" + term].append(position)
                for term in aliases:
                    self._index["alias:" + term].append(position)
                for term in _stems(base):
                    self._index["broader:" + term].append(position)
                if cas:
                    self._index["cas:" + cas].append(position)
            self._status = "complete" if counts["open"] and not counts["unnamed"] else "incomplete"
        except Exception as error:  # A partial page stream is not a negative result.
            self._status = "failed"
            self.meta["error_type"] = type(error).__name__
        self.meta.update(counts=dict(counts), sha256=checksum.hexdigest(), status=self._status)

    def search(self, flow: dict, key: tuple[str, str], *, extra_terms: Iterable[str] = ()) -> dict:
        data = as_dict(_get(flow, "flowInformation", "dataSetInformation"))
        base, aliases = _names(_get(data, "name", "baseName"), data.get("common:synonyms", data.get("synonyms")))
        extra = {_term(t) for t in extra_terms if _usable(_term(t))}
        cas = _cas(data.get("CASNumber"))
        publication = as_dict(_get(flow, "administrativeInformation", "publicationAndOwnership"))
        predecessors = [_ref_identity(r) for r in items(publication.get(
            "common:referenceToPrecedingDataSetVersion", publication.get("referenceToPrecedingDataSetVersion")
        ))]
        # Only treat an explicitly labelled flow UUID as a lead. General comments
        # can also contain property, unit, source and contact identifiers.
        notes = texts(data.get("common:generalComment", data.get("generalComment")))
        notes += texts(_get(flow, "flowInformation", "technology", "technologicalApplicability"))
        cited = {uid.lower() for note in notes for uid in _CITED_FLOW.findall(note)}
        cited.update(t for t in extra if re.fullmatch(_ID, t))
        cited.discard(key[0].lower())
        terms = {"base": sorted(base), "aliases": sorted(aliases), "cas": cas,
                 "broader": sorted((_stems(base) | extra) - cited), "cited_ids": sorted(cited)}
        if not any(terms.values()) and not any(all(pair) for pair in predecessors):
            return {"status": "unsearchable", "terms": terms, "candidates": []}
        self._load()
        if self._status != "complete":
            return {"status": self._status, "catalog": self.meta, "terms": terms, "candidates": []}
        matches: dict[int, set[str]] = defaultdict(set)
        for field, tokens in terms.items():
            if field == "cited_ids":
                for uid in tokens:
                    for pos in self._index.get("id:" + uid, []):
                        matches[pos].add("cited_flow_id")
                continue
            for token in ([cas] if field == "cas" and cas else tokens):
                columns = ("cas",) if field == "cas" else ("base", "alias", "broader")
                if field == "broader" and _cas(token):
                    columns = ("cas",)
                    token = _cas(token)
                for column in columns:
                    for pos in self._index.get(f"{column}:{token}", []):
                        matches[pos].add(f"{field}/{column}:{token}")
        for pos in self._index.get("id:" + key[0], []):
            matches[pos].add("same_id")
        for uid, version in predecessors:
            for pos in self._index.get("id:" + uid, []):
                if self._records[pos][1] == version:
                    matches[pos].add("declared_predecessor")
        candidates = []
        for pos, reasons in matches.items():
            uuid, version, state, names, role = self._records[pos]
            if (uuid, version) == key:
                continue
            candidates.append({"id": uuid, "version": version, "scope": PICKER_STATES[state],
                               "names": list(names), "matched_by": sorted(reasons), "catalog_type": role,
                               "same_uuid": uuid == key[0]})
        candidates.sort(key=lambda row: (row["scope"] != "open", not row["same_uuid"],
                                        not {"cited_flow_id", "declared_predecessor"}.intersection(row["matched_by"]),
                                        not any(m.startswith(("base/base:", "cas/")) for m in row["matched_by"]),
                                        -len(row["matched_by"]), row["id"], row["version"]))
        return {"status": "complete", "catalog": self.meta, "terms": terms, "candidates": candidates,
                "declared_predecessors": [list(pair) for pair in predecessors]}


def flow_profile(entry: dict, key: tuple[str, str]) -> dict:
    """Expose verified version facts side by side. Do not silently convert units."""
    flow = as_dict(entry.get("flow_dataset"))
    binding = _flow_binding({"@refObjectId": key[0], "@version": key[1]}, flow)
    if entry.get("status") != "fetched" or binding["status"] != "matched":
        return {"status": "unverified", "binding": binding["status"]}
    info = as_dict(flow.get("flowInformation"))
    data = as_dict(info.get("dataSetInformation"))
    ptr = scalar(_get(info, "quantitativeReference", "referenceToReferenceFlowProperty"))
    props = items(_get(flow, "flowProperties", "flowProperty"))
    rows = [row for row in props if isinstance(row, dict)
            and ptr and scalar(row.get("@dataSetInternalID", row.get("dataSetInternalID"))) == ptr]
    prop = rows[0] if len(rows) == 1 else {}
    ref = as_dict(prop.get("referenceToFlowPropertyDataSet"))
    return {
        "status": "verified", "path": entry["path"], "state_code": entry.get("state_code"),
        "snapshot_sha256": entry.get("snapshot_sha256"),
        "name": data.get("name"), "type": _get(flow, "modellingAndValidation", "LCIMethod", "typeOfDataSet"),
        "classification": data.get("classificationInformation"), "cas": data.get("CASNumber"),
        "formula": data.get("sumFormula"), "location": _get(info, "geography", "locationOfSupply"),
        "use": _get(info, "technology", "technologicalApplicability"),
        "description": data.get("common:generalComment", data.get("generalComment")),
        "property": list(_ref_identity(ref)), "property_name": texts(ref.get("common:shortDescription", ref.get("shortDescription"))),
        "factor": prop.get("meanValue"), "unit": entry.get("reference_unit"),
        "unit_status": entry.get("unit_status"),
        "other_properties": entry.get("other_properties", []),
    }


def comparison(a: dict, b: dict) -> dict:
    """Separate known differences from missing evidence and mere text equality."""
    result = {}
    for field in ("type", "classification", "cas", "formula", "location", "use", "property", "factor", "unit",
                  "other_properties"):
        left, right = a.get(field), b.get(field)
        if field == "factor":
            left, right = number(left), number(right)
        if field == "property" and not (left and right and all(left) and all(right)):
            result[field] = "unknown"
        elif left in (None, "", [], {}) or right in (None, "", [], {}):
            result[field] = "unknown"
        else:
            result[field] = "same_value" if left == right else "different"
    left_codes, right_codes = (_classification_values(p.get("classification")) for p in (a, b))
    result["classification_codes"] = (
        "unknown" if not left_codes or not right_codes or not all(left_codes + right_codes)
        else ("same_value" if left_codes == right_codes else "different")
    )
    for field in ("baseName", "treatmentStandardsRoutes", "mixAndLocationTypes", "flowProperties"):
        left, right = (set(texts(as_dict(p.get("name")).get(field))) for p in (a, b))
        result[field] = "unknown" if not left or not right else ("same_value" if left == right else "different")
    return result


def _formula(value: Any) -> str:
    # Keep letter case: Co and CO identify different substances.
    raw = scalar(value)
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", raw)) if _usable(_term(raw)) else ""


def _conversion_conflict(profile: dict, flow: dict) -> bool:
    """Do not silently adopt a different stated energy for a kilogram of fuel."""
    if profile.get("unit") != "kg":
        return False
    props = items(_get(flow, "flowProperties", "flowProperty"))
    for item in profile.get("other_properties", []):
        if item.get("reference_unit") != "MJ":
            continue
        factor = number(item.get("factor"))
        if factor is None:
            return True
        row = as_dict(props[item["index"]])
        if conflicting_net_heat(as_dict(flow.get("flowInformation")), row, factor) is not None:
            return True
    return False


def role_conflict(profile: dict, candidate: dict) -> bool:
    """Keep unlike roles visible for review without proposing automatic substitution."""
    a, b = profile.get("type"), candidate.get("catalog_type")
    return a in FLOW_ROLES and b in FLOW_ROLES and a != b


def review_flow(entry: dict, key: tuple[str, str], library: FlowLibrary,
                candidates: LinkedFlowResolver, *, extra_terms: Iterable[str] = (),
                detail_limit: int | None = None) -> dict:
    profile = flow_profile(entry, key)
    record = {"id": key[0], "version": key[1], "profile": profile, "status": "unverified"}
    if profile["status"] != "verified":
        return record
    if entry.get("state_code") in PICKER_STATES:
        record.update(status="published")
        return record
    # Inspect the unmodified platform payload, not the copy enriched with a unit.
    snapshot = json.loads((candidates.case_root / entry["path"]).read_text(encoding="utf-8"))
    row = snapshot["flow"]
    if ((row.get("id"), row.get("version")) != key
            or digest(snapshot) != profile["snapshot_sha256"]):
        return record
    fields = field_review(row)
    search = library.search(entry["flow_dataset"], key, extra_terms=extra_terms)
    record.update(fields=fields, search=search, status=search["status"] if entry.get("state_code") is not None
                  else "unknown_publication")
    to_read = [(c["id"], c["version"]) for c in search["candidates"]
               if c["scope"] == "open" and not role_conflict(profile, c)]
    prefetch = getattr(candidates.dataset_api, "prefetch_open_flows", None)
    if prefetch and len(to_read) > 1:
        prefetch(to_read[:detail_limit])
    detail_count = 0
    for candidate in search["candidates"]:
        if candidate["scope"] == "commercial":
            candidate["status"] = "access_unconfirmed"
            continue
        if role_conflict(profile, candidate):
            candidate["status"] = "different_role"
            continue
        if detail_limit is not None and detail_count >= detail_limit:
            candidate["status"] = "not_read"
            record["status"] = "incomplete"
            continue
        identity = (candidate["id"], candidate["version"])
        detail = candidates.resolve_one(*identity)
        other = flow_profile(detail, identity)
        detail_count += 1
        if (other.get("state_code") != 100 or other["status"] != "verified"
                or (candidate.get("catalog_type") and candidate["catalog_type"] != other.get("type"))):
            candidate["status"] = "unverified"
            record["status"] = "incomplete"
            continue
        candidate["status"] = "read"
        candidate["profile"] = other
        candidate["comparison"] = comparison(profile, other)
    return record


_RATIO = re.compile(
    r"(?<![0-9A-Za-z.,+-])([+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)"
    r"\s*(kg|MJ)\s*/\s*(m[23]|kg)(?![0-9A-Za-z])"
)
_UNSIGNED = r"(?<![\d.,+\-–~≈<>])((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
_TOTAL_MJ = re.compile(
    _UNSIGNED + r"\s*MJ"
    r"(?![A-Za-z0-9]|\s*(?:[/·*÷×]|per\b|每|[-–~]))"
)
_ENERGY_UNITS = re.compile(r"(?<![a-zA-Z])(?:[kMGT]?J|kWh)(?![a-zA-Z])")


def _within_precision(calculated: Decimal, declared: Decimal) -> bool:
    precision = Decimal(1).scaleb(declared.as_tuple().exponent)
    return abs(calculated - declared) <= precision / 2


def _energy_totals(row: dict, profile: dict) -> list[dict]:
    """Compare one stated MJ total to a resolved amount on the same heating basis."""
    quantity = number(row.get("resultingAmount"))
    unit = profile["unit"]
    if quantity is None or quantity <= 0 or unit not in ("kg", "m3"):
        return []
    totals = {}
    for comment in texts(row.get("generalComment")):
        text = unicodedata.normalize("NFKC", comment)
        basis = heat_basis(text)
        if (not basis or len(_ENERGY_UNITS.findall(text)) != 1
                or re.search(r"[ns]m3|标[况方]|标准(?:状态|立方)|\bstandard\b", text, re.I)):
            continue
        match = _TOTAL_MJ.search(text)
        # Require an explicit amount on the current exchange, not a different batch or a unit denominator.
        amounts = re.findall(_UNSIGNED + rf"\s*{unit}(?![a-zA-Z\d])", text)
        if not match or len(amounts) != 1:
            continue
        stated = number(amounts[0].replace(",", ""))
        declared = number(match[1].replace(",", ""))
        if declared is None or declared <= 0 or stated is None or stated <= 0:
            continue
        props = [p for p in profile["other_properties"] if p.get("unit_status") == "resolved"
                 and p.get("reference_unit") == "MJ"
                 and heat_basis(" ".join(p.get("property_name", []))) == basis]
        if len(props) != 1:
            continue
        prop = props[0]
        factor = number(prop.get("factor"))
        if factor is None or factor <= 0:
            continue
        try:
            if not _within_precision(quantity, stated):
                continue
            calculated = quantity * factor
            matches = _within_precision(calculated, declared)
        except DecimalException:
            continue
        totals[(prop["index"], declared)] = {
            "kind": "energy_total", "property_index": prop["index"], "basis": basis,
            "amount": str(quantity), "unit": unit, "factor": prop["factor"],
            "declared_mj": str(declared), "calculated_mj": str(calculated),
            "comparison": "within_rounding" if matches else "different",
        }
    return list(totals.values())


def exchange_conversion_checks(raw: dict, records: list[dict]) -> list[dict]:
    """P20 leads only. Keep conditions such as standard vs actual volume for human review."""
    exchanges = _get(raw.get("processDataSet", raw), "exchanges", "exchange")
    profiles = {(r["id"], r["version"]): (i, r["profile"]) for i, r in enumerate(records)}
    checks = []
    for position, exchange in enumerate(items(exchanges)):
        row = as_dict(exchange)
        key = _ref_identity(row.get("referenceToFlowDataSet"))
        if not all(key) or key not in profiles:
            continue
        index, profile = profiles[key]
        if (profile.get("status") != "verified" or profile.get("unit_status") != "resolved"
                or number(profile.get("factor")) != 1 or not profile.get("other_properties")):
            continue
        pointer = "/processDataSet/exchanges/exchange"
        if isinstance(exchanges, list):
            pointer += f"/{position}"
        source = {"exchange": pointer, "internal_id": scalar(row.get("@dataSetInternalID")), "flow_index": index}
        checks.extend({**source, **item} for item in _energy_totals(row, profile))
        seen = set()
        clauses = (clause for comment in texts(row.get("generalComment"))
                   for clause in re.split(r"[。;、\n]|(?<!\d),|,(?!\d)", unicodedata.normalize("NFKC", comment)))
        for clause in clauses:
            for value, numerator, denominator in _RATIO.findall(clause):
                if numerator == denominator or denominator != profile["unit"]:
                    continue
                for prop in profile["other_properties"]:
                    if (prop["unit_status"] != "resolved" or prop["reference_unit"] != numerator
                            or number(prop["factor"]) is None or (value, prop["index"]) in seen):
                        continue
                    # A shared unit cannot identify HHV vs LHV or total vs constituent mass.
                    basis = heat_basis(" ".join(prop["property_name"]))
                    if numerator == "MJ" and (not basis or basis != heat_basis(clause)):
                        continue
                    if numerator == "kg" and not any(
                            v.casefold() in ("质量", "mass") for v in prop["property_name"]):
                        continue
                    seen.add((value, prop["index"]))
                    checks.append({
                        **source, "property_index": prop["index"],
                        "unit": f"{numerator}/{denominator}", "declared": value, "factor": prop["factor"],
                        "comparison": "same_value" if number(value) == number(prop["factor"]) else "different",
                    })
    return checks


_ID_IN_ADVICE = re.compile(
    r"(参考流|基准流|流属性|单位组|reference flow|flow property|unit group)"
    r"\s*(?:ID|UUID|编号)?[\s:：=]*(" + _ID + r"|[a-f0-9]{8})(?![a-f0-9-])", re.I
)


def _advice_checks(raw: dict, resolver: LinkedFlowResolver, records: list[dict]) -> list[dict]:
    """P20. Only compare a named reference flow's advice with its own resolved chain."""
    body = raw.get("processDataSet", raw)
    advice = texts(_get(body, "modellingAndValidation", "dataSourcesTreatmentAndRepresentativeness",
                        "useAdviceForDataSet"))
    refs = items(_get(body, "processInformation", "quantitativeReference", "referenceToReferenceFlow"))
    if not advice or len(refs) != 1 or not scalar(refs[0]):
        return []
    rows = [as_dict(e) for e in items(_get(body, "exchanges", "exchange"))
            if scalar(as_dict(e).get("@dataSetInternalID", as_dict(e).get("dataSetInternalID"))) == scalar(refs[0])]
    if len(rows) != 1:
        return []
    key = _ref_identity(rows[0].get("referenceToFlowDataSet"))
    resolved = resolver.lookup.get(key, {})
    if resolved.get("unit_status") != "resolved":
        return []
    flow = resolved["flow_dataset"]
    pointer = scalar(_get(flow, "flowInformation", "quantitativeReference", "referenceToReferenceFlowProperty"))
    props = [p for p in items(_get(flow, "flowProperties", "flowProperty")) if isinstance(p, dict)
             and pointer and scalar(p.get("@dataSetInternalID", p.get("dataSetInternalID"))) == pointer]
    if len(props) != 1:
        return []
    expected = {"property": _ref_identity(props[0].get("referenceToFlowPropertyDataSet")),
                "unit_group": _ref_identity(props[0].get("referenceToUnitGroupDataSet"))}
    if not all(all(v) for v in expected.values()):
        return []
    checks = []
    for index, record in enumerate(records):
        if (record["id"], record["version"]) != key or record["profile"]["status"] != "verified":
            continue
        for text in advice:
            tags = _ID_IN_ADVICE.findall(text.casefold())
            names = [value for label, value in tags if label in {"参考流", "基准流", "reference flow"}]
            if len(names) != 1 or not key[0].casefold().startswith(names[0]):
                continue
            for label, value in tags:
                part = ("property" if label in {"流属性", "flow property"} else
                        "unit_group" if label in {"单位组", "unit group"} else "")
                if part and not expected[part][0].casefold().startswith(value):
                    check = {"flow_index": index, "internal_id": scalar(refs[0]), "part": part,
                             "cited": value, "resolved": list(expected[part]), "unit": resolved["reference_unit"]}
                    if check not in checks:
                        checks.append(check)
    return checks


def write_flow_reviews(resolver: LinkedFlowResolver, raw: dict, *,
                       library: FlowLibrary | None = None,
                       extra_terms: dict[tuple[str, str], list[str]] | None = None) -> dict:
    """Freeze evidence separately from the authored assessment and linked-flow index."""
    root = resolver.case_root
    if library is None:
        library = FlowLibrary(resolver.dataset_api.published_flow_names())
    candidate_resolver = LinkedFlowResolver(resolver.dataset_api, case_root=root, root=resolver.root)
    records = [review_flow(entry, key, library, candidate_resolver,
                           extra_terms=(extra_terms or {}).get(key, ()))
               for key, entry in sorted(resolver.lookup.items())]
    result = {"rule_id": FLOW_RULE, "dataset_sha256": digest(raw), "flows": records}
    if checks := exchange_conversion_checks(raw, records):
        result["exchange_conversion_checks"] = checks
    if advice := _advice_checks(raw, resolver, records):
        result["reference_advice_checks"] = advice
    path = root / FLOW_REVIEW_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    template = {"evidence_sha256": digest(result), "decisions": [
        {"id": row["id"], "version": row["version"], "decision": "", "basis": "",
         "selected": None, "evidence_refs": [],
         "fields": {f["path"]: "" for f in row.get("fields", {}).get("fields", [])}}
        for row in records if row["status"] != "published"
    ]}
    target = root / DECISIONS_PATH.replace(".json", ".template.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(template, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"flow_count": len(records), "review_count": len(template["decisions"]),
            "statuses": dict(Counter(r["status"] for r in records))}


def _read(root: Path, name: str) -> dict:
    from tiangong_audit.contracts.evidence_ref import resolve_evidence_ref

    location = resolve_evidence_ref(name, case_root=root)
    if any(part is not None for part in (location.pointer, location.page, location.block)):
        raise ValueError("Expected a case-local snapshot")
    return as_dict(json.loads(location.path.read_text(encoding="utf-8")))


def _verified_profile(root: Path, profile: dict, key: tuple[str, str]) -> dict:
    evidence = _read(root, profile["path"])
    row = evidence["flow"]
    if (digest(evidence) != profile["snapshot_sha256"] or (row["id"], row["version"]) != key
            or row.get("state_code") != profile.get("state_code")):
        raise ValueError("Flow snapshot mismatch")
    flow = _payload(row, "flowDataSet")
    binding = _flow_binding({"@refObjectId": key[0], "@version": key[1]}, as_dict(flow))
    if not flow or binding["status"] != "matched":
        raise ValueError("Flow content is not bound to this identity")
    extra = evidence.get("other_properties", [])
    expected = flow_profile({
        "status": "fetched", "flow_dataset": flow, "state_code": row["state_code"], "path": profile["path"],
        "snapshot_sha256": digest(evidence), "reference_unit": profile.get("unit"),
        "unit_status": profile.get("unit_status"),
        "other_properties": [item["profile"] for item in extra],
    }, key)
    if expected != profile:
        raise ValueError("Changed flow profile")
    if profile["unit_status"] == "resolved" or extra:
        from copy import deepcopy
        from types import SimpleNamespace

        def rows(name: str) -> dict:
            return {(item["id"], item["version"]): item for record in [evidence, *extra]
                    if isinstance(item := record.get(name), dict)}

        props, units = rows("flow_property"), rows("unit_group")
        frozen = SimpleNamespace(get_flow_property=lambda *k: props.get(k),
                                 get_unit_group=lambda *k: units.get(k))
        resolver = LinkedFlowResolver(frozen, case_root=root, root=root)
        if profile["unit_status"] == "resolved":
            restored = resolver._attach_reference_unit(deepcopy(flow))
            if restored.get("reference_unit") != profile["unit"] or restored["unit_status"] != "resolved":
                raise ValueError("Unverified unit chain")
        if [e["profile"] for e in resolver.other_property_units(flow)] != profile["other_properties"]:
            raise ValueError("Unverified additional property")
    return flow


def _assessed(value: Any) -> bool:
    return (isinstance(value, str) and _usable(_term(value)) and _term(value) not in {
        "pending", "cannot_judge", "待核", "待定", "待补", "未核", "待填写", "待填", "todo",
    })


def _check_decision(row: dict, decision: dict, root: Path, key: tuple[str, str], position: int) -> None:
    """Verify evidence admission, not the truth of the reviewer's semantic judgment."""
    from tiangong_audit.contracts.evidence_ref import resolve_evidence_ref

    flow = _verified_profile(root, row["profile"], key)
    search = row["search"]
    if (row["status"] != "complete" or search["status"] != "complete"
            or search["catalog"]["status"] != "complete" or not search["catalog"]["counts"]["open"]
            or not (any(search["terms"].values()) or any(all(p) for p in search.get("declared_predecessors", [])))
            or not _assessed(decision.get("basis"))):
        raise ValueError("Unresolved flow search or creation rationale")
    refs = decision["evidence_refs"]
    if not isinstance(refs, list) or not refs:
        raise ValueError("Missing flow evidence")
    for ref in refs:
        resolve_evidence_ref(ref, case_root=root)
    row_ref = f"{FLOW_REVIEW_PATH}#/flows/{position}"
    if not any(ref == row_ref or ref.startswith(row_ref + "/search") for ref in refs):
        raise ValueError("Cite the search for this specific flow and version")
    expected = field_review({"flowDataSet": flow})
    if expected != row["fields"] or set(decision["fields"]) != {r["path"] for r in expected["fields"]}:
        raise ValueError("Unreviewed or stale flow fields")
    if not all(_assessed(v) for v in decision["fields"].values()):
        raise ValueError("Missing flow field assessments")
    available = {}
    seen = set()
    for c in search["candidates"]:
        other = (c["id"], c["version"])
        if other == key or other in seen:
            raise ValueError("Self or duplicate candidate")
        seen.add(other)
        if c["scope"] == "commercial" and c["status"] == "access_unconfirmed":
            continue
        if c["scope"] == "open" and c["status"] == "different_role" and role_conflict(row["profile"], c):
            continue
        if c["scope"] != "open" or c["status"] != "read" or c["profile"]["state_code"] != 100:
            raise ValueError("Candidate still unverified")
        other_flow = _verified_profile(root, c["profile"], other)
        if comparison(row["profile"], c["profile"]) != c["comparison"]:
            raise ValueError("Changed candidate comparison")
        available[other] = c, other_flow
    selected = decision.get("selected")
    if decision["decision"] == "recommend_reuse":
        target, target_flow = available[(selected["id"], selected["version"])]
        formulas = [_formula(p.get("formula")) for p in (row["profile"], target["profile"])]
        if all(formulas) and formulas[0] != formulas[1]:
            raise ValueError("Different molecular formulas need separate review")
        if _conversion_conflict(row["profile"], flow) or _conversion_conflict(target["profile"], target_flow):
            raise ValueError("Conflicting net heating values need separate review")
        for profile in (row["profile"], target["profile"]):
            codes = _classification_values(profile.get("classification"))
            if (profile.get("unit_status") != "resolved" or not profile.get("unit")
                    or number(profile.get("factor")) != 1 or not codes or not all(codes)
                    or any(p.get("unit_status") != "resolved" or number(p.get("factor")) is None
                           for p in profile.get("other_properties", []))
                    or not all(profile.get("property", [])) or not texts(as_dict(profile.get("name")).get("baseName"))):
                raise ValueError("Incomplete property, unit or classification evidence")
        for current in row["profile"].get("other_properties", []):
            matches = [p for p in target["profile"].get("other_properties", [])
                       if p["property"][0] == current["property"][0]]
            if len(matches) != 1:
                raise ValueError("Missing or ambiguous replacement for an additional property")
            other = matches[0]
            if (current["property"] != other["property"]
                    or current.get("reference_unit") != other.get("reference_unit")
                    or number(current["factor"]) != number(other["factor"])):
                raise ValueError("Different conversion factors require separate review")
        if (row["profile"].get("type") not in FLOW_ROLES or row["profile"]["type"] != target["profile"].get("type")
                or row["profile"]["property"] != target["profile"]["property"]
                or row["profile"]["unit"] != target["profile"]["unit"]
                or target["comparison"]["cas"] == "different"
                or (row["profile"]["type"] == "Elementary flow"
                    and _classification_values(row["profile"]["classification"]) !=
                    _classification_values(target["profile"]["classification"]))):
            raise ValueError("Different role or basis needs separate review")
    elif decision["decision"] not in ("retain_new", "no_match") or selected is not None:
        raise ValueError("Unresolved reuse decision")
    elif decision["decision"] == "no_match" and seen:
        raise ValueError("Explain why the visible candidates do not fit")
    elif decision["decision"] == "retain_new" and not seen:
        raise ValueError("Record an empty search as a scoped no_match")


def _expected_keys(root: Path, raw: dict) -> set[tuple[str, str]]:
    if "flowDataSet" in raw:
        flow = raw["flowDataSet"]
        info = _get(flow, "flowInformation", "dataSetInformation") or {}
        pub = _get(flow, "administrativeInformation", "publicationAndOwnership") or {}
        return {(scalar(info.get("common:UUID") or info.get("UUID") or info.get("@UUID")),
                 scalar(pub.get("common:dataSetVersion") or pub.get("dataSetVersion")))}
    if "lifeCycleModelDataSet" not in raw:
        return set(exchange_flow_refs(raw, include_embedded=True))
    from .intake import _resolve_model_process_refs, _safe_filename
    from .title_duplicate import dataset_payload

    result = set()
    for ref in _resolve_model_process_refs(raw):
        identity = ref["process_id"], ref["version"]
        filename = "_".join(_safe_filename(value) for value in identity)
        row = _read(root, f"snapshots/linked-processes/{filename}.json")
        if (row.get("id"), row.get("version")) != identity:
            raise ValueError("Linked process identity mismatch")
        result.update(exchange_flow_refs(dataset_payload(row), include_embedded=True))
    return result


def flow_evidence_gaps(root: Path, raw: dict, *, recommended: bool | None = None) -> list[str]:
    """Recheck identities and authored coverage against the exact intake snapshots."""
    from .linked_flows import LINKED_FLOWS_RELATIVE_PATH

    try:
        platform = (root / "snapshots/review-task.json").exists()
        if not (root / LINKED_FLOWS_RELATIVE_PATH).exists():
            return ["缺少本轮关联流索引"] if platform or recommended or "flowDataSet" in raw else []
        linked = _read(root, LINKED_FLOWS_RELATIVE_PATH)["flows"]
        indexed = {(r["flow_uuid"], r["flow_version"]) for r in linked}
        if (len(indexed) != len(linked)
                or ((platform or "flowDataSet" in raw) and indexed != _expected_keys(root, raw))):
            return ["关联流索引与原始引用范围不符"]
        pending = {}
        for entry in linked:
            if entry["status"] != "fetched":
                if platform or "flowDataSet" in raw:
                    return ["有引用未读到指定版本，无法核实其是否为新流"]
                continue
            snapshot = _read(root, entry["path"])
            row = snapshot["flow"]
            key = (entry["flow_uuid"], entry["flow_version"])
            if ((row.get("id"), row.get("version")) != key
                    or (platform and (digest(snapshot) != entry.get("snapshot_sha256")
                         or row.get("state_code") is None or row["state_code"] != entry.get("state_code")))):
                return ["流快照、版本或发布状态未核清"]
            if "flowDataSet" in raw and _payload(row, "flowDataSet") != raw["flowDataSet"]:
                return ["本次提交与关联流内容不一致"]
            if row.get("state_code") in PICKER_STATES:
                continue
            if "flowDataSet" in raw and row.get("state_code") is None:
                return ["本次流的发布状态未核实"]
            if "state_code" not in row and not platform:
                continue  # Offline materials: C07 still requires a documented screen.
            pending[key] = entry["path"]
        if not pending:
            return ["未核实可替换的新流"] if recommended else []
        review = _read(root, FLOW_REVIEW_PATH)
        if review["dataset_sha256"] != digest(raw):
            return ["流检索对应的数据集已改变"]
        rows = {(r["id"], r["version"]): (i, r) for i, r in enumerate(review["flows"])
                if r["status"] != "published"}
        if not (root / DECISIONS_PATH).is_file():
            return [f"{len(pending)} 条流尚未逐栏核实及说明复用或新建依据"]
        answers = _read(root, DECISIONS_PATH)
        decisions = {(d["id"], d["version"]): d for d in answers["decisions"]}
        if (answers["evidence_sha256"] != digest(review) or len(decisions) != len(answers["decisions"])
                or len(review["flows"]) != len(indexed)
                or {(r["id"], r["version"]) for r in review["flows"]} != indexed
                or decisions.keys() != pending.keys() or rows.keys() != pending.keys()):
            return ["流版本、检索证据或逐流复核范围不一致"]
        if recommended is not None and recommended != any(
                d.get("decision") == "recommend_reuse" for d in decisions.values()):
            return ["C07 的复用建议与逐流决定不一致"]
        errors = []
        for key, path in pending.items():
            try:
                position, record = rows[key]
                if record["profile"]["path"] != path:
                    raise ValueError("Snapshot path mismatch")
                _check_decision(record, decisions[key], root, key, position)
            except (KeyError, IndexError, TypeError, AttributeError, ValueError, OSError):
                errors.append(f"{key[0]}@{key[1]} 的检索、候选、单位或逐栏复核证据未核清")
        return errors
    except (KeyError, ValueError, TypeError, AttributeError, OSError):
        return ["流检索快照或逐项复核证据缺失、不可读或已失效"]
