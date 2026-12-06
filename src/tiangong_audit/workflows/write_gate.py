"""Shared preconditions for every command that writes to the Tiangong platform.

Writing is separate from judging (see platform-operations.md). These checks do
not make audit judgments; they only refuse writes whose target, duplicate gate,
dataset snapshot, formal report content or live platform state cannot be tied
to the current local case.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from tiangong_audit.case_store import CaseStore, CaseStoreError

from .model_review import dataset_snapshot_sha256
from .semantic_review import SEMANTIC_REVIEW_SCHEMA_VERSION, build_platform_result
from .title_duplicate import require_title_duplicate_clearance

SEMANTIC_REVIEW_RELATIVE_PATH = "reports/semantic-review.json"
APPROVED_CONCLUSIONS = frozenset({"approved", "pass", "passed", "通过"})
COMMENT_KEYS = ("conclusion", "summary", "findings", "auditor_notes")


class WritePreconditionError(ValueError):
    """A platform write would not be traceable to the current audit case."""


@dataclass(slots=True)
class WriteContext:
    manifest: Any
    case_root: Path
    snapshot_sha256: str
    semantic_review: dict[str, Any] | None
    basis: str = ""

    def summary(self) -> dict[str, Any]:
        return {
            "case_dir": self.manifest.case_dir,
            "dataset_id": self.manifest.dataset_id,
            "version": self.manifest.version,
            "dataset_snapshot_sha256": self.snapshot_sha256,
            "basis": self.basis,
        }


def is_approval(conclusion: Any) -> bool:
    return str(conclusion or "").strip().lower() in APPROVED_CONCLUSIONS


def comment_payload_from_result(result_data: dict[str, Any]) -> dict[str, Any]:
    """Build the canonical platform comment payload from a result JSON."""

    findings = []
    for index, finding in enumerate(result_data.get("findings", [])):
        if not isinstance(finding, dict):
            raise TypeError(f"findings[{index}] must be an object")
        findings.append(
            {
                "id": finding.get("id") or finding.get("rule_id") or f"finding_{index}",
                "severity": finding.get("severity", "manual_review"),
                "title": finding.get("title") or finding.get("rule_id") or f"Finding {index + 1}",
                "description": finding.get("description")
                or finding.get("judgment")
                or finding.get("evidence")
                or "",
                "evidence": finding.get("evidence", ""),
                "suggested_fix": finding.get("suggested_fix") or finding.get("suggestion"),
                "related_field": finding.get("related_field") or finding.get("location"),
                "tags": finding.get("tags", []),
            }
        )
    return {
        "conclusion": result_data["conclusion"],
        "summary": result_data["summary"],
        "findings": findings,
        "auditor_notes": result_data.get("auditor_notes"),
    }


def load_write_context(
    *, root: Path, store: CaseStore, review_id: str, batch_id: str | None = None,
) -> WriteContext:
    """Case, title-duplicate clearance and current snapshot shared by all writes."""

    try:
        manifest = store.get_case(review_id, batch_id=batch_id)
    except CaseStoreError as error:
        raise WritePreconditionError(
            f"平台写入需要本地审核案件，先运行 intake-review：{error}"
        ) from error
    case_root = Path(root) / "cases" / manifest.case_dir
    try:
        require_title_duplicate_clearance(
            case_root, manifest.dataset_id, manifest.version, manifest.dataset_type
        )
    except (ValueError, OSError, json.JSONDecodeError) as error:
        raise WritePreconditionError(f"题目查重关卡未通过，停止写入：{error}") from error
    raw_path = case_root / "snapshots" / "dataset.raw.json"
    try:
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise WritePreconditionError(f"无法读取当前数据集快照：{error}") from error
    semantic = None
    semantic_path = case_root / SEMANTIC_REVIEW_RELATIVE_PATH
    if semantic_path.exists():
        try:
            semantic = json.loads(semantic_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise WritePreconditionError(f"正式审核报告无法读取：{error}") from error
    return WriteContext(
        manifest=manifest,
        case_root=case_root,
        snapshot_sha256=dataset_snapshot_sha256(raw),
        semantic_review=semantic if isinstance(semantic, dict) else None,
    )


def require_current_report(context: WriteContext) -> dict[str, Any]:
    """The formal report must describe this case's current dataset snapshot."""

    semantic = context.semantic_review
    if semantic is None:
        raise WritePreconditionError("缺少正式审核报告，先完成审核并运行 semantic-review")
    if semantic.get("schema_version") != SEMANTIC_REVIEW_SCHEMA_VERSION:
        raise WritePreconditionError(
            f"正式审核报告 schema_version 须为 {SEMANTIC_REVIEW_SCHEMA_VERSION}"
        )
    manifest = context.manifest
    for key, expected in (
        ("review_task_id", manifest.review_id),
        ("dataset_id", manifest.dataset_id),
        ("version", manifest.version),
    ):
        if str(semantic.get(key) or "") != str(expected or ""):
            raise WritePreconditionError(f"正式审核报告的 {key} 与当前案件不一致")
    if semantic.get("dataset_snapshot_sha256") != context.snapshot_sha256:
        raise WritePreconditionError(
            "正式审核报告基于旧的数据集快照；数据已变化，须重新复核并运行 semantic-review"
        )
    return semantic


def require_approvable(semantic: dict[str, Any]) -> None:
    if semantic.get("conclusion") != "通过":
        raise WritePreconditionError(
            f"正式审核报告结论为“{semantic.get('conclusion') or '-'}”，不能写入通过结论"
        )
    completeness = semantic.get("audit_completeness") or {}
    if not completeness.get("complete"):
        missing = "、".join(str(item) for item in completeness.get("missing") or []) or "未说明"
        raise WritePreconditionError(f"核心审核尚未完成，不能写入通过结论：{missing}")


