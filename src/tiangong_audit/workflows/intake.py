from __future__ import annotations

from datetime import date, datetime, timezone
import json
from pathlib import Path
import re
from typing import Any

from tiangong_audit.case_store import CaseStore, CaseStoreError
from tiangong_audit.contracts.agent_review import new_agent_findings_template
from tiangong_audit.contracts.fields import ROOTS, field_review, unpack
from tiangong_audit.integrations import tiangong_api
from tiangong_audit.normalizer import normalize_dataset
from tiangong_audit.report.markdown import render_findings
from tiangong_audit.rule_engine import load_skill_guardrails, run_deterministic_checks
from tiangong_audit.sources import generate_source_claims

from .linked_flows import LINKED_FLOWS_RELATIVE_PATH, LinkedFlowResolver
from .flow_reuse import DECISIONS_PATH, FLOW_REVIEW_PATH, FlowLibrary, write_flow_reviews
from .model_review import dataset_snapshot_sha256
from .source import fetch_sources
from .title_duplicate import (
    CHECK_RELATIVE_PATH,
    CONFIRMATION_RELATIVE_PATH,
    check_title_duplicates,
    dataset_payload as _dataset_payload,
    require_title_duplicate_clearance,
)


def intake_review(
    review_id: str,
    *,
    root: Path,
    account_role: str = "admin",
    batch_id: str | None = None,
    case_store: CaseStore | None = None,
    client: Any | None = None,
    flow_library: FlowLibrary | None = None,
    flow_terms: dict[tuple[str, str], list[str]] | None = None,
) -> dict[str, Any]:
    """Fetch a platform review task and build the local evidence case."""

    root = Path(root)
    store = case_store or CaseStore(root / "cases")
    platform_client = client or tiangong_api.TiangongAPIClient(account_role=account_role)
    review_api = tiangong_api.ReviewAPI(platform_client)
    dataset_api = tiangong_api.DatasetAPI(platform_client)

    task = review_api.get_task(review_id)
    dataset_id = str(task.get("data_id") or task.get("dataset_id") or "")
    version = str(task.get("data_version") or task.get("version") or "")
    if not dataset_id or not version:
        raise tiangong_api.TiangongAPIError(
            f"Review task {review_id} is missing data_id or data_version"
        )

    task_json = task.get("json") if isinstance(task.get("json"), dict) else {}
    task_data = task_json.get("data") if isinstance(task_json.get("data"), dict) else {}
    target_table = task_data.get("table") or task.get("target_table")
    if target_table in {"flows", "sources", "contacts", "flowproperties", "unitgroups"}:
        row = dataset_api.get_supporting_dataset(target_table, dataset_id, version)
        kind, body = unpack(row)
        if kind + "s" != target_table and not (kind == "flowproperty" and target_table == "flowproperties"):
            raise ValueError("Review target does not match the returned supporting dataset")
        payload = {ROOTS[kind][0]: body}
        manifest = _get_or_create_case(
            store, review_id=review_id, batch_id=batch_id or _default_batch_id(account_role),
            dataset_id=dataset_id, version=version, dataset_type=kind, name_zh="", name_en="",
        )
        folder = root / "cases" / manifest.case_dir
        _archive_stale_review_artifacts(folder, manifest, root=root, new_version=version,
                                        new_snapshot_sha256=dataset_snapshot_sha256(payload))
        for filename, item in (("review-task", task), ("dataset-row", row), ("dataset.raw", payload)):
            _write_json(folder / "snapshots" / f"{filename}.json", item)
        fields = field_review(payload)
        _write_json(folder / "precheck/fields.json", fields)
        manifest.artifacts.update(dataset_raw="snapshots/dataset.raw.json", fields="precheck/fields.json")
        flow_summary = None
        if kind == "flow":
            resolver = LinkedFlowResolver(dataset_api, case_root=folder, root=root)
            resolver.lookup[(dataset_id, version)] = resolver.attach(row, dataset_id, version)
            resolver.write_index()
            flow_summary = write_flow_reviews(resolver, payload, library=flow_library, extra_terms=flow_terms)
            manifest.artifacts.update(flow_reuse=FLOW_REVIEW_PATH, linked_flows=LINKED_FLOWS_RELATIVE_PATH)
        manifest.dataset_type, manifest.dataset_id, manifest.version = kind, dataset_id, version
        manifest.status = "field_precheck_completed"
        manifest.set_step("fetched", True)
        manifest.set_step("prechecked", True)
        store.write_case(manifest)
        return {"review_id": review_id, "case_dir": manifest.case_dir, "status": manifest.status,
                "dataset_id": dataset_id, "version": version, "dataset_type": kind,
                "field_count": len(fields["fields"]), "flow_review": flow_summary,
                "artifacts": dict(manifest.artifacts)}
    if target_table == "processes":
        dataset_result = {"dataset_type": "process", "data": dataset_api.get_process(dataset_id, version)}
    elif target_table == "lifecyclemodels":
        dataset_result = {"dataset_type": "model", "data": dataset_api.get_model(dataset_id, version)}
    else:
        dataset_result = dataset_api.resolve_dataset(dataset_id, version)
    dataset_type = str(dataset_result.get("dataset_type") or "")
    dataset_row = dict(dataset_result.get("data") or {})
    dataset_payload = _dataset_payload(dataset_row)
    name = _dataset_name(dataset_payload)
    manifest = _get_or_create_case(
        store,
        review_id=review_id,
        batch_id=batch_id or _default_batch_id(account_role),
        dataset_id=dataset_id,
        version=version,
        dataset_type=dataset_type,
        name_zh=name.get("zh", ""),
        name_en=name.get("en", ""),
    )

    case_root = root / "cases" / manifest.case_dir
    snapshots = case_root / "snapshots"
    snapshots.mkdir(parents=True, exist_ok=True)
    snapshot_sha256 = dataset_snapshot_sha256(dataset_payload)
    archived = _archive_stale_review_artifacts(
        case_root,
        manifest,
        root=root,
        new_version=version,
        new_snapshot_sha256=snapshot_sha256,
    )
    _write_json(snapshots / "review-task.json", task)
    _write_json(snapshots / "dataset-row.json", dataset_row)
    _write_json(snapshots / "dataset.raw.json", dataset_payload)

    manifest.dataset_id = dataset_id
    manifest.version = version
    manifest.dataset_type = dataset_type
    manifest.name_zh = name.get("zh", "")
    manifest.name_en = name.get("en", "")
    manifest.status = "intake_fetched"
    manifest.set_step("fetched", True)
    manifest.artifacts["review_task"] = _case_path_label(snapshots / "review-task.json", root)
    manifest.artifacts["dataset_raw"] = _case_path_label(snapshots / "dataset.raw.json", root)

    duplicate_check_path = case_root / CHECK_RELATIVE_PATH
    _write_json(duplicate_check_path, {
        "schema_version": "tiangong-title-duplicate-check-v1",
        "dataset_id": dataset_id,
        "version": version,
        "dataset_type": dataset_type,
        "status": "search_pending",
    })
    manifest.status = "title_search_pending"
    manifest.set_step("title_duplicate_checked", False)
    store.write_case(manifest)

    duplicate_check = check_title_duplicates(dataset_row, dataset_type, dataset_api)
    _write_json(duplicate_check_path, duplicate_check)
    manifest.artifacts["title_duplicate_check"] = _case_path_label(duplicate_check_path, root)
    manifest.set_step("title_duplicate_checked", True)
    if duplicate_check["status"] == "awaiting_human_confirmation" and not (
        case_root / CONFIRMATION_RELATIVE_PATH
    ).exists():
        manifest.status = "paused_duplicate_confirmation"
        store.write_case(manifest)
        return {
            "review_id": review_id,
            "batch_id": manifest.batch_id,
            "case_dir": manifest.case_dir,
            "dataset_id": dataset_id,
            "version": version,
            "dataset_type": dataset_type,
            "status": manifest.status,
            "identical_candidates": duplicate_check["identical_candidates"],
            "search_fingerprint": duplicate_check["search_fingerprint"],
            "artifacts": dict(manifest.artifacts),
        }
    require_title_duplicate_clearance(case_root, dataset_id, version, dataset_type)
    manifest.status = "intake_fetched"

    fields = field_review(dataset_payload)
    _write_json(case_root / "precheck/fields.json", fields)
    manifest.artifacts["fields"] = _case_path_label(case_root / "precheck/fields.json", root)
    guardrails = load_skill_guardrails(root)
    precheck_summary: dict[str, Any] | None = None
    model_evidence_summary: dict[str, Any] | None = None
    flow_resolver = LinkedFlowResolver(dataset_api, case_root=case_root, root=root)
    linked_flows = flow_resolver.resolve(dataset_payload) if dataset_type == "process" else {}
    try:
        normalized = normalize_dataset(dataset_payload, linked_flows=linked_flows)
    except ValueError:
        normalized = None
    if normalized:
        normalized_path = snapshots / "dataset.normalized.json"
        _write_json(normalized_path, normalized)
        manifest.set_step("normalized", True)
        manifest.artifacts["dataset_normalized"] = _case_path_label(normalized_path, root)
        if normalized.get("dataset_type") == "process":
            precheck = run_deterministic_checks(normalized, guardrails=guardrails)
            precheck_dir = case_root / "precheck"
            precheck_dir.mkdir(parents=True, exist_ok=True)
            precheck_json = precheck_dir / "precheck.json"
            precheck_md = precheck_dir / "precheck.md"
            _write_json(precheck_json, precheck)
            precheck_md.write_text(render_findings(precheck), encoding="utf-8")
            manifest.set_step("prechecked", True)
            manifest.artifacts["precheck"] = _case_path_label(precheck_json, root)
            precheck_summary = precheck.get("summary")

    if dataset_type == "model":
        model_evidence_summary = _materialize_model_linked_processes(
            dataset_payload,
            dataset_api=dataset_api,
            case_root=case_root,
            root=root,
            guardrails=guardrails,
            flow_resolver=flow_resolver,
        )
        manifest.artifacts["model_linked_process_refs"] = _case_path_label(
            case_root / "snapshots" / "model-linked-process-refs.json",
            root,
        )
    linked_flow_summary = flow_resolver.write_index()
    flow_summary = write_flow_reviews(flow_resolver, dataset_payload, library=flow_library, extra_terms=flow_terms)
    manifest.artifacts["flow_reuse"] = _case_path_label(case_root / FLOW_REVIEW_PATH, root)
    manifest.artifacts["linked_flows"] = _case_path_label(case_root / LINKED_FLOWS_RELATIVE_PATH, root)

    agent_review_dir = case_root / "agent-review"
    agent_review_dir.mkdir(parents=True, exist_ok=True)
    template_path = agent_review_dir / "agent-findings.template.json"
    _write_json(
        template_path,
        new_agent_findings_template(
            review_id=review_id,
            dataset_id=dataset_id,
            dataset_type=dataset_type,
            dataset_version=version,
            dataset_snapshot_sha256=snapshot_sha256,
            dataset_raw=dataset_payload,
        ),
    )
    manifest.artifacts["agent_findings_template"] = _case_path_label(template_path, root)

    store.write_case(manifest)

    claims = generate_source_claims(dataset_payload)
    source_summary = fetch_sources(
        dataset_payload,
        root=root,
        case_store=store,
        review_id=review_id,
        batch_id=manifest.batch_id,
        account_role=account_role,
        platform_client=platform_client,
        claims=claims,
    )
    manifest = store.get_case(review_id, batch_id=manifest.batch_id)
    manifest.status = "intake_completed"
    store.write_case(manifest)

    return {
        "review_id": review_id,
        "batch_id": manifest.batch_id,
        "case_dir": manifest.case_dir,
        "dataset_id": dataset_id,
        "version": version,
        "dataset_type": dataset_type,
        "status": manifest.status,
        "claim_count": len(claims),
        "source_count": source_summary.get("source_count", 0),
        "check_count": source_summary.get("check_count", 0),
        "precheck_summary": precheck_summary,
        "model_evidence_summary": model_evidence_summary,
        "linked_flow_summary": linked_flow_summary,
        "field_count": len(fields["fields"]),
        "flow_review": flow_summary,
        "dataset_snapshot_sha256": snapshot_sha256,
        "archived_stale_review": archived,
        "artifacts": dict(manifest.artifacts),
    }


