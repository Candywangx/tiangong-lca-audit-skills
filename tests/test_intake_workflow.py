import json
import re
from copy import deepcopy

import pytest

from tiangong_audit.case_store import CaseStore
from tiangong_audit.workflows import intake_review
from tiangong_audit.workflows.title_duplicate import require_title_duplicate_clearance


class FakePlatformClient:
    def __init__(self):
        self.downloads = []

    def rpc(self, name, payload):
        assert name == "qry_review_get_items"
        assert payload["p_review_ids"] == ["review-1"]
        return [
            {
                "id": "review-1",
                "data_id": "process-1",
                "data_version": "01.01.000",
                "state_code": 1,
            }
        ]

    def select(self, table, *, columns="*", filters=None, limit=None, offset=None):
        if offset:
            return []
        if table == "lifecyclemodels":
            return []
        if table == "processes":
            return [
                {
                    "id": "process-1",
                    "version": "01.01.000",
                    "json": {
                        "processDataSet": {
                            "processInformation": {
                                "dataSetInformation": {
                                    "name": {
                                        "baseName": [
                                            {
                                                "@xml:lang": "zh",
                                                "#text": "单晶硅棒",
                                            },
                                            {
                                                "@xml:lang": "en",
                                                "#text": "Monocrystalline silicon rod",
                                            },
                                        ]
                                    }
                                },
                                "time": {"referenceYear": "2021"},
                            },
                            "modellingAndValidation": {
                                "LCIMethodAndAllocation": {
                                    "typeOfDataSet": "Unit process, black box"
                                },
                                "dataSourcesTreatmentAndRepresentativeness": {
                                    "referenceToDataSource": {
                                        "@type": "source data set",
                                        "@refObjectId": "source-1",
                                        "@version": "01.00.000",
                                        "@uri": "../sources/source-1.xml",
                                    }
                                },
                            },
                        }
                    },
                }
            ]
        if table == "sources":
            return [
                {
                    "id": "source-1",
                    "version": "01.00.000",
                    "json": {
                        "sourceDataSet": {
                            "sourceInformation": {
                                "dataSetInformation": {
                                    "common:UUID": "source-1",
                                    "referenceToDigitalFile": {
                                        "@uri": "../external_docs/report.txt"
                                    },
                                }
                            },
                            "administrativeInformation": {
                                "publicationAndOwnership": {
                                    "common:dataSetVersion": "01.00.000"
                                }
                            },
                        }
                    },
                }
            ]
        raise AssertionError(f"unexpected table: {table}")

    def download_external_doc(self, object_name, output_path):
        self.downloads.append(object_name)
        output_path.write_text(
            "# Page 1\n\n单晶硅棒 Monocrystalline silicon rod 2021.",
            encoding="utf-8",
        )
        return {"content_type": "text/plain", "path": str(output_path)}


def test_intake_review_fetches_task_dataset_sources_and_claims(tmp_path):
    store = CaseStore(tmp_path / "cases")
    summary = intake_review(
        "review-1",
        root=tmp_path,
        account_role="member",
        batch_id="batch-1",
        case_store=store,
        client=FakePlatformClient(),
    )

    case_dir = tmp_path / "cases" / summary["case_dir"]
    assert summary["dataset_id"] == "process-1"
    assert summary["dataset_type"] == "process"
    assert summary["claim_count"] >= 2
    assert summary["source_count"] == 1
    assert summary["check_count"] == 0
    assert (case_dir / "snapshots/review-task.json").exists()
    assert (case_dir / "snapshots/dataset.raw.json").exists()
    assert (case_dir / "sources/source-001/extracted.md").exists()
    assert (case_dir / "source-checks/claims.json").exists()
    assert not (case_dir / "source-checks/checks.json").exists()
    manifest = store.get_case("review-1", batch_id="batch-1")
    assert manifest.steps["fetched"] is True
    assert manifest.steps["sources_downloaded"] is True
    assert manifest.steps["source_verified"] is False
    assert manifest.status == "intake_completed"