def require_result_write(
    *,
    root: Path,
    store: CaseStore,
    review_id: str,
    batch_id: str | None,
    result_data: dict[str, Any],
) -> WriteContext:
    """Preconditions for writing a semantic-review platform result file."""

    result_review_id = str(result_data.get("review_task_id") or "")
    if not result_review_id:
        raise WritePreconditionError("结果文件缺少 review_task_id")
    if result_review_id != review_id:
        raise WritePreconditionError(
            f"结果文件属于任务 {result_review_id}，不能写入任务 {review_id}"
        )
    context = load_write_context(root=root, store=store, review_id=review_id, batch_id=batch_id)
    manifest = context.manifest
    if str(result_data.get("dataset_id") or "") != manifest.dataset_id:
        raise WritePreconditionError("结果文件的 dataset_id 与当前案件不一致")
    if "version" in result_data and str(result_data.get("version") or "") != manifest.version:
        raise WritePreconditionError("结果文件的 version 与当前案件不一致")
    if result_data.get("dataset_snapshot_sha256") != context.snapshot_sha256:
        raise WritePreconditionError(
            "结果文件未绑定当前数据集快照（缺少或不一致的 dataset_snapshot_sha256）；"
            "请使用最新 semantic-review 生成的 audit-result.platform.json"
        )
    semantic = require_current_report(context)
    try:
        expected_platform = build_platform_result(semantic)
        expected_comment = comment_payload_from_result(expected_platform)
    except (KeyError, TypeError, ValueError) as error:
        raise WritePreconditionError(
            f"正式审核报告结构不完整，无法校验写入内容：{error}；请重新运行 semantic-review"
        ) from error
    try:
        actual_comment = comment_payload_from_result(result_data)
    except (KeyError, TypeError, ValueError) as error:
        raise WritePreconditionError(f"结果文件缺少必需的写入内容：{error}") from error
    if actual_comment["conclusion"] != expected_comment["conclusion"]:
        raise WritePreconditionError("结果文件的结论与正式审核报告不一致")
    mismatched = [
        key for key in COMMENT_KEYS
        if actual_comment.get(key) != expected_comment.get(key)
    ]
    if mismatched:
        raise WritePreconditionError(
            "结果文件内容与正式审核报告不一致（"
            + "、".join(mismatched)
            + "）；请使用最新 semantic-review 生成的 audit-result.platform.json"
        )
    if is_approval(result_data.get("conclusion")):
        require_approvable(semantic)
    context.basis = "semantic_review_report"
    return context


def verify_live_platform_target(
    *,
    review_api: Any,
    dataset_api: Any,
    review_id: str,
    context: WriteContext,
) -> dict[str, Any]:
    """Re-read the live task and dataset on platform before executing a write.

    Stops any write if the platform task moved to another version or the
    dataset content changed after the local intake/review snapshot was taken.
    """

    manifest = context.manifest
    task = review_api.get_task(review_id)
    if not isinstance(task, dict):
        raise WritePreconditionError(f"平台任务 {review_id} 读回格式无效，无法核对写入目标")
    live_dataset_id = str(task.get("data_id") or task.get("dataset_id") or "")
    live_version = str(task.get("data_version") or task.get("version") or "")
    if not live_dataset_id or not live_version:
        raise WritePreconditionError(
            f"平台任务 {review_id} 缺少 data_id 或 data_version，无法核对写入目标"
        )
    if (live_dataset_id, live_version) != (manifest.dataset_id, manifest.version):
        raise WritePreconditionError(
            "平台任务目标已变更，与本地已审案件不一致："
            f"{live_dataset_id}@{live_version} != {manifest.dataset_id}@{manifest.version}；"
            "请重新运行 intake-review 并复核"
        )
    task_json = task.get("json") if isinstance(task.get("json"), dict) else {}
    task_data = task_json.get("data") if isinstance(task_json.get("data"), dict) else {}
    table = task_data.get("table")
    if table == "lifecyclemodels" or (not table and manifest.dataset_type == "model"):
        live_dataset = dataset_api.get_model(live_dataset_id, live_version)
    elif table == "processes" or (not table and manifest.dataset_type == "process"):
        live_dataset = dataset_api.get_process(live_dataset_id, live_version)
    else:
        resolved = dataset_api.resolve_dataset(live_dataset_id, live_version)
        live_dataset = resolved.get("data") if isinstance(resolved, dict) else None
    if not isinstance(live_dataset, dict):
        raise WritePreconditionError("平台实时数据集读回格式无效，无法核对内容指纹")
    live_sha256 = dataset_snapshot_sha256(live_dataset)
    if live_sha256 != context.snapshot_sha256:
        raise WritePreconditionError(
            "平台数据集内容已变化，与本地已审快照不一致；请重新运行 intake-review 并复核"
        )
    return {
        "task_id": review_id,
        "dataset_id": live_dataset_id,
        "version": live_version,
        "dataset_snapshot_sha256": live_sha256,
    }


def require_pass_flow_write(
    *,
    root: Path,
    store: CaseStore,
    review_id: str,
    batch_id: str | None,
    human_confirmed_by: str | None = None,
) -> WriteContext:
    """Preconditions for the fixed pass flows (report source + draft).

    The pass decision comes either from a current formal report concluding
    “通过” with a complete core review, or from a named human reviewer who has
    judged the data as passing; the flow itself never creates that decision.
    """

    context = load_write_context(root=root, store=store, review_id=review_id, batch_id=batch_id)
    reviewer = str(human_confirmed_by or "").strip()
    if reviewer:
        context.basis = f"human_confirmed_pass:{reviewer}"
        return context
    require_approvable(require_current_report(context))
    context.basis = "semantic_review_report"
    return context
