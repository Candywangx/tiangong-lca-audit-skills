"""Narrow CFIA lookups for the reviewer. A matched label never establishes fitness."""

from __future__ import annotations

from collections import defaultdict
from functools import lru_cache
import json
from pathlib import Path
import re
import unicodedata

from .rule_catalog import DEFAULT_RULES_DIR


def _key(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).casefold())


@lru_cache(maxsize=2)
def _index(source: Path, modified_ns: int) -> tuple:
    """Keep systems separate. CPC and environmental compartments reuse numeric codes."""
    data = json.loads(source.read_text(encoding="utf-8"))
    by_path, labels = defaultdict(list), defaultdict(list)
    seen = set()
    for row in data["entries"]:
        kind, codes = row["kind"], row["classIdPath"]
        path, system = row["pathText"], row["classificationSystem"]
        key = kind, codes, path, system
        if key in seen:
            continue
        seen.add(key)
        result = {"codes": codes, "path": path, "system": system}
        by_path[kind, codes].append(result)
        labels[kind].append((_key(path.rsplit(" > ", 1)[-1]), _key(path), result))
    return data["generatedAtUtc"], by_path, labels


def classification_lookup(kind: str, codes: list[str], terms: list[str], *,
                          source: Path | None = None) -> dict:
    """Resolve the submitted path and search category labels, never historical examples."""
    file = source or DEFAULT_RULES_DIR.parent / "assets/taxonomies/cfia-category-taxonomy.json"
    scope = "process" if kind == "model" else kind
    result = {"source": file.name, "scope": scope, "submitted": codes,
              "status": "unavailable", "queries": []}
    try:
        generated, by_path, labels = _index(file, file.stat().st_mtime_ns)
        if not labels.get(scope):
            return result
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return result
    result.update(status="searched", generated_at=generated, exact=[], ancestor=[])
    for depth in range(len(codes), 0, -1):
        if paths := by_path.get((scope, " > ".join(codes[:depth]))):
            result["exact" if depth == len(codes) else "ancestor"] = [dict(row) for row in paths]
            break
    seen = set()
    for term in terms:
        needle = _key(term)
        if not needle or needle in seen:
            continue
        seen.add(needle)
        matches = []
        for leaf, path, candidate in labels[scope]:
            if needle in path:
                rank = 0 if needle == leaf else 1 if needle in leaf else 2
                matches.append((rank, candidate))
        matches.sort(key=lambda pair: (pair[0], len(pair[1]["path"]), pair[1]["codes"]))
        result["queries"].append({
            "term": term, "path_count": len(matches),
            "candidates": [dict(item, match=("leaf", "leaf_contains", "ancestor_contains")[rank])
                           for rank, item in matches[:8]],
        })
    return result