def test_intake_uses_review_target_table_when_process_and_model_share_id(tmp_path):
    class SharedIdPlatformClient(FakePlatformClient):
        def rpc(self, name, payload):
            task = super().rpc(name, payload)[0]
            task["json"] = {"data": {"table": "processes"}}
            return [task]

        def select(self, table, *, columns="*", filters=None, limit=None, offset=None):
            if table == "lifecyclemodels":
                return [{"id": "process-1", "version": "01.01.000", "json": {"lifeCycleModelDataSet": {}}}]
            return super().select(table, columns=columns, filters=filters, limit=limit, offset=offset)

    summary = intake_review(
        "review-1", root=tmp_path, batch_id="batch-1",
        case_store=CaseStore(tmp_path / "cases"), client=SharedIdPlatformClient(),
    )

    assert summary["dataset_type"] == "process"
    case_root = tmp_path / "cases" / summary["case_dir"]
    assert "processDataSet" in json.loads((case_root / "snapshots/dataset.raw.json").read_text())


def test_intake_pauses_before_audit_when_same_title_and_content_have_other_uuid(tmp_path):
    class DuplicatePlatformClient(FakePlatformClient):
        def select(self, table, *, columns="*", filters=None, limit=None, offset=None):
            if offset:
                return []
            if table == "processes" and "json" in (filters or {}):
                current = super().select(table, columns=columns, filters=filters, limit=limit)[0]
                duplicate = deepcopy(current)
                duplicate["id"] = "process-other"
                return [current, duplicate]
            return super().select(table, columns=columns, filters=filters, limit=limit)

    client = DuplicatePlatformClient()
    store = CaseStore(tmp_path / "cases")

    summary = intake_review(
        "review-1", root=tmp_path, batch_id="batch-1", case_store=store, client=client
    )

    case_root = tmp_path / "cases" / summary["case_dir"]
    check = json.loads((case_root / "snapshots/title-duplicate-check.json").read_text())
    assert summary["status"] == "paused_duplicate_confirmation"
    assert check["identical_candidates"] == [{"id": "process-other", "version": "01.01.000"}]
    assert store.get_case("review-1", batch_id="batch-1").status == "paused_duplicate_confirmation"
    assert not (case_root / "source-checks/claims.json").exists()
    assert client.downloads == []

    confirmation = {
        "decision": "continue",
        "reviewer": "审核员甲",
        "confirmed_at": "2026-09-24T10:00:00+08:00",
        "search_fingerprint": check["search_fingerprint"],
        "candidate_ids": ["process-other@01.01.000"],
    }
    confirmation_path = case_root / "agent-review/title-duplicate-confirmation.json"
    confirmation_path.parent.mkdir(exist_ok=True)
    confirmation_path.write_text(json.dumps(confirmation, ensure_ascii=False))

    resumed = intake_review(
        "review-1", root=tmp_path, batch_id="batch-1", case_store=store, client=client
    )

    assert resumed["status"] == "intake_completed"
    assert (case_root / "source-checks/claims.json").exists()


def test_failed_repeat_search_invalidates_previous_clearance(tmp_path):
    store = CaseStore(tmp_path / "cases")
    summary = intake_review(
        "review-1", root=tmp_path, batch_id="batch-1", case_store=store,
        client=FakePlatformClient(),
    )
    case_root = tmp_path / "cases" / summary["case_dir"]

    class SearchFailureClient(FakePlatformClient):
        def select(self, table, *, columns="*", filters=None, limit=None, offset=None):
            if "json" in (filters or {}):
                raise RuntimeError("search unavailable")
            return super().select(table, columns=columns, filters=filters, limit=limit, offset=offset)

    with pytest.raises(RuntimeError, match="search unavailable"):
        intake_review(
            "review-1", root=tmp_path, batch_id="batch-1", case_store=store,
            client=SearchFailureClient(),
        )
    with pytest.raises(ValueError, match="题目查重"):
        require_title_duplicate_clearance(case_root, "process-1", "01.01.000", "process")


def test_intake_review_default_batch_id_uses_date_and_account_role(tmp_path):
    store = CaseStore(tmp_path / "cases")
    summary = intake_review(
        "review-1",
        root=tmp_path,
        case_store=store,
        client=FakePlatformClient(),
    )

    assert re.fullmatch(r"\d{8}-admin", summary["batch_id"])
    assert summary["case_dir"] == "active/review-1"


