"""In-process status registry for Metacode indexing pipelines.

The public snapshot is intentionally small and safe for an unauthenticated
HTTP endpoint.  Writers pass symbolic note/error codes; arbitrary exception
text, paths, qualified names and provider responses are never published.
"""
from __future__ import annotations

import copy
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Union

from config import settings


PIPELINES = ("INCREMENTAL", "EMBEDDING", "BSL", "OBJECT_SUMMARY")

_PHASES = {
    "INCREMENTAL": frozenset(
        {"PREFLIGHT", "SCAN", "METADATA", "XML", "ARTIFACTS", "FINALIZE"}
    ),
    "EMBEDDING": frozenset({"PREFLIGHT", "ROUTINE", "METADATA"}),
    "BSL": frozenset({"DISCOVERY", "A", "B", "FINALIZE"}),
    "OBJECT_SUMMARY": frozenset({"S0", "S1", "S2", "MANUAL"}),
}

_NOTES = {
    "incremental_preflight": "проверка готовности инкрементальной загрузки",
    "incremental_scan": "поиск изменённых файлов",
    "incremental_metadata": "синхронизация метаданных",
    "incremental_xml": "сверка XML",
    "incremental_artifacts": "синхронизация артефактов",
    "incremental_finalize": "проверка результата прохода",
    "blocked_by_incremental": "не запущено: ошибка INCREMENTAL",
    "embedding_preflight": "проверка сервиса эмбеддингов",
    "embedding_routine": "эмбеддинги описаний процедур",
    "embedding_metadata": "эмбеддинги описаний объектов метаданных",
    "bsl_discovery": "поиск процедур BSL",
    "bsl_phase_a": "построение индекса RLM",
    "bsl_phase_b": "построение векторного индекса",
    "bsl_rlm_available": "индекс RLM доступен, векторная фаза не завершена",
    "bsl_finalize": "проверка готовности индекса BSL",
    "object_s0": "сверка сохранённых сводок",
    "object_s1": "генерация сводок LLM",
    "object_s1_manual": "генерация S1 доступна только вручную",
    "object_s2": "эмбеддинги сводок",
    "object_s2_manual": "эмбеддинги сводок; S1 доступна только вручную",
    "object_s2_batch": "обработана ограниченная порция очереди S2",
    "object_manual": "ручная обработка одной сводки",
}

_ERROR_CODES = frozenset(
    {
        "validation_failed",
        "preflight_failed",
        "provider_unavailable",
        "missing_index",
        "partial_failure",
        "worker_failed",
        "unexpected_error",
        "batch_incomplete",
        "configuration_error",
        "storage_error",
    }
)

_TERMINAL_STATUSES = frozenset({"completed", "failed"})
_DISABLED_NOTES = {
    "INCREMENTAL": "выключено: INCREMENTAL_LOADING_ENABLED=false",
    "EMBEDDING": "выключено: оба флага embedding=false",
    "BSL": "выключено: ENABLE_BSL_CODE_SEARCH=false",
    "OBJECT_SUMMARY": "выключено: OBJECT_SUMMARY_ENABLED=false",
}
_UNSET = object()


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _nonnegative_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _safe_phase(pipeline: str, phase: Any) -> str:
    value = str(phase or "").strip().upper()
    return value if value in _PHASES[pipeline] else ""


def _safe_note(note: Any) -> str:
    return _NOTES.get(str(note or "").strip(), "")


def _safe_error_code(error_code: Any) -> str:
    value = str(error_code or "").strip().lower()
    return value if value in _ERROR_CODES else ""


def _pipeline_name(pipeline: Any) -> str:
    value = str(getattr(pipeline, "value", pipeline) or "").strip().upper()
    if value not in PIPELINES:
        raise ValueError(f"Unknown indexing pipeline: {value!r}")
    return value


def _enabled_from_settings(settings_obj: Any) -> Dict[str, bool]:
    return {
        "INCREMENTAL": bool(
            getattr(settings_obj, "incremental_loading_enabled", False)
        ),
        "EMBEDDING": bool(
            getattr(settings_obj, "enable_routine_description_embedding", False)
            or getattr(
                settings_obj, "enable_metadata_description_embedding", False
            )
        ),
        "BSL": bool(getattr(settings_obj, "enable_bsl_code_search", False)),
        "OBJECT_SUMMARY": bool(
            getattr(settings_obj, "object_summary_enabled", False)
        ),
    }


