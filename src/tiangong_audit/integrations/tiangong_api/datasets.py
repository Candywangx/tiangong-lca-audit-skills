"""Read process and lifecycle-model datasets from Tiangong."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterator
from itertools import product
from typing import Any

from .client import TiangongAPIClient, TiangongAPIError
from .models import DatasetType

PROCESS_COLUMNS = (
    "id,version,json,modified_at,state_code,rule_verification,team_id,reviews"
)
MODEL_COLUMNS = (
    "id,version,json,json_tg,modified_at,state_code,rule_verification,team_id,reviews"
)
SOURCE_COLUMNS = (
    "id,version,json,json_ordered,modified_at,state_code,rule_verification,user_id"
)
LINKED_DATASET_COLUMNS = "id,version,json,modified_at,state_code"


class DatasetAPI:
    """Read-only access to auditable Tiangong datasets."""

    def __init__(self, client: TiangongAPIClient):
        self.client = client
        self._open_flows: dict[tuple[str, str], dict] = {}

    def get_dataset(
        self,
        dataset_id: str,
        version: str,
        dataset_type: DatasetType,
    ) -> dict[str, Any]:
        table = "processes" if dataset_type == DatasetType.PROCESS else "lifecyclemodels"
        columns = PROCESS_COLUMNS if dataset_type == DatasetType.PROCESS else MODEL_COLUMNS
        rows = self.client.select(
            table,
            columns=columns,
            filters={"id": f"eq.{dataset_id}", "version": f"eq.{version}"},
            limit=1,
        )
        if not rows:
            raise TiangongAPIError(
                f"{dataset_type.value} dataset not found: {dataset_id} {version}"
            )
        return rows[0]

    def get_process(self, dataset_id: str, version: str) -> dict[str, Any]:
        return self.get_dataset(dataset_id, version, DatasetType.PROCESS)

    def get_model(self, dataset_id: str, version: str) -> dict[str, Any]:
        return self.get_dataset(dataset_id, version, DatasetType.MODEL)

    def search_title(
        self, dataset_type: DatasetType | str, language: str, title: str
    ) -> list[dict[str, Any]]:
        """Read rows whose JSON contains the exact localized baseName."""
        if dataset_type not in (DatasetType.PROCESS, DatasetType.MODEL):
            raise ValueError(f"Unsupported dataset type for title search: {dataset_type!r}")
        if language not in ("zh", "en") or not title:
            raise ValueError("Title search requires a language and nonblank title")
        is_process = dataset_type == DatasetType.PROCESS
        table = "processes" if is_process else "lifecyclemodels"
        columns = ("json",) if is_process else ("json_tg", "json")
        wrapper = "processDataSet" if is_process else "lifeCycleModelDataSet"
        info = "processInformation" if is_process else "lifeCycleModelInformation"
        fragment = {
            wrapper: {
                info: {
                    "dataSetInformation": {
                        "name": {"baseName": [{"@xml:lang": language, "#text": title}]}
                    }
                }
            }
        }
        matches: dict[tuple[str, str], dict[str, Any]] = {}
        # Single-language ILCD names may be encoded as one object. JSONB
        # containment does not equate that shape to a one-element array.
        names = fragment[wrapper][info]["dataSetInformation"]["name"]
        localized = names["baseName"][0]
        for value, column in product(([localized], localized), columns):
            names["baseName"] = value
            offset = 0
            while True:
                page = self.client.select(
                    table,
                    columns=PROCESS_COLUMNS if is_process else MODEL_COLUMNS,
                    filters={
                        column: "cs." + json.dumps(fragment, ensure_ascii=False, separators=(",", ":")),
                        "order": "id.asc,version.asc",
                    },
                    limit=1000,
                    offset=offset,
                )
                if not page:
                    break
                offset += len(page)
                for row in page:
                    matches[(str(row.get("id") or ""), str(row.get("version") or ""))] = row
                if offset >= 1000 or len(matches) >= 1000:
                    raise TiangongAPIError("Title search returned at least 1000 rows; cannot verify completeness")
        return list(matches.values())

    def get_source(self, source_id: str, version: str = "") -> dict[str, Any]:
        filters = {"id": f"eq.{source_id}"}
        if version:
            filters["version"] = f"eq.{version}"
        rows = self.client.select(
            "sources",
            columns=SOURCE_COLUMNS,
            filters=filters,
            limit=1,
        )
        if not rows:
            version_label = f" {version}" if version else ""
            raise TiangongAPIError(f"source dataset not found: {source_id}{version_label}")
        return rows[0]

    def _exact_version_row(self, table: str, dataset_id: str, version: str) -> dict[str, Any] | None:
        """Read an exact UUID and version. None means no visible row."""
        if not dataset_id or not version:
            raise ValueError(f"{table} lookup requires both UUID and version")
        rows = self.client.select(
            table,
            columns=LINKED_DATASET_COLUMNS,
            filters={"id": f"eq.{dataset_id}", "version": f"eq.{version}"},
            limit=1,
        )
        if rows and (rows[0].get("id"), rows[0].get("version")) != (dataset_id, version):
            raise TiangongAPIError(f"{table} returned the wrong dataset identity")
        return rows[0] if rows else None

    def get_supporting_dataset(self, table: str, dataset_id: str, version: str) -> dict:
        if table not in {"flows", "contacts", "sources", "flowproperties", "unitgroups"}:
            raise ValueError("Unsupported supporting dataset")
        row = self._exact_version_row(table, dataset_id, version)
        if row is None:
            raise TiangongAPIError(f"{table} version not visible")
        return row

    def get_flow(self, flow_id: str, version: str) -> dict[str, Any] | None:
        if (flow_id, version) in self._open_flows:
            return self._open_flows[(flow_id, version)]
        return self._exact_version_row("flows", flow_id, version)

    def prefetch_open_flows(self, keys: list[tuple[str, str]]) -> None:
        """Batch only published rows. A skipped page still requires exact reads."""
        groups = defaultdict(set)
        for uid, version in keys:
            if ((uid, version) not in self._open_flows and re.fullmatch(r"[0-9a-fA-F-]{36}", uid)
                    and re.fullmatch(r"\d{2}\.\d{2}\.\d{3}", version)):
                groups[version].add(uid)
        for version, identities in groups.items():
            ids = sorted(identities)
            for start in range(0, len(ids), 40):
                page = ids[start:start + 40]
                try:
                    rows = self.client.select(
                        "flows", columns=LINKED_DATASET_COLUMNS, limit=len(page),
                        filters={"id": "in.(" + ",".join(page) + ")", "version": "eq." + version,
                                 "state_code": "eq.100"},
                    )
                except TiangongAPIError:
                    continue
                for row in rows:
                    if (row.get("id") in page and row.get("version") == version
                            and row.get("state_code") == 100):
                        self._open_flows[(row["id"], version)] = row

    def published_flow_names(self) -> Iterator[dict[str, Any]]:
        """Stream the two picker catalogs, never other users' draft flows.

        Only fetch searchable metadata. A commercial name is a lead, not
        evidence that the submitter can access that dataset.
        """
        info = "json->flowDataSet->flowInformation->dataSetInformation"
        columns = (f"id,version,state_code,base:{info}->name->baseName,"
                   f'synonyms:{info}->"common:synonyms",cas:{info}->>CASNumber,'
                   'flow_type:json->flowDataSet->modellingAndValidation->LCIMethod->>typeOfDataSet')
        previous = None
        offset = 0
        while True:
            filters = {"state_code": "in.(100,200)", "order": "id.asc,version.asc"}
            # Seek by ID. Only skip the versions of that ID already read.
            # A growing global OFFSET times out on the production catalogue.
            if previous is not None:
                filters["id"] = f"gte.{previous[0]}"
            rows = self.client.select(
                "flows", columns=columns, limit=1000, offset=offset,
                filters=filters,
            )
            if not rows:
                if previous is None:
                    raise TiangongAPIError("Cannot verify an empty published flow catalog")
                return
            for row in rows:
                key = (row.get("id"), row.get("version"))
                if (not all(isinstance(v, str) and v.strip() for v in key)
                        or row.get("state_code") not in (100, 200)
                        or (previous is not None and key <= previous)):
                    raise TiangongAPIError("Invalid, duplicate or unordered published flow identity")
                offset = offset + 1 if previous and previous[0] == key[0] else 1
                previous = key
                yield row

    def get_flow_property(self, property_id: str, version: str) -> dict[str, Any] | None:
        return self._exact_version_row("flowproperties", property_id, version)

    def get_unit_group(self, unit_group_id: str, version: str) -> dict[str, Any] | None:
        return self._exact_version_row("unitgroups", unit_group_id, version)

    def resolve_dataset(self, dataset_id: str, version: str) -> dict[str, Any]:
        """Identify a task dataset and return its platform payload."""
        model_rows = self.client.select(
            "lifecyclemodels",
            columns=MODEL_COLUMNS,
            filters={"id": f"eq.{dataset_id}", "version": f"eq.{version}"},
            limit=1,
        )
        if model_rows:
            return {"dataset_type": DatasetType.MODEL.value, "data": model_rows[0]}
        return {
            "dataset_type": DatasetType.PROCESS.value,
            "data": self.get_process(dataset_id, version),
        }