class FakeModelPlatformClient:
    def rpc(self, name, payload):
        assert name == "qry_review_get_items"
        return [
            {
                "id": "review-model-1",
                "data_id": "model-1",
                "data_version": "01.01.000",
                "state_code": 1,
            }
        ]

    def select(self, table, *, columns="*", filters=None, limit=None, offset=None):
        if offset:
            return []
        if table == "lifecyclemodels":
            return [
                {
                    "id": "model-1",
                    "version": "01.01.000",
                    "json": {
                        "lifeCycleModelDataSet": {
                            "lifeCycleModelInformation": {
                                "dataSetInformation": {
                                    "name": {
                                        "baseName": [
                                            {"@xml:lang": "zh", "#text": "铝粉模型"}
                                        ]
                                    },
                                    "referenceToProcessDataSet": {
                                        "@type": "process data set",
                                        "@refObjectId": "process-1",
                                        "@version": "01.01.000",
                                        "@uri": "../processes/process-1.xml",
                                    },
                                }
                            }
                        }
                    },
                }
            ]
        if table == "processes":
            assert filters["id"] == "eq.process-1"
            return [
                {
                    "id": "process-1",
                    "version": "01.01.000",
                    "json": {
                        "processDataSet": {
                            "processInformation": {
                                "dataSetInformation": {
                                    "name": {
                                        "baseName": [
                                            {
                                                "@xml:lang": "zh",
                                                "#text": "铝粉生产",
                                            }
                                        ]
                                    },
                                    "referenceToReferenceFlow": "0",
                                },
                                "time": {"referenceYear": "2021"},
                            },
                            "modellingAndValidation": {
                                "LCIMethodAndAllocation": {
                                    "typeOfDataSet": "Unit process, black box"
                                }
                            },
                            "exchanges": {
                                "exchange": [
                                    {
                                        "@dataSetInternalID": "0",
                                        "referenceToReferenceFlow": True,
                                        "referenceToFlowDataSet": {
                                            "common:shortDescription": [
                                                {"@xml:lang": "zh", "#text": "铝粉"}
                                            ]
                                        },
                                        "resultingAmount": "1",
                                    }
                                ]
                            },
                        }
                    },
                }
            ]
        raise AssertionError(f"unexpected table: {table}")


def test_model_intake_materializes_linked_process_evidence(tmp_path):
    store = CaseStore(tmp_path / "cases")
    summary = intake_review(
        "review-model-1",
        root=tmp_path,
        account_role="member",
        batch_id="batch-model",
        case_store=store,
        client=FakeModelPlatformClient(),
    )

    case_dir = tmp_path / "cases" / summary["case_dir"]
    assert summary["dataset_type"] == "model"
    assert summary["model_evidence_summary"]["linked_process_ref_count"] == 1
    assert summary["model_evidence_summary"]["linked_process_fetched_count"] == 1
    assert (case_dir / "snapshots/model-linked-process-refs.json").exists()
    assert list((case_dir / "snapshots/linked-processes").glob("*.json"))
    assert list((case_dir / "precheck/linked-processes").glob("*.precheck.json"))


def test_reintake_with_changed_content_archives_stale_review(tmp_path):
    store = CaseStore(tmp_path / "cases")
    first = intake_review("review-1", root=tmp_path, account_role="member", batch_id="batch-1",
                          case_store=store, client=FakePlatformClient())
    case_dir = tmp_path / "cases" / first["case_dir"]
    template = json.loads((case_dir / "agent-review/agent-findings.template.json").read_text(encoding="utf-8"))
    assert template["dataset_version"] == "01.01.000"
    assert template["dataset_snapshot_sha256"] == first["dataset_snapshot_sha256"]
    (case_dir / "agent-review/agent-findings.json").write_text(json.dumps(template), encoding="utf-8")
    (case_dir / "source-checks/checks.json").write_text("[]", encoding="utf-8")

    # Same content: nothing is archived.
    again = intake_review("review-1", root=tmp_path, account_role="member", batch_id="batch-1",
                          case_store=store, client=FakePlatformClient())
    assert again["archived_stale_review"] is None
    assert (case_dir / "agent-review/agent-findings.json").exists()

    class ChangedClient(FakePlatformClient):
        def select(self, table, **kwargs):
            rows = super().select(table, **kwargs)
            if table == "processes" and rows:
                rows[0]["json"]["processDataSet"]["processInformation"]["time"]["referenceYear"] = "2022"
            return rows

    changed = intake_review("review-1", root=tmp_path, account_role="member", batch_id="batch-1",
                            case_store=store, client=ChangedClient())
    archived = changed["archived_stale_review"]
    assert archived is not None
    assert set(archived["archived"]) == {"agent-review/agent-findings.json", "source-checks/checks.json"}
    assert not (case_dir / "agent-review/agent-findings.json").exists()
    history = tmp_path / "cases" / archived["history_dir"]
    assert (history / "agent-review/agent-findings.json").exists()
    assert json.loads((history / "reason.json").read_text(encoding="utf-8"))["new_snapshot_sha256"] == changed["dataset_snapshot_sha256"]
    manifest = store.get_case("review-1", batch_id="batch-1")
    assert manifest.steps["agent_reviewed"] is False
    assert manifest.steps["reported"] is False