# Judgments, field checks, authored opinions and reports are bound to the
# dataset content they were made against. When a re-intake brings different
# content, they move to history/ (kept for traceability) and must be redone.
STALE_REVIEW_PATHS = (
    DECISIONS_PATH,
    "agent-review/agent-findings.json",
    "agent-review/platform-opinions.json",
    "source-checks/checks.json",
    "source-checks/related-artifacts.json",
    "reports",
)
STALE_REVIEW_STEPS = ("source_verified", "agent_reviewed", "semantic_reviewed", "reported")


def _archive_stale_review_artifacts(
    case_root: Path,
    manifest: Any,
    *,
    root: Path,
    new_version: str,
    new_snapshot_sha256: str,
) -> dict[str, Any] | None:
    raw_path = case_root / "snapshots" / "dataset.raw.json"
    if not raw_path.exists():
        return None
    try:
        previous_payload = json.loads(raw_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        previous_payload = None
    previous_sha256 = dataset_snapshot_sha256(previous_payload) if isinstance(previous_payload, dict) else ""
    if previous_sha256 == new_snapshot_sha256 and manifest.version == new_version:
        return None
    present = [
        relative for relative in STALE_REVIEW_PATHS
        if (path := case_root / relative).is_file()
        or (path.is_dir() and any(item.is_file() for item in path.rglob("*")))
    ]
    if not present:
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    history_dir = case_root / "history" / f"stale-{stamp}"
    for relative in present:
        target = history_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        (case_root / relative).rename(target)
    _write_json(history_dir / "reason.json", {
        "reason": "dataset snapshot changed on re-intake",
        "previous_version": manifest.version,
        "previous_snapshot_sha256": previous_sha256,
        "new_version": new_version,
        "new_snapshot_sha256": new_snapshot_sha256,
        "archived": present,
    })
    for step in STALE_REVIEW_STEPS:
        manifest.set_step(step, False)
    manifest.conclusion = ""
    manifest.report = ""
    for key in ("semantic_context", "semantic_review", "semantic_review_markdown", "audit_result_platform"):
        manifest.artifacts.pop(key, None)
    label = _case_path_label(history_dir, root)
    manifest.artifacts["stale_review_history"] = label
    manifest.notes.append(
        f"{stamp}: dataset snapshot changed ({previous_sha256[:12] or 'unknown'} -> "
        f"{new_snapshot_sha256[:12]}); archived stale review artifacts to {label}"
    )
    return {"history_dir": label, "archived": present}


def _get_or_create_case(
    store: CaseStore,
    *,
    review_id: str,
    batch_id: str,
    dataset_id: str,
    version: str,
    dataset_type: str,
    name_zh: str,
    name_en: str,
):
    try:
        return store.get_case(review_id, batch_id=batch_id)
    except CaseStoreError:
        try:
            return store.get_case(review_id)
        except CaseStoreError:
            return store.create_case(
                review_id=review_id,
                batch_id=batch_id,
                dataset_id=dataset_id,
                version=version,
                dataset_type=dataset_type,
                name_zh=name_zh,
                name_en=name_en,
            )


def _default_batch_id(account_role: str) -> str:
    return f"{date.today().strftime('%Y%m%d')}-{account_role}"


def _dataset_name(payload: dict[str, Any]) -> dict[str, str]:
    if isinstance(payload.get("processDataSet"), dict):
        name = (
            payload["processDataSet"]
            .get("processInformation", {})
            .get("dataSetInformation", {})
            .get("name", {})
        )
    elif isinstance(payload.get("lifeCycleModelDataSet"), dict):
        name = (
            payload["lifeCycleModelDataSet"]
            .get("lifeCycleModelInformation", {})
            .get("dataSetInformation", {})
            .get("name", {})
        )
    else:
        return {"zh": "", "en": ""}
    return {
        "zh": _localized_text(name.get("baseName"), "zh"),
        "en": _localized_text(name.get("baseName"), "en"),
    }


def _localized_text(value: Any, language: str) -> str:
    if isinstance(value, list):
        for item in value:
            text = _localized_text(item, language)
            if text:
                return text
        return ""
    if isinstance(value, dict):
        if value.get("@xml:lang") == language:
            return str(value.get("#text") or "")
        return str(value.get(language) or "")
    return ""


def _materialize_model_linked_processes(
    payload: dict[str, Any],
    *,
    dataset_api: Any,
    case_root: Path,
    root: Path,
    guardrails: dict[str, Any] | None = None,
    flow_resolver: LinkedFlowResolver | None = None,
) -> dict[str, Any]:
    refs = _resolve_model_process_refs(payload)
    snapshots = case_root / "snapshots"
    linked_dir = snapshots / "linked-processes"
    linked_precheck_dir = case_root / "precheck" / "linked-processes"
    _write_json(snapshots / "model-linked-process-refs.json", refs)
    linked_dir.mkdir(parents=True, exist_ok=True)
    linked_precheck_dir.mkdir(parents=True, exist_ok=True)

    fetched = []
    errors = []
    for ref in refs:
        process_id = ref.get("process_id") or ""
        version = ref.get("version") or ""
        if not process_id or not version:
            errors.append({"ref": ref, "error": "missing process_id or version"})
            continue
        try:
            row = dataset_api.get_process(process_id, version)
        except Exception as error:  # noqa: BLE001 - keep per-process lookup failures as evidence.
            errors.append({"ref": ref, "error": str(error)})
            continue
        target = linked_dir / f"{_safe_filename(process_id)}_{_safe_filename(version)}.json"
        _write_json(target, row)
        fetched.append({"process_id": process_id, "version": version, "path": _case_path_label(target, root)})
        try:
            linked_payload = _dataset_payload(row)
            _write_json(linked_precheck_dir / (target.stem + ".fields.json"), field_review(linked_payload))
            linked_flows = flow_resolver.resolve(linked_payload) if flow_resolver else None
            normalized = normalize_dataset(linked_payload, linked_flows=linked_flows)
            if normalized.get("dataset_type") == "process":
                precheck = run_deterministic_checks(normalized, guardrails=guardrails)
                precheck["linked_process_ref"] = ref
                precheck_path = linked_precheck_dir / (
                    f"{_safe_filename(process_id)}_{_safe_filename(version)}.precheck.json"
                )
                _write_json(precheck_path, precheck)
        except ValueError as error:
            errors.append({"ref": ref, "error": f"linked process precheck skipped: {error}"})

    if errors:
        _write_json(snapshots / "model-linked-process-errors.json", errors)
    return {
        "linked_process_ref_count": len(refs),
        "linked_process_fetched_count": len(fetched),
        "linked_process_error_count": len(errors),
    }


def _resolve_model_process_refs(payload: Any) -> list[dict[str, str]]:
    refs: list[dict[str, str]] = []
    _walk_model_process_refs(payload, "$", refs)
    deduped: dict[tuple[str, str], dict[str, str]] = {}
    for ref in refs:
        key = (ref.get("process_id", ""), ref.get("version", ""))
        if key[0]:
            deduped.setdefault(key, ref)
    return list(deduped.values())


def _walk_model_process_refs(value: Any, location: str, refs: list[dict[str, str]]) -> None:
    if isinstance(value, dict):
        ref = _dict_to_model_process_ref(value, location)
        if ref:
            refs.append(ref)
        for key, child in value.items():
            _walk_model_process_refs(child, f"{location}.{key}", refs)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _walk_model_process_refs(child, f"{location}[{index}]", refs)


def _dict_to_model_process_ref(value: dict[str, Any], location: str) -> dict[str, str] | None:
    ref_type = str(value.get("@type") or value.get("type") or "").lower()
    uri = str(value.get("@uri") or value.get("uri") or "")
    looks_like_process = (
        "process data set" in ref_type
        or location.endswith(".referenceToProcess")
        or "../processes/" in uri
        or "/processes/" in uri
        or "datasetdetail/process.xhtml" in uri
    )
    if not looks_like_process:
        return None
    process_id = str(
        value.get("@refObjectId")
        or value.get("refObjectId")
        or value.get("uuid")
        or value.get("@uuid")
        or _query_value(uri, "uuid")
        or _process_id_from_uri(uri)
        or ""
    )
    if not process_id:
        return None
    return {
        "process_id": process_id,
        "version": str(value.get("@version") or value.get("version") or _query_value(uri, "version") or ""),
        "uri": uri,
        "label": _localized_text(
            value.get("common:shortDescription")
            or value.get("shortDescription")
            or value.get("name"),
            "zh",
        )
        or _localized_text(
            value.get("common:shortDescription")
            or value.get("shortDescription")
            or value.get("name"),
            "en",
        ),
        "location": location,
    }


def _query_value(uri: str, key: str) -> str:
    match = re.search(rf"[?&]{re.escape(key)}=([^&#]+)", uri)
    return match.group(1) if match else ""


def _process_id_from_uri(uri: str) -> str:
    match = re.search(r"/processes/([^/?#]+?)(?:\.xml)?(?:[?#]|$)", uri)
    return match.group(1) if match else ""


def _safe_filename(value: str) -> str:
    return "".join(char if char.isalnum() or char in "._-" else "_" for char in str(value))[:120]


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _case_path_label(path: Path, root: Path) -> str:
    try:
        return str(Path(path).relative_to(root / "cases"))
    except ValueError:
        return str(path)
