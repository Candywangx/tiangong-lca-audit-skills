"""Fetch the exact flow versions referenced by process exchanges.

Platform process JSON usually carries only ``referenceToFlowDataSet`` (UUID,
version, short description). Flow type, classification, reference property and
reference unit live in the flow, flow-property and unit-group datasets. This
module retrieves them by exact version so that a missing unit is not reported
as a submitter error when the audit tool simply never fetched the flow.

Lookup outcomes are kept distinct:
- ``fetched``: the exact flow version was retrieved (unit evidence may still
  be partial, recorded in ``unit_status``);
- ``not_found``: the platform has no flow with that UUID and version, so the
  exchange reference itself needs checking;
- ``fetch_failed``: the audit tool could not complete the lookup; this is an
  auditor-side gap and never a submitter action.
"""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from typing import Any

LINKED_FLOWS_RELATIVE_PATH = "snapshots/linked-flows.json"
FLOW_SNAPSHOT_DIR = "snapshots/flows"
LINKED_FLOWS_SCHEMA_VERSION = "tiangong-audit-linked-flows-v1"


def _items(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _first(value: Any) -> Any:
    return value[0] if isinstance(value, list) and value else value


def _get(value: Any, *path: str) -> Any:
    current = value
    for key in path:
        current = _first(current)
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _ref_identity(reference: Any) -> tuple[str, str]:
    reference = reference if isinstance(reference, dict) else {}
    uuid = str(
        reference.get("@refObjectId") or reference.get("refObjectId")
        or reference.get("uuid") or reference.get("@uuid") or ""
    )
    version = str(reference.get("@version") or reference.get("version") or "")
    return uuid, version


def exchange_flow_refs(payload: dict[str, Any]) -> list[tuple[str, str]]:
    """Distinct (UUID, version) flow references of exchanges without an embedded flow."""

    process = payload.get("processDataSet") if isinstance(payload.get("processDataSet"), dict) else payload
    seen: dict[tuple[str, str], None] = {}
    for row in _items(_get(process, "exchanges", "exchange")):
        if not isinstance(row, dict) or row.get("flowDataSet"):
            continue
        key = _ref_identity(row.get("referenceToFlowDataSet"))
        if key[0]:
            seen.setdefault(key, None)
    return list(seen)


def _payload(row: dict[str, Any], root_key: str) -> dict[str, Any]:
    for key in ("json_ordered", "json"):
        value = row.get(key)
        if isinstance(value, dict) and isinstance(value.get(root_key), dict):
            return value[root_key]
    return {}


def _safe_filename(value: str) -> str:
    return "".join(char if char.isalnum() or char in "._-" else "_" for char in str(value))[:120]


class LinkedFlowResolver:
    """Resolve exchange flows once per case; property and unit groups are cached."""

    def __init__(self, dataset_api: Any, *, case_root: Path, root: Path):
        self.dataset_api = dataset_api
        self.case_root = Path(case_root)
        self.root = Path(root)
        self.lookup: dict[tuple[str, str], dict[str, Any]] = {}
        self._properties: dict[tuple[str, str], Any] = {}
        self._unit_groups: dict[tuple[str, str], Any] = {}

    def resolve(self, payload: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
        for key in exchange_flow_refs(payload):
            if key not in self.lookup:
                self.lookup[key] = self._fetch(*key)
        return self.lookup

    def write_index(self) -> dict[str, Any]:
        records = []
        for (uuid, version), entry in sorted(self.lookup.items()):
            records.append({
                "flow_uuid": uuid,
                "flow_version": version,
                **{key: value for key, value in entry.items() if key != "flow_dataset"},
            })
        counts: dict[str, int] = {}
        for record in records:
            counts[record["status"]] = counts.get(record["status"], 0) + 1
        index = {
            "schema_version": LINKED_FLOWS_SCHEMA_VERSION,
            "flows": records,
            "status_counts": counts,
        }
        path = self.case_root / LINKED_FLOWS_RELATIVE_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {"flow_ref_count": len(records), "status_counts": counts}

    def _fetch(self, uuid: str, version: str) -> dict[str, Any]:
        if not version:
            return {"status": "incomplete_reference", "error": "exchange flow reference has no version"}
        try:
            row = self.dataset_api.get_flow(uuid, version)
        except Exception as error:  # noqa: BLE001 - any lookup failure is an auditor-side gap.
            return {"status": "fetch_failed", "error": str(error)}
        if row is None:
            return {"status": "not_found", "error": "platform has no flow with this UUID and version"}
        flow_dataset = _payload(row, "flowDataSet") if isinstance(row, dict) else {}
        if not flow_dataset:
            return {"status": "fetch_failed", "error": "flow row does not contain flowDataSet JSON"}

        enriched = deepcopy(flow_dataset)
        unit = self._attach_reference_unit(enriched)
        snapshot = self.case_root / FLOW_SNAPSHOT_DIR / f"{_safe_filename(uuid)}_{_safe_filename(version)}.json"
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snapshot.write_text(json.dumps({
            "flow": row,
            "flow_property": unit.pop("_flow_property_row", None),
            "unit_group": unit.pop("_unit_group_row", None),
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {
            "status": "fetched",
            "path": str(snapshot.relative_to(self.case_root)),
            **unit,
            "flow_dataset": enriched,
        }

    def _cached(self, cache: dict, getter: str, key: tuple[str, str]) -> Any:
        if key not in cache:
            try:
                cache[key] = getattr(self.dataset_api, getter)(*key)
            except Exception as error:  # noqa: BLE001
                cache[key] = error
        return cache[key]

    def _attach_reference_unit(self, flow_dataset: dict[str, Any]) -> dict[str, Any]:
        """Resolve flow -> reference flow property -> unit group -> reference unit."""

        pointer = str(_get(flow_dataset, "flowInformation", "quantitativeReference", "referenceToReferenceFlowProperty") or "")
        properties = [
            item for item in _items(_get(flow_dataset, "flowProperties", "flowProperty"))
            if isinstance(item, dict)
            and str(item.get("@dataSetInternalID") or item.get("dataSetInternalID") or "") == pointer
        ]
        if not pointer or len(properties) != 1:
            return {"unit_status": "reference_property_unresolved"}
        selected = properties[0]
        if selected.get("referenceToUnitGroupDataSet"):
            return {"unit_status": "embedded"}
        property_key = _ref_identity(selected.get("referenceToFlowPropertyDataSet"))
        if not all(property_key):
            return {"unit_status": "flow_property_reference_incomplete"}
        property_row = self._cached(self._properties, "get_flow_property", property_key)
        if isinstance(property_row, Exception):
            return {"unit_status": "fetch_failed", "unit_error": str(property_row)}
        if property_row is None:
            return {"unit_status": "flow_property_not_found"}
        property_dataset = _payload(property_row, "flowPropertyDataSet")
        group_key = _ref_identity(_get(
            property_dataset, "flowPropertiesInformation", "quantitativeReference", "referenceToReferenceUnitGroup"
        ))
        if not all(group_key):
            return {"unit_status": "unit_group_reference_incomplete", "_flow_property_row": property_row}
        group_row = self._cached(self._unit_groups, "get_unit_group", group_key)
        if isinstance(group_row, Exception):
            return {"unit_status": "fetch_failed", "unit_error": str(group_row), "_flow_property_row": property_row}
        if group_row is None:
            return {"unit_status": "unit_group_not_found", "_flow_property_row": property_row}
        group_dataset = _payload(group_row, "unitGroupDataSet")
        unit_pointer = str(_get(group_dataset, "unitGroupInformation", "quantitativeReference", "referenceToReferenceUnit") or "")
        units = [
            unit for unit in _items(_get(group_dataset, "units", "unit"))
            if isinstance(unit, dict)
            and str(unit.get("@dataSetInternalID") or unit.get("dataSetInternalID") or "") == unit_pointer
        ]
        name = str(units[0].get("name") or "") if len(units) == 1 else ""
        if not name:
            return {"unit_status": "reference_unit_unresolved",
                    "_flow_property_row": property_row, "_unit_group_row": group_row}
        selected["referenceToUnitGroupDataSet"] = {
            "@refObjectId": group_key[0],
            "@version": group_key[1],
            "shortDescription": [{"#text": name}],
        }
        return {"unit_status": "resolved", "reference_unit": name,
                "_flow_property_row": property_row, "_unit_group_row": group_row}
