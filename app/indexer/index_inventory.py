"""Inventory sizes for the four Metacode indexing pipelines.

Counts are the universe of each index, not the current phase queue.
`INCREMENTAL` and `BSL` reuse `get_statistics()`; `EMBEDDING` and
`OBJECT_SUMMARY` use cheap COUNT queries that match indexer scope
without the "still pending" filters.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from config import settings


logger = logging.getLogger(__name__)

CYPHER_EMBEDDING_ROUTINE_UNIVERSE = """
MATCH (r:Routine)
WHERE r.doc_description IS NOT NULL
  AND trim(r.doc_description) <> ""
  AND toLower(r.project_name) = toLower($project_name)
RETURN count(r) AS n
"""

CYPHER_EMBEDDING_METADATA_UNIVERSE = """
MATCH (m:MetadataObject)
WHERE (m.name IS NOT NULL OR m.`Синоним` IS NOT NULL
       OR m.`Комментарий` IS NOT NULL OR m.`Справка` IS NOT NULL
       OR m.`Пояснение` IS NOT NULL)
  AND toLower(m.project_name) = toLower($project_name)
RETURN count(m) AS n
"""


def _as_count(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def _count(session: Any, cypher: str, **params: Any) -> int:
    rec = session.run(cypher, **params).single()
    return int(rec["n"]) if rec else 0


def count_embedding_universe(
    driver: Any,
    *,
    project_name: str,
    include_routines: bool,
    include_metadata: bool,
) -> int:
    """Routines with docs and/or metadata objects with text, depending on flags."""
    if not include_routines and not include_metadata:
        return 0
    total = 0
    with driver.session(database=settings.neo4j_database) as session:
        if include_routines:
            total += _count(
                session, CYPHER_EMBEDDING_ROUTINE_UNIVERSE, project_name=project_name,
            )
        if include_metadata:
            total += _count(
                session, CYPHER_EMBEDDING_METADATA_UNIVERSE, project_name=project_name,
            )
    return total


def count_object_summary_universe(
    driver: Any,
    *,
    project_name: str,
    settings_obj: Any = None,
) -> int:
    """Eligible OBJECT_SUMMARY objects, including those that already have summaries."""
    from graphdb.object_summary_queries import (
        count_extension_universe,
        count_summary_universe,
    )
    from object_summary.constants import filter_supported_categories

    cfg = settings_obj or settings
    categories = filter_supported_categories(list(getattr(cfg, "object_summary_categories", None) or []))
    total = count_summary_universe(
        driver, project_name=project_name, categories=categories,
    )
    if not getattr(cfg, "object_summary_generate_for_extensions", False):
        return total
    ext_names = list(getattr(cfg, "object_summary_extension_names", None) or []) or ["*"]
    only_own = (getattr(cfg, "object_summary_extension_object_scope", None) or "own").lower() != "all"
    return total + count_extension_universe(
        driver,
        project_name=project_name,
        extension_names=ext_names,
        only_own=only_own,
        categories=categories,
    )


def collect_index_object_counts(
    driver: Any,
    stats: Dict[str, Any],
    settings_obj: Any = None,
) -> Dict[str, Optional[int]]:
    """Build `{INCREMENTAL, EMBEDDING, BSL, OBJECT_SUMMARY}` inventory counts."""
    cfg = settings_obj or settings
    project_name = getattr(cfg, "project_name", None) or ""
    counts: Dict[str, Optional[int]] = {
        "INCREMENTAL": _as_count((stats or {}).get("MetadataObject")),
        "EMBEDDING": None,
        "BSL": _as_count((stats or {}).get("Routine")),
        "OBJECT_SUMMARY": None,
    }
    if driver is None or not project_name:
        return counts
    try:
        counts["EMBEDDING"] = count_embedding_universe(
            driver,
            project_name=project_name,
            include_routines=bool(getattr(cfg, "enable_routine_description_embedding", False)),
            include_metadata=bool(getattr(cfg, "enable_metadata_description_embedding", False)),
        )
    except Exception:
        logger.exception("Failed to count EMBEDDING inventory")
    try:
        counts["OBJECT_SUMMARY"] = count_object_summary_universe(
            driver, project_name=project_name, settings_obj=cfg,
        )
    except Exception:
        logger.exception("Failed to count OBJECT_SUMMARY inventory")
    return counts