@dataclass(frozen=True)
class _PipelineState:
    generation: int
    status: str
    phase: str = ""
    done: int = 0
    total: Optional[int] = None
    failed: int = 0
    deferred: int = 0
    note: str = ""
    error_code: str = ""
    started_at: Optional[str] = None
    updated_at: Optional[str] = None
    finished_at: Optional[str] = None


_lock = threading.RLock()
_generation_counters = {pipeline: 0 for pipeline in PIPELINES}
_states: Dict[str, _PipelineState] = {}
_public_snapshot: Dict[str, Any] = {}
_next_incremental_at: Optional[str] = None


def _public_state(pipeline: str, state: _PipelineState) -> Dict[str, Any]:
    total_known = state.total is not None
    progress = ""
    if state.phase:
        denominator = str(state.total) if total_known else "?"
        display_phase = (
            f"Phase {state.phase}"
            if pipeline == "BSL" and state.phase in {"A", "B"}
            else state.phase
        )
        progress = f"{display_phase} {state.done}/{denominator}"
    return {
        "status": state.status,
        "phase": state.phase,
        "done": state.done,
        "total": state.total,
        "total_known": total_known,
        "progress": progress,
        "note": state.note,
        "failed": state.failed,
        "deferred": state.deferred,
        "error_code": state.error_code,
        "started_at": state.started_at,
        "updated_at": state.updated_at,
        "finished_at": state.finished_at,
    }


def _rebuild_snapshot_locked() -> None:
    global _public_snapshot
    tasks = {
        pipeline: _public_state(pipeline, _states[pipeline])
        for pipeline in PIPELINES
    }
    snapshot: Dict[str, Any] = {
        "any_running": any(item["status"] == "running" for item in tasks.values()),
        "background_tasks": tasks,
    }
    if _next_incremental_at:
        snapshot["next_incremental_at"] = _next_incremental_at
    _public_snapshot = snapshot


def set_next_incremental_at(value: Optional[Union[str, datetime]]) -> None:
    """Publish or clear the next scheduled INCREMENTAL cycle (UTC ISO)."""
    global _next_incremental_at
    text = None
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        text = moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    elif value not in (None, ""):
        text = str(value).strip() or None
    with _lock:
        _next_incremental_at = text
        _rebuild_snapshot_locked()


def init_from_settings(settings_obj: Any = settings) -> None:
    """Reset all four pipelines from feature flags before workers are started."""
    enabled = _enabled_from_settings(settings_obj)
    now = _now_iso()
    global _next_incremental_at
    with _lock:
        for pipeline in PIPELINES:
            # Invalidate writers left over from an earlier initialization.
            _generation_counters[pipeline] += 1
            _states[pipeline] = _PipelineState(
                generation=_generation_counters[pipeline],
                status="pending" if enabled[pipeline] else "skipped",
                note="" if enabled[pipeline] else _DISABLED_NOTES[pipeline],
                updated_at=now,
            )
        _next_incremental_at = None
        _rebuild_snapshot_locked()


def begin(
    pipeline: Any,
    phase: Any,
    note: Any = "",
    *,
    done: int = 0,
    total: Optional[int] = None,
    failed: int = 0,
    deferred: int = 0,
) -> int:
    """Start a new pass and return the generation token for later writes."""
    name = _pipeline_name(pipeline)
    now = _now_iso()
    safe_total = None if total is None else _nonnegative_int(total)
    safe_done = _nonnegative_int(done)
    if safe_total is not None:
        safe_done = min(safe_done, safe_total)
    with _lock:
        _generation_counters[name] += 1
        generation = _generation_counters[name]
        _states[name] = _PipelineState(
            generation=generation,
            status="running",
            phase=_safe_phase(name, phase),
            done=safe_done,
            total=safe_total,
            failed=_nonnegative_int(failed),
            deferred=_nonnegative_int(deferred),
            note=_safe_note(note),
            started_at=now,
            updated_at=now,
        )
        _rebuild_snapshot_locked()
        return generation


