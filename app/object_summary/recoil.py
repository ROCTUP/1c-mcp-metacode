"""Object-summary reconciliation after incremental metadata cycles.

The scheduled pass is deliberately narrow: it never runs global S0, keeps
create and refresh queues finite, persists retry decisions in incremental
SQLite and opens a channel-wide circuit breaker for provider/account failures.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Literal, Optional

from config import settings
from graphdb import object_summary_queries as q
from incremental.state import IncrementalLoadingState
from mcpsrv import index_status
from object_summary import storage as os_storage
from object_summary.constants import filter_supported_categories
from object_summary.coordinator import current_owner, release, try_acquire


logger = logging.getLogger(__name__)

HASH_BASELINE_VERSION = 2
_GLOBAL_FAILURES = frozenset({"billing", "auth", "provider", "configuration"})


@dataclass
class SummaryCandidate:
    qualified_name: str
    action: Literal["create", "refresh"]
    source_type: str
    target_hash: str


@dataclass
class SummaryPassStats:
    baseline_scanned: int = 0
    hash_backfilled: int = 0
    hash_missing_skipped: int = 0
    profile_policy_backfilled: int = 0
    profile_policy_missing_skipped: int = 0
    integrity_skipped: int = 0
    create_queued: int = 0
    refresh_queued: int = 0
    succeeded: int = 0
    failed: int = 0
    deferred: int = 0
    retry_blocked: int = 0
    channel_paused: bool = False


def _categories() -> set[str]:
    return set(filter_supported_categories(list(settings.object_summary_categories or [])))


def _report_qn_scopes(report: Any) -> Dict[str, str]:
    result: Dict[str, str] = {}

    def _visit(item: Any) -> None:
        source_type = str(getattr(item, "source_type", "") or settings.metadata_source)
        for qn in list(getattr(item, "added_qns", []) or []) + list(
            getattr(item, "changed_qns", []) or []
        ):
            if qn:
                result[str(qn)] = source_type
        for sub in (getattr(item, "extension_reports", {}) or {}).values():
            _visit(sub)

    if report is not None:
        _visit(report)
    return result


def _read_meta_for_row(row: Dict[str, Any]) -> tuple[Optional[Path], Optional[dict]]:
    raw_path = row.get("object_summary_path") or row.get("path")
    if not raw_path:
        return None, None
    summary_path = Path(str(raw_path))
    meta_path = summary_path.with_name(os_storage.META_FILE)
    if not summary_path.is_file() or not meta_path.is_file():
        return meta_path, None
    meta = os_storage.read_json(meta_path)
    return meta_path, meta if isinstance(meta, dict) else None


def _read_profile_size_policy(profile_path: Path) -> Optional[str]:
    """Read the exact generation policy from TOON or JSON fallback profile."""
    try:
        text = profile_path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r"(?m)^size_policy:\s*(small|medium|large)\s*$", text)
    if match:
        return match.group(1)
    try:
        payload = json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    value = payload.get("size_policy") if isinstance(payload, dict) else None
    return str(value) if value in {"small", "medium", "large"} else None


def _lookup_hash(
    state: IncrementalLoadingState, qn: str, preferred_source_type: Optional[str] = None,
) -> Optional[tuple[str, str]]:
    try:
        return state.get_object_hash_by_qn(
            qn, preferred_source_type=preferred_source_type,
        )
    except Exception:
        logger.exception("object_summary hash lookup failed: qn=%s", qn)
        return None


def run_hash_baseline(
    driver, state: IncrementalLoadingState, *, stats: Optional[SummaryPassStats] = None,
) -> SummaryPassStats:
    """Migrate current hash and profile policy into valid active meta.json files."""
    totals = stats or SummaryPassStats()
    batch_size = max(1, int(settings.object_summary_reconcile_batch_size or 500))
    for row in q.list_objects_with_summary_path(
        driver, project_name=state.project_name, batch_size=batch_size,
    ):
        totals.baseline_scanned += 1
        meta_path, meta = _read_meta_for_row(row)
        if meta_path is None or meta is None:
            totals.integrity_skipped += 1
            logger.warning(
                "Object summary hash baseline integrity_skipped: qn=%s",
                row.get("qualified_name"),
            )
            continue
        qn = str(row.get("qualified_name") or "")
        updated = dict(meta)
        if not str(meta.get("object_hash") or ""):
            resolved = _lookup_hash(state, qn)
            if resolved is None:
                totals.hash_missing_skipped += 1
                logger.warning("Object summary hash_missing_skipped: qn=%s", qn)
            else:
                source_type, object_hash = resolved
                updated["object_hash"] = object_hash
                updated["object_hash_source_type"] = source_type
                updated["object_hash_baseline"] = "accepted_current_state"
                totals.hash_backfilled += 1
                logger.info(
                    "Object summary hash_backfilled: qn=%s source_type=%s",
                    qn, source_type,
                )
        if not str(meta.get("profile_size_policy") or ""):
            policy = _read_profile_size_policy(
                meta_path.with_name(os_storage.PROFILE_FILE)
            )
            if policy is None:
                totals.profile_policy_missing_skipped += 1
                logger.warning(
                    "Object summary profile_policy_missing_skipped: qn=%s", qn,
                )
            else:
                updated["profile_size_policy"] = policy
                totals.profile_policy_backfilled += 1
        if updated != meta:
            os_storage.atomic_write_json(meta_path, updated)
    state.mark_object_summary_hash_baseline_complete(
        version=HASH_BASELINE_VERSION,
        stats={
            "scanned": totals.baseline_scanned,
            "backfilled": totals.hash_backfilled,
            "hash_missing_skipped": totals.hash_missing_skipped,
            "profile_policy_backfilled": totals.profile_policy_backfilled,
            "profile_policy_missing_skipped": totals.profile_policy_missing_skipped,
            "integrity_skipped": totals.integrity_skipped,
        },
    )
    logger.info(
        "Object summary hash baseline complete: scanned=%d backfilled=%d "
        "hash_missing_skipped=%d profile_policy_backfilled=%d "
        "profile_policy_missing_skipped=%d integrity_skipped=%d llm=0",
        totals.baseline_scanned,
        totals.hash_backfilled,
        totals.hash_missing_skipped,
        totals.profile_policy_backfilled,
        totals.profile_policy_missing_skipped,
        totals.integrity_skipped,
    )
    return totals


def _candidate_allowed(
    state: IncrementalLoadingState, candidate: SummaryCandidate, *, now: int,
) -> bool:
    retry = state.get_object_summary_retry(
        source_type=candidate.source_type,
        object_qn=candidate.qualified_name,
        target_hash=candidate.target_hash,
    )
    if not retry:
        return True
    if retry.get("status") == "blocked":
        logger.warning(
            "Object summary retry_blocked: qn=%s target_hash=%s failures=%s",
            candidate.qualified_name,
            candidate.target_hash,
            retry.get("failure_count"),
        )
        return False
    next_retry_at = retry.get("next_retry_at")
    return next_retry_at is None or int(next_retry_at) <= now


def _reconcile_rows(
    driver,
    state: IncrementalLoadingState,
    qn_scopes: Dict[str, str],
    *,
    stats: SummaryPassStats,
) -> List[SummaryCandidate]:
    rows = q.get_generation_objects_by_qns(
        driver,
        project_name=state.project_name,
        qualified_names=qn_scopes,
    )
    categories = _categories()
    refresh: List[SummaryCandidate] = []
    for row in rows:
        qn = str(row.get("qualified_name") or "")
        if row.get("category") not in categories:
            continue
        is_extension = "$ext$" in str(row.get("config_name") or "")
        if is_extension and not settings.object_summary_generate_for_extensions:
            continue
        if not row.get("object_summary_path"):
            continue
        resolved = _lookup_hash(state, qn, qn_scopes.get(qn))
        if resolved is None:
            stats.hash_missing_skipped += 1
            continue
        source_type, current_hash = resolved
        meta_path, meta = _read_meta_for_row(row)
        if meta_path is None or meta is None:
            stats.integrity_skipped += 1
            continue
        stored_hash = str(meta.get("object_hash") or "")
        if not stored_hash:
            # Blind acceptance is allowed only in the explicit one-time
            # run_hash_baseline migration. Afterwards a missing hash is
            # unverified state: refresh it when enabled, never mark it fresh.
            if settings.object_summary_regenerate_on_object_change:
                candidate = SummaryCandidate(
                    qualified_name=qn,
                    action="refresh",
                    source_type=source_type,
                    target_hash=current_hash,
                )
                refresh.append(candidate)
                stats.refresh_queued += 1
                logger.info(
                    "Object summary hash_missing_refresh_queued: qn=%s new_hash=%s",
                    qn, current_hash,
                )
            else:
                stats.hash_missing_skipped += 1
            continue
        if (
            stored_hash != current_hash
            and settings.object_summary_regenerate_on_object_change
        ):
            candidate = SummaryCandidate(
                qualified_name=qn,
                action="refresh",
                source_type=source_type,
                target_hash=current_hash,
            )
            refresh.append(candidate)
            stats.refresh_queued += 1
            logger.info(
                "Object summary stale_refresh_queued: qn=%s old_hash=%s new_hash=%s",
                qn, stored_hash, current_hash,
            )
    return refresh


def _collect_create_candidates(
    driver,
    state: IncrementalLoadingState,
    *,
    limit: int,
    stats: SummaryPassStats,
) -> List[SummaryCandidate]:
    categories = sorted(_categories())
    rows = q.list_generation_candidates(
        driver,
        project_name=state.project_name,
        categories=categories,
        limit=limit,
    )
    if settings.object_summary_generate_for_extensions and len(rows) < limit:
        ext_names = list(settings.object_summary_extension_names or []) or ["*"]
        only_own = (settings.object_summary_extension_object_scope or "own").lower() != "all"
        rows.extend(
            q.list_extension_objects(
                driver,
                project_name=state.project_name,
                extension_names=ext_names,
                only_own=only_own,
                categories=categories,
                limit=limit - len(rows),
            )
        )
    result: List[SummaryCandidate] = []
    for row in rows:
        qn = str(row.get("qualified_name") or "")
        resolved = _lookup_hash(state, qn)
        if resolved is None:
            stats.hash_missing_skipped += 1
            logger.warning(
                "Object summary create skipped without object hash: qn=%s", qn,
            )
            continue
        source_type, target_hash = resolved
        result.append(
            SummaryCandidate(
                qualified_name=qn,
                action="create",
                source_type=source_type,
                target_hash=target_hash,
            )
        )
        stats.create_queued += 1
        logger.info("Object summary create_queued: qn=%s", qn)
    return result


def _merge_due_retries(
    driver,
    state: IncrementalLoadingState,
    candidates: Dict[str, SummaryCandidate],
    *,
    limit: int,
) -> None:
    due = state.list_due_object_summary_retries(limit=limit)
    if not due:
        return
    rows = q.get_generation_objects_by_qns(
        driver,
        project_name=state.project_name,
        qualified_names=[item["object_qn"] for item in due],
    )
    rows_by_qn = {str(row["qualified_name"]): row for row in rows}
    for item in due:
        qn = str(item["object_qn"])
        row = rows_by_qn.get(qn)
        if row is None:
            state.clear_object_summary_retry(object_qn=qn)
            continue
        resolved = _lookup_hash(state, qn, str(item["source_type"]))
        if resolved is None:
            continue
        source_type, current_hash = resolved
        if current_hash != str(item["target_hash"]):
            state.clear_object_summary_retry(object_qn=qn)
            continue
        action: Literal["create", "refresh"] = (
            "create" if not row.get("object_summary_path") else str(item["action"])
        )  # type: ignore[assignment]
        candidates.setdefault(
            qn,
            SummaryCandidate(
                qualified_name=qn,
                action=action,
                source_type=source_type,
                target_hash=current_hash,
            ),
        )


def _process_candidates(
    driver,
    state: IncrementalLoadingState,
    candidates: Iterable[SummaryCandidate],
    *,
    stats: SummaryPassStats,
    max_objects: int,
    status_generation: Optional[int] = None,
    status_total: Optional[int] = None,
    embedding_availability=None,
) -> None:
    from graphdb.object_summary_pipeline import run_single_object_summary_job

    succeeded_before = stats.succeeded
    failed_before = stats.failed
    deferred_before = stats.deferred
    now = int(time.time())
    allowed = [
        candidate
        for candidate in candidates
        if _candidate_allowed(state, candidate, now=now)
    ]
    if status_total is not None:
        stats.deferred += max(0, status_total - len(allowed))
    # Persist the whole finite refresh snapshot before spending. If the pass is
    # capped or a channel error aborts it, unprocessed QNs remain due next cycle.
    for candidate in allowed:
        state.queue_object_summary_retry(
            source_type=candidate.source_type,
            object_qn=candidate.qualified_name,
            target_hash=candidate.target_hash,
            action=candidate.action,
            next_retry_at=now,
            now=now,
        )

    pause = state.get_object_summary_channel_pause()
    probe_mode = bool(pause)
    if pause and int(pause.get("next_probe_at") or 0) > now:
        stats.channel_paused = True
        stats.deferred += len(allowed)
        logger.warning(
            "Object summary channel paused: reason=%s next_probe_at=%s",
            pause.get("reason"), pause.get("next_probe_at"),
        )
        return

    filtered = allowed[: max(1, int(max_objects))]
    if probe_mode:
        filtered = filtered[:1]
    stats.deferred += max(0, len(allowed) - len(filtered))

    def _publish_progress() -> None:
        if status_generation is None:
            return
        total = len(allowed) if status_total is None else status_total
        terminal = min(
            total,
            (stats.succeeded - succeeded_before)
            + (stats.failed - failed_before)
            + (stats.deferred - deferred_before),
        )
        index_status.update(
            "OBJECT_SUMMARY",
            status_generation,
            phase="S1",
            note="object_s1",
            done=terminal,
            total=total,
            failed=stats.failed,
            deferred=stats.deferred,
        )

    generated_qns: List[str] = []
    for candidate in filtered:
        result = run_single_object_summary_job(
            driver,
            project_name=state.project_name,
            qualified_name=candidate.qualified_name,
            action=candidate.action,
            expected_object_hash=candidate.target_hash or None,
            expected_source_type=candidate.source_type,
            incremental_state=state,
            max_attempts_override=1,
            embed=False,
            acquire_coordinator=False,
        )
        if result.ok:
            generated_qns.append(candidate.qualified_name)
            stats.succeeded += 1
            state.clear_object_summary_retry(object_qn=candidate.qualified_name)
            if probe_mode:
                state.clear_object_summary_channel_pause()
                probe_mode = False
                logger.info("Object summary channel pause cleared after successful probe")
            _publish_progress()
            continue

        error_class = str(result.error_class or "object")
        error = str(result.error or "summary_generation_failed")
        if error_class == "changed":
            state.clear_object_summary_retry(object_qn=candidate.qualified_name)
            logger.info(
                "Object summary candidate changed during generation; deferred: qn=%s",
                candidate.qualified_name,
            )
            stats.deferred += 1
            _publish_progress()
            continue
        stats.failed += 1
        if error_class in _GLOBAL_FAILURES:
            pause_seconds = max(60, int(settings.object_summary_global_pause_seconds or 3600))
            state.set_object_summary_channel_pause(
                reason=error_class,
                next_probe_at=int(time.time()) + pause_seconds,
                error=error,
            )
            stats.channel_paused = True
            logger.error(
                "Object summary channel paused: class=%s qn=%s error=%s",
                error_class, candidate.qualified_name, error,
            )
            phase_terminal = (
                (stats.succeeded - succeeded_before)
                + (stats.failed - failed_before)
                + (stats.deferred - deferred_before)
            )
            stats.deferred += max(0, len(filtered) - phase_terminal)
            _publish_progress()
            break

        retry = state.record_object_summary_failure(
            source_type=candidate.source_type,
            object_qn=candidate.qualified_name,
            target_hash=candidate.target_hash,
            action=candidate.action,
            error_class=error_class,
            error=error,
            max_failures=max(1, int(settings.object_summary_retry_max_failures or 3)),
            base_delay_seconds=max(
                1, int(settings.object_summary_retry_base_delay_seconds or 3600)
            ),
            max_delay_seconds=max(
                1, int(settings.object_summary_retry_max_delay_seconds or 86400)
            ),
        )
        if retry.get("status") == "blocked":
            stats.retry_blocked += 1
            logger.error(
                "Object summary retry_blocked: qn=%s target_hash=%s failures=%s",
                candidate.qualified_name,
                candidate.target_hash,
                retry.get("failure_count"),
            )
        else:
            logger.warning(
                "Object summary retry_scheduled: qn=%s target_hash=%s failures=%s "
                "next_retry_at=%s",
                candidate.qualified_name,
                candidate.target_hash,
                retry.get("failure_count"),
                retry.get("next_retry_at"),
            )
        _publish_progress()

    if generated_qns:
        try:
            from graphdb.object_summary_pipeline import ObjectSummaryIndexer
            outcome = asyncio.run(
                ObjectSummaryIndexer(
                    driver,
                    embedding_availability=embedding_availability,
                    status_generation=status_generation,
                )._phase_s2_embed_for_qns(generated_qns)
            )
            if outcome is not None and not outcome.complete:
                stats.failed += max(1, outcome.failed)
                stats.deferred += outcome.deferred
        except Exception:
            logger.exception("Object summary scheduled S2 failed")
            stats.failed += 1


def _run_bounded_s2_catchup(
    driver, state: IncrementalLoadingState, *, limit: int,
    status_generation: Optional[int] = None,
    embedding_availability=None,
) -> Any:
    """Retry a bounded set of embeddings left NULL by an earlier pass."""
    candidates = q.list_objects_needing_summary_embedding_rotating(
        driver,
        project_name=state.project_name,
        after_qn=state.get_object_summary_s2_cursor(),
        limit=max(1, int(limit)),
    )
    if not candidates and embedding_availability is None:
        return None
    if candidates:
        state.set_object_summary_s2_cursor(
            str(candidates[-1].get("qualified_name") or "")
        )
    try:
        from graphdb.object_summary_pipeline import ObjectSummaryIndexer
        # An empty rotating page means the NULL-embedding queue is drained.
        # A non-empty page is intentionally capped, so it must not claim the
        # unknown remainder was counted.
        queue_drained = not candidates
        outcome = asyncio.run(
            ObjectSummaryIndexer(
                driver,
                embedding_availability=embedding_availability,
                status_generation=status_generation,
                s2_total_is_complete=queue_drained,
            )._phase_s2_embed_candidates(
                candidates, total_is_complete=queue_drained,
            )
        )
        if outcome is None:
            return None
        return outcome
    except Exception:
        logger.exception("Object summary bounded S2 catch-up failed")
        return False


def run_scheduled_object_summary_pass(
    driver,
    state: IncrementalLoadingState,
    report: Any,
    *,
    embedding_availability=None,
) -> SummaryPassStats:
    """Run hash reconciliation and bounded S1/S2 after a scheduled recoil cycle."""
    stats = SummaryPassStats()
    if not settings.object_summary_enabled:
        return stats
    owner = f"recoil:{uuid.uuid4().hex}"
    if not try_acquire(owner):
        logger.info("Object summary recoil skipped: writer busy owner=%s", current_owner())
        return stats
    generation = index_status.begin(
        "OBJECT_SUMMARY", "S0", "object_s0", total=None,
    )
    try:
        try:
            baseline_needed = not state.is_object_summary_hash_baseline_complete(
                HASH_BASELINE_VERSION
            )
            if baseline_needed:
                run_hash_baseline(driver, state, stats=stats)

            qn_scopes = _report_qn_scopes(report)
            refresh = _reconcile_rows(driver, state, qn_scopes, stats=stats)
            unresolved_accounted = (
                stats.hash_missing_skipped
                + stats.profile_policy_missing_skipped
                + stats.integrity_skipped
            )
            stats.deferred += unresolved_accounted
            s0_total = stats.baseline_scanned + len(qn_scopes)
            index_status.update(
                "OBJECT_SUMMARY",
                generation,
                phase="S0",
                note="object_s0",
                done=s0_total,
                total=s0_total,
                failed=stats.failed,
                deferred=stats.deferred,
            )
            limit = max(
                1,
                int(
                    settings.object_summary_scheduled_max_objects_per_pass
                    or 20
                ),
            )
            # S2 recovery is independent from S1 generation mode. Manual mode
            # disables LLM creation only; already-published summaries must still
            # regain their embeddings after an outage.
            s2_result = _run_bounded_s2_catchup(
                driver,
                state,
                limit=limit,
                status_generation=generation,
                embedding_availability=embedding_availability,
            )
            if s2_result is False:
                stats.failed += 1
                s2_error_code = "unexpected_error"
            elif s2_result is not None:
                # Rotating/capped S2 deliberately does not claim the full
                # backlog was counted.
                stats.failed += int(s2_result.failed)
                stats.deferred += int(s2_result.deferred)
                s2_error_code = str(s2_result.error_code or "")
            else:
                s2_error_code = ""

            if (settings.object_summary_generation_mode or "manual").lower() != "auto":
                logger.info(
                    "Object summary recoil manual mode: baseline_scanned=%d "
                    "hash_backfilled=%d profile_policy_backfilled=%d "
                    "s2_error=%s llm=0",
                    stats.baseline_scanned,
                    stats.hash_backfilled,
                    stats.profile_policy_backfilled,
                    s2_error_code or "none",
                )
                if s2_result is None:
                    index_status.update(
                        "OBJECT_SUMMARY",
                        generation,
                        phase="S1",
                        note="object_s1_manual",
                        done=0,
                        total=0,
                        failed=stats.failed,
                        deferred=stats.deferred,
                    )
                if stats.failed or stats.deferred or s2_error_code:
                    index_status.finish(
                        "OBJECT_SUMMARY",
                        generation,
                        "failed",
                        s2_error_code or "partial_failure",
                    )
                else:
                    index_status.finish(
                        "OBJECT_SUMMARY", generation, "completed",
                    )
                return stats

            ordered: Dict[str, SummaryCandidate] = {}
            for candidate in _collect_create_candidates(
                driver, state, limit=limit, stats=stats,
            ):
                ordered[candidate.qualified_name] = candidate
            for candidate in refresh:
                ordered.setdefault(candidate.qualified_name, candidate)
            _merge_due_retries(driver, state, ordered, limit=limit)
            unresolved_now = (
                stats.hash_missing_skipped
                + stats.profile_policy_missing_skipped
                + stats.integrity_skipped
            )
            stats.deferred += max(
                0, unresolved_now - unresolved_accounted,
            )

            s1_total = len(ordered)
            index_status.update(
                "OBJECT_SUMMARY",
                generation,
                phase="S1",
                note="object_s1",
                done=0,
                total=s1_total,
                failed=stats.failed,
                deferred=stats.deferred,
            )
            _process_candidates(
                driver,
                state,
                ordered.values(),
                stats=stats,
                max_objects=limit,
                status_generation=generation,
                status_total=s1_total,
                embedding_availability=embedding_availability,
            )
            if s2_result not in (None, False) and s2_result.total is None:
                index_status.update(
                    "OBJECT_SUMMARY",
                    generation,
                    phase="S2",
                    note="object_s2_batch",
                    done=s2_result.done,
                    total=None,
                    failed=stats.failed,
                    deferred=stats.deferred,
                )
            else:
                index_status.update(
                    "OBJECT_SUMMARY",
                    generation,
                    phase="S1",
                    note="object_s1",
                    done=s1_total,
                    total=s1_total,
                    failed=stats.failed,
                    deferred=stats.deferred,
                )
            if stats.failed or stats.deferred or stats.channel_paused:
                index_status.finish(
                    "OBJECT_SUMMARY",
                    generation,
                    "failed",
                    (
                        "provider_unavailable"
                        if stats.channel_paused
                        else (s2_error_code or "partial_failure")
                    ),
                )
            else:
                index_status.finish(
                    "OBJECT_SUMMARY", generation, "completed",
                )
            logger.info(
                "Object summary recoil done: create_queued=%d refresh_queued=%d "
                "succeeded=%d failed=%d deferred=%d retry_blocked=%d "
                "channel_paused=%s",
                stats.create_queued, stats.refresh_queued, stats.succeeded,
                stats.failed, stats.deferred, stats.retry_blocked,
                stats.channel_paused,
            )
            return stats
        except Exception:
            index_status.finish(
                "OBJECT_SUMMARY",
                generation,
                "failed",
                "unexpected_error",
            )
            raise
    finally:
        release(owner)


def run_startup_object_summary_reconcile(
    driver, *, status_generation: Optional[int] = None,
) -> SummaryPassStats:
    """Full hash catch-up at startup while ObjectSummaryIndexer owns the guard."""
    state = IncrementalLoadingState(
        Path(settings.incremental_loading_state_path), settings.project_name,
    )
    stats = SummaryPassStats()
    try:
        if not state.is_object_summary_hash_baseline_complete(HASH_BASELINE_VERSION):
            run_hash_baseline(driver, state, stats=stats)
        qn_scopes: Dict[str, str] = {}
        if settings.object_summary_regenerate_on_object_change:
            for row in q.list_objects_with_summary_path(
                driver,
                project_name=state.project_name,
                batch_size=max(1, int(settings.object_summary_reconcile_batch_size or 500)),
            ):
                qn = str(row.get("qualified_name") or "")
                if qn:
                    qn_scopes[qn] = ""
        refresh = (
            _reconcile_rows(driver, state, qn_scopes, stats=stats)
            if qn_scopes else []
        )
        if (settings.object_summary_generation_mode or "manual").lower() == "auto":
            pause = state.get_object_summary_channel_pause()
            probe_due = bool(
                pause and int(pause.get("next_probe_at") or 0) <= int(time.time())
            )
            candidates = list(refresh)
            if probe_due and not candidates:
                candidates.extend(
                    _collect_create_candidates(
                        driver, state, limit=1, stats=stats,
                    )
                )
            _process_candidates(
                driver,
                state,
                candidates,
                stats=stats,
                max_objects=max(1, len(candidates)),
                status_generation=status_generation,
                status_total=len(candidates),
            )
        return stats
    finally:
        state.close()


def is_object_summary_channel_paused() -> bool:
    """Best-effort process-independent pause check for startup S1."""
    state = IncrementalLoadingState(
        Path(settings.incremental_loading_state_path), settings.project_name,
    )
    try:
        return state.get_object_summary_channel_pause() is not None
    finally:
        state.close()


def pause_object_summary_channel(error_class: str, error: str) -> None:
    """Persist a startup/manual-discovered channel error without blaming a QN."""
    state = IncrementalLoadingState(
        Path(settings.incremental_loading_state_path), settings.project_name,
    )
    try:
        pause_seconds = max(60, int(settings.object_summary_global_pause_seconds or 3600))
        state.set_object_summary_channel_pause(
            reason=error_class or "provider",
            next_probe_at=int(time.time()) + pause_seconds,
            error=error,
        )
    finally:
        state.close()