def test_intake_fetches_exact_version_flows_for_exchange_evidence(tmp_path):
    flow = {"id": "flow-1", "version": "01.00.001", "json": {"flowDataSet": {
        "flowInformation": {
            "dataSetInformation": {"common:UUID": "flow-1",
                                   "classificationInformation": {"common:classification": {"common:class": {"@level": "0", "#text": "硅材料"}}}},
            "quantitativeReference": {"referenceToReferenceFlowProperty": "0"},
        },
        "modellingAndValidation": {"LCIMethod": {"typeOfDataSet": "Product flow"}},
        "administrativeInformation": {"publicationAndOwnership": {"common:dataSetVersion": "01.00.001"}},
        "flowProperties": {"flowProperty": {"@dataSetInternalID": "0",
            "referenceToFlowPropertyDataSet": {"@refObjectId": "mass", "@version": "03.00.003"}}},
    }}}
    flow_property = {"id": "mass", "version": "03.00.003", "json": {"flowPropertyDataSet": {
        "flowPropertiesInformation": {"quantitativeReference": {
            "referenceToReferenceUnitGroup": {"@refObjectId": "mass-units", "@version": "03.00.003"}}}}}}
    unit_group = {"id": "mass-units", "version": "03.00.003", "json": {"unitGroupDataSet": {
        "unitGroupInformation": {"quantitativeReference": {"referenceToReferenceUnit": "0"}},
        "units": {"unit": {"@dataSetInternalID": "0", "name": "kg"}}}}}

    class FlowClient(FakePlatformClient):
        def select(self, table, **kwargs):
            if table in {"flows", "flowproperties", "unitgroups"}:
                return [{"flows": flow, "flowproperties": flow_property, "unitgroups": unit_group}[table]]
            rows = super().select(table, **kwargs)
            if table == "processes" and rows:
                rows[0]["json"]["processDataSet"]["exchanges"] = {"exchange": {
                    "@dataSetInternalID": "1", "exchangeDirection": "Output", "meanAmount": "1",
                    "referenceToFlowDataSet": {"@refObjectId": "flow-1", "@version": "01.00.001"},
                }}
            return rows

    store = CaseStore(tmp_path / "cases")
    summary = intake_review("review-1", root=tmp_path, account_role="member", batch_id="batch-1",
                            case_store=store, client=FlowClient())

    assert summary["linked_flow_summary"]["status_counts"] == {"fetched": 1}
    case_dir = tmp_path / "cases" / summary["case_dir"]
    normalized = json.loads((case_dir / "snapshots/dataset.normalized.json").read_text(encoding="utf-8"))
    exchange = normalized["exchanges"]["outputs"][0]
    assert exchange["reference_unit"]["raw"] == "kg"
    assert exchange["flow_type"] == "Product flow"
    precheck = json.loads((case_dir / "precheck/precheck.json").read_text(encoding="utf-8"))
    assert not any(item["rule_id"] == "process.flow.version_identity" for item in precheck["findings"])
    # The raw snapshot stays exactly as the platform returned it.
    raw = json.loads((case_dir / "snapshots/dataset.raw.json").read_text(encoding="utf-8"))
    assert "flowDataSet" not in raw["processDataSet"]["exchanges"]["exchange"]