def update(
    pipeline: Any,
    generation: int,
    *,
    phase: Any = None,
    done: Optional[int] = None,
    total: Any = _UNSET,
    failed: Optional[int] = None,
    deferred: Optional[int] = None,
    note: Any = None,
) -> bool:
    """Update the active pass; return False for a stale generation."""
    name = _pipeline_name(pipeline)
    with _lock:
        current = _states[name]
        if current.generation != generation or current.status != "running":
            return False
        next_total = (
            current.total
            if total is _UNSET
            else (None if total is None else _nonnegative_int(total))
        )
        next_done = current.done if done is None else _nonnegative_int(done)
        if next_total is not None:
            next_done = min(next_done, next_total)
        _states[name] = replace(
            current,
            phase=current.phase if phase is None else _safe_phase(name, phase),
            done=next_done,
            total=next_total,
            failed=(
                current.failed if failed is None else _nonnegative_int(failed)
            ),
            deferred=(
                current.deferred
                if deferred is None
                else _nonnegative_int(deferred)
            ),
            note=current.note if note is None else _safe_note(note),
            updated_at=_now_iso(),
        )
        _rebuild_snapshot_locked()
        return True


def finish(
    pipeline: Any,
    generation: int,
    status: str,
    error_code: Any = "",
    *,
    phase: Any = None,
    done: Optional[int] = None,
    total: Any = _UNSET,
    failed: Optional[int] = None,
    deferred: Optional[int] = None,
    note: Any = None,
) -> bool:
    """Finish the active pass, enforcing truthful ``completed`` semantics."""
    name = _pipeline_name(pipeline)
    requested_status = str(status or "").strip().lower()
    with _lock:
        current = _states[name]
        if current.generation != generation or current.status != "running":
            return False
        if requested_status not in _TERMINAL_STATUSES:
            raise ValueError(
                f"Invalid terminal indexing status: {requested_status!r}"
            )

        next_total = (
            current.total
            if total is _UNSET
            else (None if total is None else _nonnegative_int(total))
        )
        next_done = current.done if done is None else _nonnegative_int(done)
        if next_total is not None:
            next_done = min(next_done, next_total)
        next_failed = (
            current.failed if failed is None else _nonnegative_int(failed)
        )
        next_deferred = (
            current.deferred
            if deferred is None
            else _nonnegative_int(deferred)
        )

        final_status = requested_status
        safe_error = _safe_error_code(error_code)
        if requested_status == "completed" and (
            next_total is None
            or next_done != next_total
            or next_failed
            or next_deferred
        ):
            final_status = "failed"
            safe_error = "partial_failure"

        now = _now_iso()
        _states[name] = replace(
            current,
            status=final_status,
            phase=current.phase if phase is None else _safe_phase(name, phase),
            done=next_done,
            total=next_total,
            failed=next_failed,
            deferred=next_deferred,
            note=current.note if note is None else _safe_note(note),
            error_code=safe_error,
            updated_at=now,
            finished_at=now,
        )
        _rebuild_snapshot_locked()
        return True


def _attach_object_counts(payload: Dict[str, Any]) -> None:
    """Copy cached inventory onto each pipeline. Never queries Neo4j."""
    tasks = payload.get("background_tasks")
    if not isinstance(tasks, dict):
        return
    counts: Dict[str, Any] = {}
    try:
        from console.cache import get_stats_cache

        cache = get_stats_cache()
        raw = cache.get("index_object_counts") if isinstance(cache, dict) else None
        if isinstance(raw, dict):
            counts = raw
    except Exception:
        counts = {}
    for pipeline in PIPELINES:
        task = tasks.get(pipeline)
        if not isinstance(task, dict):
            continue
        value = counts.get(pipeline)
        if isinstance(value, bool) or value is None:
            task["object_count"] = None
            continue
        try:
            task["object_count"] = max(0, int(value))
        except (TypeError, ValueError):
            task["object_count"] = None


def build_status_payload() -> Dict[str, Any]:
    """Return an isolated O(1) snapshot; no database or filesystem reads."""
    with _lock:
        payload = copy.deepcopy(_public_snapshot)
    _attach_object_counts(payload)
    return payload


# Give direct imports a useful snapshot; run_server calls this again before it
# starts any worker thread, invalidating any earlier generation.
init_from_settings()


__all__ = [
    "PIPELINES",
    "begin",
    "build_status_payload",
    "finish",
    "init_from_settings",
    "set_next_incremental_at",
    "update",
]
