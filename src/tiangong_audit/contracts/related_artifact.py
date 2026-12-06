"""Closure records for supplementary-material follow-ups.

The source manifest's ``related_artifact_requirements`` are regenerated from
the extracted text on every (re-)extraction, so closures cannot live there.
They are kept in ``source-checks/related-artifacts.json`` keyed by source
directory and reference text, and every closure needs its own evidence.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .evidence_ref import EvidenceReferenceError, resolve_evidence_ref

RELATED_ARTIFACTS_RELATIVE_PATH = "source-checks/related-artifacts.json"
RELATED_ARTIFACTS_SCHEMA_VERSION = "tiangong-audit-related-artifacts-v1"
RESOLUTION_STATUSES = ("resolved", "not_applicable", "unavailable")


def related_artifact_key(source_dir: str, reference: str) -> tuple[str, str]:
    return str(source_dir), " ".join(str(reference).split()).lower()


def resolution_errors(item: Any, *, case_root: Path) -> list[str]:
    """Evidence contract for one closure record."""

    if not isinstance(item, dict):
        return ["resolution must be an object"]
    errors = []
    for key in ("source_dir", "reference"):
        if not isinstance(item.get(key), str) or not item[key].strip():
            errors.append(f"{key} is required")
    status = item.get("status")
    if status not in RESOLUTION_STATUSES:
        errors.append(f"status must be one of {', '.join(RESOLUTION_STATUSES)}")
    if not isinstance(item.get("judgment"), str) or not item["judgment"].strip():
        errors.append("judgment is required to explain the closure")
    if status == "resolved":
        refs = item.get("evidence_refs")
        if not isinstance(refs, list) or not refs or not all(isinstance(ref, str) and ref.strip() for ref in refs):
            errors.append("resolved requires evidence_refs pointing at the obtained material or its checks")
        else:
            for ref in refs:
                try:
                    resolve_evidence_ref(ref, case_root=case_root)
                except EvidenceReferenceError as error:
                    errors.append(f"invalid evidence_ref {ref!r}: {error}")
    if status == "unavailable":
        fields = item.get("affected_fields")
        if not isinstance(fields, list) or not fields or not all(isinstance(field, str) and field.strip() for field in fields):
            errors.append("unavailable requires affected_fields listing the claims that depend on it")
    return errors
