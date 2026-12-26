"""Verified Social Work & Behavioral Psychology sources and MBA course alignment loader."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from backend.core.config import BASE_DIR, COURSE_ALIGNMENT_PATH, MANIFEST_PATH


def _resolve_local_file(local_file: str) -> Path:
    path = Path(local_file)
    if path.is_absolute():
        return path
    return BASE_DIR / path


@lru_cache(maxsize=1)
def load_sources_manifest() -> dict[str, Any]:
    """Load and validate sources_manifest.json, verifying every local_file exists under BASE_DIR."""
    if not MANIFEST_PATH.exists():
        raise FileNotFoundError(f"Sources manifest not found at: {MANIFEST_PATH}")
    with open(MANIFEST_PATH, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    sources = manifest.get("sources", [])
    missing_files: list[str] = []
    enriched_sources: list[dict[str, Any]] = []
    for entry in sources:
        item = dict(entry)
        local_rel = str(item.get("local_file", "")).strip()
        resolved = _resolve_local_file(local_rel) if local_rel else None
        exists = bool(resolved and resolved.exists() and resolved.is_file() and resolved.stat().st_size > 0)
        if not exists:
            missing_files.append(local_rel or item.get("source_id", "unknown"))
        item["local_file_exists"] = exists
        enriched_sources.append(item)

    if missing_files:
        raise FileNotFoundError(
            f"Verified local source file(s) missing on disk under {BASE_DIR}: {missing_files}"
        )

    manifest["sources"] = enriched_sources
    manifest["all_files_present"] = True
    return manifest


def get_all_sources() -> list[dict[str, Any]]:
    """Return all verified Social Work and Behavioral Psychology sources."""
    return list(load_sources_manifest().get("sources", []))


def get_source_by_id(source_id: str) -> dict[str, Any] | None:
    """Lookup a single verified source entry by source_id (e.g. 'SW-01', 'BP-02')."""
    target = str(source_id).strip().upper()
    for src in get_all_sources():
        if str(src.get("source_id", "")).strip().upper() == target:
            return src
    return None


def get_sources_by_domain(domain: str) -> list[dict[str, Any]]:
    """Filter verified sources by domain ('social_work' or 'behavioral_psychology')."""
    target = str(domain).strip().lower()
    return [
        src for src in get_all_sources() if str(src.get("domain", "")).strip().lower() == target
    ]


def verify_sources_integrity() -> dict[str, Any]:
    """Return verification summary confirming every manifest source exists under BASE_DIR."""
    manifest = load_sources_manifest()
    sources = manifest.get("sources", [])
    missing = [s.get("local_file", "") for s in sources if not s.get("local_file_exists", False)]
    return {
        "total_sources": len(sources),
        "social_work_count": sum(1 for s in sources if s.get("domain") == "social_work"),
        "behavioral_psychology_count": sum(
            1 for s in sources if s.get("domain") == "behavioral_psychology"
        ),
        "all_files_present": len(missing) == 0,
        "missing_files": missing,
    }


@lru_cache(maxsize=1)
def get_course_alignment() -> dict[str, Any]:
    """Load Dr. Sherif Tawfik's MBA AI course alignment matrix."""
    if not COURSE_ALIGNMENT_PATH.exists():
        raise FileNotFoundError(f"Course alignment JSON not found at: {COURSE_ALIGNMENT_PATH}")
    with open(COURSE_ALIGNMENT_PATH, "r", encoding="utf-8") as f:
        return json.load(f)
