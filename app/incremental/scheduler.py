"""
IncrementalLoadingScheduler — daemon thread, owning incremental lifecycle.

Поведение:
1. Source mismatch detection (before any cycle).
2. First cycle — сразу (one-shot at startup).
3. Subsequent cycles — каждые INCREMENTAL_LOADING_INTERVAL_MINUTES (если schedule_enabled).
4. SQLite cooperative lock между concurrent runs.
5. Post-sync metadata embedding re-pass: VectorIndexer.run_metadata_descriptions_pass(),
   если added_qns ∪ changed_qns_with_invalidated_embedding не пуст.

Ownership rule: scheduler — единственный владелец long-lived incremental lifecycle.
main.py отвечает только за full reload / bootstrap empty / baseline init.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Set, TYPE_CHECKING

if TYPE_CHECKING:
    from graphdb.embedding_service import EmbeddingAvailability

from mcpsrv import index_status, runtime_state

from .extension_scope_cleanup import ExtensionScopeCleanupCoordinator
from .metadata_sync import MetadataIncrementalSync
from .report import IncrementalReport
from .state import ArtifactBaselineReadiness, IncrementalLoadingState, LockLease
from .xml_walker import (
    BaseImpact,
    _within_full_reconcile_window,
    xml_full_scan_run,
    xml_full_scan_run_extensions,
    xml_incremental_run_extensions,
)
from .artifact_sync import (
    ArtifactSync,
    CodeArtifactCycleContext,
    PostLinkingSync,
    BslCodeSearchSync,
)

logger = logging.getLogger(__name__)


SCHEDULER_LOCK_NAME = "incremental_main"
_DESCRIPTION_EMBEDDING_DEGRADED_KEY = "embedding:routine_metadata"
_OBJECT_SUMMARY_EMBEDDING_DEGRADED_KEY = "embedding:object_summary"
_RECOVERABLE_EMBEDDING_ERRORS = frozenset(
    {"provider_unavailable", "missing_index", "partial_failure"}
)


@dataclass
class BslCodeSearchServices:
    """BSL-подсистема цикла: один экземпляр на весь incremental cycle.

    Раньше indexer/applier создавались внутри artifact-фаз, то есть ПОЗЖЕ
    metadata cleanup. Для удаления расширения это не годится: снимок обратного
    вклада обязан строиться до удаления графа, а координатор запускается
    дважды до artifact-фаз. Поэтому bundle поднимается сразу после захвата
    `scheduler_lock` и передаётся всем потребителям цикла — второго владельца
    sidecar в цикле не появляется.
    """

    scope: str
    indexer: Any
    sqlite: Any
    delta_applier: Any


def _build_bsl_services(
    loader: Any,
    settings_obj: Any,
    embedding_availability: Optional["EmbeddingAvailability"] = None,
) -> Optional[BslCodeSearchServices]:
    """Собрать bundle или вернуть None при выключенной подсистеме.

    None при `enable_bsl_code_search=False` принципиален: конструктор
    `BslCodeSqlite` материализовал бы файл и схему sidecar для выключенной
    подсистемы, и позднее включение доверилось бы этому ready-state без
    перезагрузки. Операцию, уже пересёкшую destructive-границу, в этом режиме
    закрывает узкий recovery-accessor координатора.
    """
    if not getattr(settings_obj, "enable_bsl_code_search", False):
        return None
    try:
        from graphdb.bsl_code_indexer import BslCodeSearchIndexer
        from graphdb.bsl_code_search_delta import BslCodeSearchDeltaApplier

        indexer = BslCodeSearchIndexer(
            loader.driver, embedding_availability=embedding_availability,
        )
        return BslCodeSearchServices(
            scope=indexer.scope,
            indexer=indexer,
            sqlite=indexer.sqlite,
            delta_applier=BslCodeSearchDeltaApplier(
                sqlite=indexer.sqlite, indexer=indexer,
            ),
        )
    except Exception:
        logger.exception("BSL code search services setup failed")
        return None


def _cycle_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.localtime())


def _format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    minutes, sec = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes}m {sec}s"
    if minutes:
        return f"{minutes}m {sec}s"
    return f"{sec}s"


def _log_cycle_boundary(kind: str, **fields: Any) -> None:
    details = " ".join(f"{k}={v}" for k, v in fields.items() if v is not None)
    logger.info(
        "========== INCREMENTAL CYCLE %s %s==========",
        kind,
        f"{details} " if details else "",
    )


def _report_error_count(report: IncrementalReport) -> int:
    count = len(getattr(report, "errors", ()) or ())
    for child in (getattr(report, "extension_reports", {}) or {}).values():
        count += _report_error_count(child)
    return count


def _report_changed_count(report: IncrementalReport) -> int:
    qns = set(getattr(report, "added_qns", ()) or ())
    qns.update(getattr(report, "changed_qns", ()) or ())
    qns.update(getattr(report, "deleted_qns", ()) or ())
    for child in (getattr(report, "extension_reports", {}) or {}).values():
        qns.update(getattr(child, "added_qns", ()) or ())
        qns.update(getattr(child, "changed_qns", ()) or ())
        qns.update(getattr(child, "deleted_qns", ()) or ())
    return len(qns)


def _embedding_recovery_targets(settings_obj: Any) -> tuple[bool, bool]:
    """Return (description_recovery, object_summary_recovery).

    Recovery is state-driven so a healthy scheduled cycle does not spend a
    provider request on a heartbeat.  The next cycle probes only after an
    embedding consumer has published a recoverable terminal state/degradation.
    """
    payload = index_status.build_status_payload()
    tasks = payload.get("background_tasks") or {}
    embedding_task = tasks.get("EMBEDDING") or {}
    degraded = runtime_state.get_degraded_reasons()

    descriptions_enabled = bool(
        getattr(settings_obj, "enable_routine_description_embedding", False)
        or getattr(settings_obj, "enable_metadata_description_embedding", False)
    )
    description_recovery = descriptions_enabled and (
        str(embedding_task.get("error_code") or "") in _RECOVERABLE_EMBEDDING_ERRORS
        or _DESCRIPTION_EMBEDDING_DEGRADED_KEY in degraded
    )
    object_summary_recovery = bool(
        getattr(settings_obj, "object_summary_enabled", False)
        and _OBJECT_SUMMARY_EMBEDDING_DEGRADED_KEY in degraded
    )
    return description_recovery, object_summary_recovery


class IncrementalLoadingScheduler(threading.Thread):
    """Daemon thread."""

    def __init__(
        self,
        *,
        loader: Any,
        settings_obj: Any,
        state_path: Path,
        stop_event: Optional[threading.Event] = None,
        run_first_cycle: bool = True,
        last_full_scan_at: Optional[float] = None,
    ) -> None:
        super().__init__(name="IncrementalLoadingScheduler", daemon=True)
        self.loader = loader
        self.settings_obj = settings_obj
        self.state_path = state_path
        self.stop_event = stop_event or threading.Event()
        self.owner = f"pid:{os.getpid()}/tid:{threading.get_ident()}"
        self._last_full_scan_at: Optional[float] = last_full_scan_at
        self.run_first_cycle = run_first_cycle

    def stop(self) -> None:
        self.stop_event.set()

    def run(self) -> None:
        try:
            self._main_loop()
        except Exception:
            logger.exception("IncrementalLoadingScheduler crashed")
            current = index_status.build_status_payload()["background_tasks"][
                "INCREMENTAL"
            ]
            if current["status"] not in {"failed", "skipped"}:
                generation = index_status.begin(
                    "INCREMENTAL",
                    "PREFLIGHT",
                    "incremental_preflight",
                    total=1,
                )
                index_status.finish(
                    "INCREMENTAL",
                    generation,
                    "failed",
                    "preflight_failed",
                    done=1,
                    total=1,
                    failed=1,
                )

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    def _main_loop(self) -> None:
        state = IncrementalLoadingState(self.state_path, self.settings_obj.project_name)

        # Source mismatch detection.
        if not self._detect_and_validate_source(state):
            state.close()
            return

        # First cycle — immediately, если caller не подавил его (startup one-shot
        # уже отработал в run_server до старта scheduler-а).
        if self.run_first_cycle:
            self._cycle(state)

        # Subsequent cycles only if schedule_enabled.
        if not getattr(self.settings_obj, "incremental_loading_schedule_enabled", False):
            index_status.set_next_incremental_at(None)
            state.close()
            return

        interval_sec = max(
            60, int(self.settings_obj.incremental_loading_interval_minutes * 60)
        )
        while True:
            due = datetime.now(timezone.utc) + timedelta(seconds=interval_sec)
            index_status.set_next_incremental_at(due)
            if self.stop_event.wait(interval_sec):
                index_status.set_next_incremental_at(None)
                break
            index_status.set_next_incremental_at(None)
            self._cycle(state)

        state.close()

    # ------------------------------------------------------------------
    # Source mismatch
    # ------------------------------------------------------------------

    def _detect_and_validate_source(self, state: IncrementalLoadingState) -> bool:
        """Единый барьер готовности baseline перед циклом (defense-in-depth).

        Делегирует в `evaluate_artifact_baseline_readiness` — тот же владелец политики,
        что и main-preflight, поэтому source/baseline/artifact-семантика не расходится.
        READY → допускать; FULL_RELOAD_REQUIRED / SOURCE_MISMATCH /
        BASELINE_NOT_INITIALIZED → abort (fail-closed).
        """
        current_source = getattr(self.settings_obj, "metadata_source", "txt")
        readiness = state.evaluate_artifact_baseline_readiness(current_source)
        if readiness == ArtifactBaselineReadiness.READY:
            return True
        generation = index_status.begin(
            "INCREMENTAL", "PREFLIGHT", "incremental_preflight", total=1,
        )
        if readiness == ArtifactBaselineReadiness.BASELINE_NOT_INITIALIZED:
            logger.error(
                "Incremental loading aborted: baseline not initialized. "
                "Run FULL_METADATA_RELOAD=true once."
            )
        elif readiness == ArtifactBaselineReadiness.SOURCE_MISMATCH:
            other = "xml" if current_source == "txt" else "txt"
            other_stored = state.get_stage_source_type(f"metadata_{other}")
            logger.error(
                "Incremental loading aborted: METADATA_SOURCE changed from %s to %s. "
                "Run FULL_METADATA_RELOAD=true to switch source.",
                other_stored or other,
                current_source,
            )
        else:  # FULL_RELOAD_REQUIRED
            logger.error(
                "Incremental loading aborted: artifact baseline incomplete "
                "(completion stage missing). Run FULL_METADATA_RELOAD=true once."
            )
        index_status.finish(
            "INCREMENTAL",
            generation,
            "failed",
            "validation_failed",
            done=1, total=1, failed=1,
        )
        return False

    # ------------------------------------------------------------------
    # Cycle
    # ------------------------------------------------------------------

    def _cycle(
        self,
        state: IncrementalLoadingState,
        *,
        include_xml_full_scan: bool = True,
        include_post_sync_embedding: bool = True,
        use_startup_probe_for_vectors: bool = False,
        embedding_availability: Optional["EmbeddingAvailability"] = None,
    ) -> bool:
        """Return True if cycle actually ran (lock acquired and sync executed).
        Return False if skipped — stop_event set or lock held by concurrent worker."""
        if self.stop_event.is_set():
            return False
        cycle_id = _cycle_id()
        cycle_started_at = time.monotonic()
        source = getattr(self.settings_obj, "metadata_source", "txt")
        mode = "scheduled" if include_post_sync_embedding else "startup"
        description_embedding_recovery = False
        object_summary_embedding_recovery = False
        if include_post_sync_embedding:
            (
                description_embedding_recovery,
                object_summary_embedding_recovery,
            ) = _embedding_recovery_targets(self.settings_obj)

        # Acquire lock. Startup-режим с включённым takeover перехватывает свежий lock
        # без ожидания stale_after; scheduled-режим уважает lock как раньше.
        takeover_enabled = bool(
            getattr(self.settings_obj, "incremental_startup_lock_takeover", False)
        )
        if mode == "startup" and takeover_enabled:
            prev = state.takeover_lock(SCHEDULER_LOCK_NAME, self.owner)
            if prev is not None:
                age = int(time.time()) - int(prev["heartbeat_at"])
                logger.warning(
                    "Startup takeover scheduler_lock: prev_owner=%s acquired_at=%s "
                    "heartbeat_age=%ss",
                    prev["owner"], prev["acquired_at"], age,
                )
        else:
            stale_after = max(
                300, 2 * 60 * int(self.settings_obj.incremental_loading_interval_minutes)
            )
            if not state.try_acquire_lock(SCHEDULER_LOCK_NAME, self.owner, stale_after):
                _log_cycle_boundary(
                    "SKIP",
                    id=cycle_id,
                    mode=mode,
                    source=source,
                    reason="lock_held",
                )
                return False
        _log_cycle_boundary(
            "START",
            id=cycle_id,
            mode=mode,
            source=source,
            project=self.settings_obj.project_name,
        )
        generation = index_status.begin(
            "INCREMENTAL", "SCAN", "incremental_scan", total=None,
        )
        lease = LockLease(state, SCHEDULER_LOCK_NAME, self.owner)
        embedding_repass_needed: set = set()
        routine_doc_ids: set = set()
        stats_refresh_needed = False
        try:
            # BSL bundle поднимается ДО координатора: `resume_pending` ниже
            # может начать удаление расширения, а его подготовка обязана
            # успеть построить снимок обратного вклада, пока граф цел.
            bsl_services = _build_bsl_services(
                self.loader, self.settings_obj, embedding_availability,
            )
            # Один координатор на цикл: он владеет durable-очередью удаления
            # extension scope и множеством заблокированных scope, которое
            # читают все фазы.
            cleanup_coordinator = ExtensionScopeCleanupCoordinator(
                self.loader, state, self.settings_obj, lease=lease,
                bsl_services=bsl_services,
            )
            sync = MetadataIncrementalSync(
                self.loader, state,
                use_startup_probe_for_vectors=use_startup_probe_for_vectors,
                cleanup_coordinator=cleanup_coordinator,
            )
            # Возобновление ДО discovery: без evidence обрабатываются только
            # записи, уже пересекшие destructive-границу. Им guard не нужен —
            # saga обязана дойти до конца независимо от того, что на диске, —
            # а вот запись на стадии `discovered` без authoritative-фактов
            # трогать нельзя.
            report_prelude = IncrementalReport(source_type="cleanup")
            cleanup_coordinator.resume_pending(report_prelude)
            lease.heartbeat()

            report = sync.run(self.settings_obj)
            report.removed_extension_scopes[:0] = report_prelude.removed_extension_scopes
            embedding_repass_needed |= report.embedding_repass_needed_qns
            lease.heartbeat()
            metadata_total = _report_changed_count(report)
            index_status.update(
                "INCREMENTAL", generation,
                phase="METADATA", note="incremental_metadata",
                done=metadata_total, total=metadata_total,
                failed=_report_error_count(report),
            )

            # XML-специфичная часть: base full-scan → BaseImpact → extension cycle.
            # TXT: sync.run() уже сделал base + extensions внутри _sync_txt_extensions_impl.
            if getattr(self.settings_obj, "metadata_source", "txt") == "xml":
                index_status.update(
                    "INCREMENTAL", generation,
                    phase="XML", note="incremental_xml",
                    done=0, total=None,
                )
                self._run_xml_extensions_phase(
                    state=state,
                    report=report,
                    include_xml_full_scan=include_xml_full_scan,
                    embedding_repass_needed=embedding_repass_needed,
                    cleanup_coordinator=cleanup_coordinator,
                )
                xml_total = _report_changed_count(report)
                index_status.update(
                    "INCREMENTAL", generation,
                    phase="XML", note="incremental_xml",
                    done=xml_total, total=xml_total,
                    failed=_report_error_count(report),
                )

            # Phase 2-4: artifacts + post-linking. Запускаются ВНУТРИ scheduler_lock
            # после metadata sync. Heartbeat поддерживается через lease.
            index_status.update(
                "INCREMENTAL", generation,
                phase="ARTIFACTS", note="incremental_artifacts",
                done=0, total=None,
            )
            (
                metadata_qns,
                routine_doc_ids,
                artifact_graph_changed,
                artifact_embedding_availability,
            ) = self._run_artifact_phases(
                state=state, report=report, lease=lease,
                embedding_availability=embedding_availability,
                cleanup_coordinator=cleanup_coordinator,
                bsl_services=bsl_services,
            )
            if artifact_embedding_availability is not None:
                embedding_availability = artifact_embedding_availability
            embedding_repass_needed |= metadata_qns
            stats_refresh_needed = report.has_graph_changes or artifact_graph_changed

            for line in report.detailed_summary_lines():
                logger.info("Incremental cycle complete: %s", line)

            # Periodic reconcile of the search accelerators. Unconditional on purpose:
            # the index-ensure helpers inside metadata_sync only run when there is
            # something to load, so on a stable configuration (the steady state) they
            # never fire — and an index dropped at runtime would stay missing until a
            # restart. Placed after metadata writes so a re-create never competes with
            # them; the call itself is a SHOW INDEXES over the manifest names.
            try:
                from mcpsrv.neo4j_init import start_accelerator_ensure
                start_accelerator_ensure()
            except Exception as e:  # noqa: BLE001 - reconcile must not fail the cycle
                logger.warning("Accelerator reconcile skipped: %s", e)
            errors = _report_error_count(report)
            index_status.update(
                "INCREMENTAL", generation,
                phase="ARTIFACTS", note="incremental_artifacts",
                done=1, total=1, failed=errors,
            )
            if errors:
                index_status.finish(
                    "INCREMENTAL", generation, "failed", "partial_failure",
                )
            else:
                index_status.finish("INCREMENTAL", generation, "completed")
        except Exception:
            index_status.finish(
                "INCREMENTAL", generation, "failed", "unexpected_error",
            )
            _log_cycle_boundary(
                "FAILED",
                id=cycle_id,
                mode=mode,
                source=source,
                duration=_format_duration(time.monotonic() - cycle_started_at),
            )
            raise
        finally:
            state.release_lock(SCHEDULER_LOCK_NAME, self.owner)

        recovery_indexes_ready = True
        if (
            include_post_sync_embedding
            and (description_embedding_recovery or object_summary_embedding_recovery)
        ):
            if embedding_availability is None:
                embedding_availability = self._probe_embedding_recovery(
                    description_recovery=description_embedding_recovery,
                    object_summary_recovery=object_summary_embedding_recovery,
                )
            if (
                embedding_availability is not None
                and getattr(embedding_availability, "available", False)
            ):
                recovery_indexes_ready = self._ensure_recovery_vector_indexes(
                    embedding_availability,
                    description_recovery=description_embedding_recovery,
                    object_summary_recovery=object_summary_embedding_recovery,
                )

        # Post-sync embedding re-passes (without scheduler lock).
        if include_post_sync_embedding:
            known_unavailable = bool(
                embedding_availability is not None
                and getattr(embedding_availability, "enabled", False)
                and not getattr(embedding_availability, "available", False)
            )
            description_work_needed = bool(
                (
                    routine_doc_ids
                    and getattr(self.settings_obj, "enable_routine_description_embedding", False)
                )
                or (
                    embedding_repass_needed
                    and getattr(self.settings_obj, "enable_metadata_description_embedding", False)
                )
            )
            if description_embedding_recovery:
                if known_unavailable:
                    logger.info(
                        "Post-sync description embedding deferred: recovery "
                        "probe reported provider unavailable"
                    )
                elif embedding_availability is None or not recovery_indexes_ready:
                    logger.info(
                        "Scheduled description embedding recovery deferred: "
                        "availability or vector-index postcondition is not ready"
                    )
                else:
                    self._run_post_sync_embedding_recovery(
                        embedding_availability=embedding_availability,
                    )
            elif description_work_needed and not known_unavailable:
                if routine_doc_ids and getattr(
                    self.settings_obj, "enable_routine_description_embedding", False,
                ):
                    self._run_post_sync_routine_embedding_pass(
                        embedding_availability=embedding_availability,
                    )
                if embedding_repass_needed and getattr(
                    self.settings_obj, "enable_metadata_description_embedding", False,
                ):
                    self._run_post_sync_embedding_pass(
                        embedding_availability=embedding_availability,
                    )

            if getattr(self.settings_obj, "object_summary_enabled", False):
                self._run_post_sync_object_summary_pass(
                    state,
                    report,
                    embedding_availability=embedding_availability,
                )

            # Актуализация статистики Web Console после успешного scheduled cycle,
            # изменившего Neo4j-граф. Только scheduled-режим: startup one-shot
            # (include_post_sync_embedding=False) не рефрешит — финальный refresh делает
            # post-bootstrap readiness barrier. Ошибка refresh проглатывается внутри и
            # не роняет cycle.
            if stats_refresh_needed and getattr(self.settings_obj, "web_console_enabled", False):
                try:
                    from console.cache import refresh_console_stats_cache
                    refresh_console_stats_cache(
                        source="scheduled_incremental", block=True, raise_on_error=False,
                    )
                except Exception:
                    logger.exception("Console stats refresh (scheduled_incremental) failed")

        _log_cycle_boundary(
            "END",
            id=cycle_id,
            mode=mode,
            source=source,
            duration=_format_duration(time.monotonic() - cycle_started_at),
        )
        return True

    def _run_xml_extensions_phase(
        self,
        *,
        state: IncrementalLoadingState,
        report: IncrementalReport,
        include_xml_full_scan: bool,
        embedding_repass_needed: set,
        cleanup_coordinator: Optional[ExtensionScopeCleanupCoordinator] = None,
    ) -> None:
        """XML-цикл порядок:
        1. (уже сделано sync.sync_xml) base sync — собрал added/changed/configuration_changed в report.
        2. base full-scan (xml_full_scan_run) условно — добавляет deleted в report.
        3. build BaseImpact (без base_configuration — overlay через provider у context).
        4. xml_incremental_run_extensions(base_impact, xml_context) — scoped overlay + extension changed-files.
        5. xml_full_scan_run_extensions(xml_context) условно.
        """
        xml_context = getattr(report, "xml_context", None)
        in_window = (
            include_xml_full_scan
            and getattr(self.settings_obj, "incremental_full_reconcile_enabled", False)
            and self._should_run_full_reconcile()
        )

        # 2. Base full-scan.
        if in_window:
            try:
                xml_full_scan_run(
                    loader=self.loader,
                    state=state,
                    settings_obj=self.settings_obj,
                    report=report,
                    xml_context=xml_context,
                )
                self._last_full_scan_at = time.time()
            except Exception:
                logger.exception("XML full scan failed")
            embedding_repass_needed |= report.embedding_repass_needed_qns

        # 3. BaseImpact (без base_configuration — overlay через xml_context.overlay_provider).
        base_impact = BaseImpact(
            added_qns=set(report.added_qns),
            changed_qns=set(report.changed_qns),
            deleted_qns=set(report.deleted_qns),
            configuration_changed=report.configuration_changed,
        )

        # 4. Extension incremental + scoped overlay.
        try:
            xml_incremental_run_extensions(
                loader=self.loader,
                state=state,
                settings_obj=self.settings_obj,
                report=report,
                base_impact=base_impact,
                xml_context=xml_context,
                cleanup_coordinator=cleanup_coordinator,
            )
        except Exception:
            logger.exception("XML extension incremental run failed")
        embedding_repass_needed |= report.embedding_repass_needed_qns

        # 5. Extension full-scan.
        # Отдельный путь: он сам выводит список scope из state, поэтому гейт
        # внутри incremental-ветки его не покрывает — множество блокировок
        # передаётся явно.
        if in_window:
            try:
                try:
                    blocked = (
                        cleanup_coordinator.blocked_scopes(refresh=True)
                        if cleanup_coordinator is not None
                        else state.list_pending_cleanup_scopes()
                    )
                except Exception:
                    # Fail-closed: без источника блокировки full-scan не должен
                    # трогать расширения вовсе.
                    logger.exception(
                        "XML extension full scan: cleanup queue unreadable; "
                        "blocking all extension scopes"
                    )
                    blocked = state.list_extension_scopes("xml")
                xml_full_scan_run_extensions(
                    loader=self.loader,
                    state=state,
                    settings_obj=self.settings_obj,
                    report=report,
                    xml_context=xml_context,
                    blocked_scopes=blocked,
                )
            except Exception:
                logger.exception("XML extension full scan failed")
            embedding_repass_needed |= report.embedding_repass_needed_qns

        # Cycle stats.
        if xml_context is not None:
            stats = xml_context.overlay_provider.stats()
            logger.info(
                "xml cycle: base_scans=%d ext_scans=%d scoped_parses=%d objects=%d files=%d",
                xml_context.base_scans_count(),
                xml_context.ext_scans_count(),
                stats["scoped_parses"],
                stats["objects_parsed"],
                stats["files_parsed"],
            )

    def _run_artifact_phases(
        self,
        *,
        state: IncrementalLoadingState,
        report: IncrementalReport,
        lease: LockLease,
        embedding_availability: Optional["EmbeddingAvailability"] = None,
        cleanup_coordinator: Optional[ExtensionScopeCleanupCoordinator] = None,
        bsl_services: Optional[BslCodeSearchServices] = None,
    ) -> tuple:
        """Phase 2 (base artifacts) → Phase 3 (extension artifacts) → Phase 4 (post-linking).

        Если artifact_manifest для всех scope пуст и phase 1 baseline уже есть,
        логируется явный WARN — пользователю нужен full reload для baseline артефактов.

        Возвращает tuple (metadata_qns, routine_doc_ids, artifact_graph_changed,
        embedding_availability):
        - metadata_qns: множество MetadataObject QN с инвалидированным description_embedding.
        - routine_doc_ids: множество Routine id-ов, которым нужен doc embedding re-pass.
        - artifact_graph_changed: True, если artifact/BSL/post-linking фаза реально изменила
          counted Neo4j-граф (для актуализации статистики Web Console).
        - embedding_availability: probe, опубликованный BSL indexer-ом в этом цикле, либо
          входной probe, если BSL его не обновлял.
        """
        # Quick guard — пропустить, если нет ни одного artifact baseline (ни base, ни ext).
        # Это не блокирует первый цикл после full reload (тогда run_base сам создаст baseline).
        from .artifact_sync import ART_BASE_BSL  # avoid circular at import time

        has_baseline = state.has_any_artifact_baseline(ART_BASE_BSL)
        if not has_baseline and state.has_any_baseline():
            logger.warning(
                "Artifact incremental requires full reload baseline; "
                "current state has metadata phase 1 baseline but no artifact_manifest entries. "
                "Run FULL_METADATA_RELOAD=true once to bootstrap artifact baseline."
            )
            return set(), set(), False, embedding_availability

        base_config_name = self._detect_base_config_name(state)
        if not base_config_name:
            logger.info("Phase 2-4: cannot detect base_config_name; skipping")
            return set(), set(), False, embedding_availability

        from pathlib import Path as _Path

        # XML context может быть в report — если есть, переиспользуем code_index.
        xml_context = getattr(report, "xml_context", None)
        base_code_index = None
        ext_code_indexes: Dict[str, Any] = {}
        if xml_context is not None:
            base_code_index = xml_context.code_index
            ext_code_indexes = dict(xml_context._ext_indexes)  # type: ignore[attr-defined]
        else:
            # TXT mode: один scan code/ для базы (consumers не нужны — artifact_sync сам
            # делает diff по каждому bucket из готового index).
            try:
                from indexer.code_file_index import CodeFileIndexer

                code_dir = _Path(self.settings_obj.code_directory)
                if code_dir.exists():
                    base_code_index = CodeFileIndexer.scan(code_dir)
            except Exception:
                logger.exception("Phase 2-4: base code index scan failed")
                return set(), set(), False, embedding_availability

        if base_code_index is None:
            logger.info("Phase 2-4: no base code index available; skipping")
            return set(), set(), False, embedding_availability

        data_dir = getattr(self.settings_obj, "data_directory", None)
        # Parse Configuration objects — нужны form workers для `resolve_datapath_bindings`
        # → `data_bindings` rows → `BINDS_TO` edges. Без этого incremental delete+merge
        # формы теряет binding-связи с Attribute. См. [orchestrator.py:286-288] +
        # [scanner.py:_merge_form_result] для full-load параллели.
        base_configuration, ext_configurations = self._parse_configurations_for_artifacts(
            base_code_index, ext_code_indexes
        )

        context = CodeArtifactCycleContext(
            project_name=self.settings_obj.project_name,
            base_config_name=base_config_name,
            base_code_directory=_Path(self.settings_obj.code_directory),
            full_reconcile_allowed=(
                getattr(self.settings_obj, "incremental_full_reconcile_enabled", False)
                and self._should_run_full_reconcile()
            ),
            data_directory=_Path(data_dir) if data_dir is not None else None,
            base_code_index=base_code_index,
            ext_code_indexes=ext_code_indexes,
            base_configuration=base_configuration,
            ext_configurations=ext_configurations,
            source_mode=getattr(self.settings_obj, "metadata_source", "txt"),
        )

        # Propagate ssl_owners_dirty из report (изменения подсистем в metadata sync)
        # в context для Phase 4.5. Reading из root report и из всех extension sub-reports.
        try:
            if report.ssl_owners_dirty:
                context.ssl_owners_dirty = True
            for sub_report in report.extension_reports.values():
                if getattr(sub_report, "ssl_owners_dirty", False):
                    context.ssl_owners_dirty = True
                    break
        except Exception:
            logger.exception("Phase 2-4: ssl_owners_dirty propagation failed")

        # State-backed known extension configs registry — заполняется до run_base.
        # Post-link consumers (CALLS / EXTENDS_ROUTINE / form-level extension
        # rebuild) читают его, а не `affected_extension_configs` (последний —
        # diagnostic поле, зависит от успешности filesystem traversal).
        source_mode = getattr(self.settings_obj, "metadata_source", "txt")
        # Scope с незавершённым cleanup исключаются из реестра активных
        # расширений. Финализированный scope исчезает из state сам, а вот
        # нефинализированный там ещё есть, и без вычитания artifact phase
        # применила бы актуальные файлы каталога под СТАРЫМ config_qn, воссоздав
        # узлы уже удалённого поколения после отработавшей стадии graph_deleted.
        try:
            blocked_scopes = (
                cleanup_coordinator.blocked_scopes(refresh=True)
                if cleanup_coordinator is not None
                else state.list_pending_cleanup_scopes()
            )
        except Exception:
            # Fail-closed: не зная, какие scope небезопасны, блокируем все.
            # Пропустить обновление расширений на один цикл дешевле, чем
            # обработать scope с уже разрушенным графом — стадии монотонны,
            # повторной очистки не будет, и узлы старого поколения остались бы
            # orphan-подграфом.
            logger.exception(
                "Phase 2-4: pending cleanup scopes query failed; blocking all "
                "extension scopes for this cycle"
            )
            try:
                blocked_scopes = state.list_extension_scopes(source_mode)
            except Exception:
                logger.exception(
                    "Phase 2-4: cannot enumerate extension scopes either; "
                    "skipping artifact phases"
                )
                return set(), set(), False, embedding_availability
        context.blocked_extension_scopes = set(blocked_scopes)
        try:
            ext_scopes = state.list_extension_scopes(source_mode)
            for scope in ext_scopes:
                if scope in blocked_scopes:
                    logger.info(
                        "Phase 2-4: %s excluded from known_extension_configs, "
                        "cleanup pending", scope,
                    )
                    continue
                ext_cfg_qn = state.get_extension_scope_config_qn(scope)
                if not ext_cfg_qn:
                    continue
                # scope формат: `{txt_ext|xml_ext}:{ext_dir_name}` — извлекаем ext_dir.
                if ":" in scope:
                    ext_dir_name = scope.split(":", 1)[1]
                else:
                    ext_dir_name = scope
                # ext_cfg_qn = ProjectName/Config$ext$ExtName → берём последний сегмент.
                ext_config_name = ext_cfg_qn.rsplit("/", 1)[-1]
                context.known_extension_configs[ext_dir_name] = ext_config_name
        except Exception:
            logger.exception("Phase 2-4: known_extension_configs build failed")

        # Aggregated post_linking_impact для Phase 4: root + всех extension_reports.
        # Existing pattern (metadata_sync, xml_walker) кладёт extension impact в
        # extension_reports[ext_dir].post_linking_impact без merge в root; agg
        # делаем здесь, чтобы PostLinkingSync видел impact из metadata phase
        # для всех configs включая расширения. Pattern reuse —
        # `embedding_repass_needed_qns` ([report.py:117-121]) делает то же без
        # flatten в root.
        try:
            context.post_linking_impact.merge(report.post_linking_impact)
            for sub_report in report.extension_reports.values():
                context.post_linking_impact.merge(sub_report.post_linking_impact)
        except Exception:
            logger.exception("Phase 2-4: post_linking_impact aggregation failed")

        # Phase 5: BSL code search delta applier injection.
        # `_apply_bsl` (phase 2/3) использует applier для scoped Neo4j+sqlite
        # invalidation code embeddings; `BslCodeSearchSync` (phase 5) применяет
        # `context.code_search_delta` поверх существующего sidecar или триггерит
        # controlled rebuild через `indexer.start_indexing(lease)`.
        # Если ENABLE_BSL_CODE_SEARCH=false — applier остаётся None, phase 5
        # тихо skip-ается, phase 2/3 не делают scoped code embedding invalidation
        # (но `clear_routine_doc_embeddings` всё равно работает — это отдельный
        # owner в incremental_loader).
        # Bundle цикла уже поднят в `_cycle` (до cleanup coordinator) — здесь
        # он только раздаётся потребителям artifact-фаз и Phase 5. Второй
        # индексер в цикле не конструируется: два владельца sidecar означали бы
        # две разные точки зрения на epoch state machine.
        if bsl_services is not None:
            context.bsl_code_search_delta_applier = bsl_services.delta_applier
            context.bsl_code_search_scope = bsl_services.scope
            # `_apply_bsl` захватывает OLD routine context (шаг 4.5
            # snapshot+ledger) через эти же объекты.
            context.bsl_code_search_indexer = bsl_services.indexer
            context.bsl_code_search_sqlite = bsl_services.sqlite

        artifact_sync = ArtifactSync(self.loader, state)
        try:
            artifact_sync.run_base(
                settings_obj=self.settings_obj, context=context, lease=lease
            )
        except Exception:
            logger.exception("Phase 2 (base artifacts) failed")
        lease.heartbeat()
        try:
            artifact_sync.run_extensions(
                settings_obj=self.settings_obj, context=context, lease=lease
            )
        except Exception:
            logger.exception("Phase 3 (extension artifacts) failed")
        lease.heartbeat()

        post = PostLinkingSync(self.loader, state)
        post_linking_changed = False
        try:
            post_stats = post.run(settings_obj=self.settings_obj, context=context, lease=lease)
            # stage-2 idempotent EXTENDS_* repair мог создать counted Relationships без
            # свежего diff'а — фактически созданные рёбра сигналят об изменении графа.
            post_linking_changed = bool((post_stats or {}).get("extends_relationships_created", 0))
        except Exception:
            logger.exception("Phase 4 (post-linking) failed")
        lease.heartbeat()

        # Phase 4.5: SSL API marker refresh.
        # Scoped — для affected routines из BSL apply (body/doc/signature/line/added).
        # Project-wide — когда incremental изменения затронули подсистемы
        # СтандартныеПодсистемы (поднимается флаг context.ssl_owners_dirty).
        try:
            with self.loader.driver.session(
                database=self.settings_obj.neo4j_database
            ) as session:
                if context.ssl_owners_dirty:
                    self.loader.refresh_ssl_api_for_project(
                        session, self.settings_obj.project_name
                    )
                elif context.affected_routines:
                    self.loader.refresh_ssl_api_for_routines(
                        session,
                        self.settings_obj.project_name,
                        context.affected_routines,
                    )
        except Exception:
            logger.exception("Phase 4.5 (SSL API refresh) failed")
        lease.heartbeat()

        # Phase 5: BSL code search delta apply (sidecar sync). Отдельная phase —
        # `PostLinkingSync` владеет graph relinking, а BSL code search lifecycle
        # — отдельная subsystem (Neo4j search nodes + sqlite + epoch/vector
        # status). PostLinkingSync только заполняет `context.code_search_delta`
        # (это делает уже `_apply_bsl`).
        code_search_sync = BslCodeSearchSync(state, self.loader)
        bsl_changed = False
        try:
            bsl_changed = code_search_sync.run(context=context, lease=lease)
        except Exception:
            logger.exception("Phase 5 (BSL code search sync) failed")

        artifact_graph_changed = (
            context.graph_changed() or bool(bsl_changed) or bool(post_linking_changed)
        )
        bsl_indexer = getattr(context, "bsl_code_search_indexer", None)
        cycle_availability = (
            getattr(bsl_indexer, "_embedding_availability", None)
            if bsl_indexer is not None
            else None
        )
        if cycle_availability is None:
            cycle_availability = embedding_availability
        return (
            set(context.metadata_embedding_repass_qns),
            set(context.routine_doc_embedding_repass_ids),
            artifact_graph_changed,
            cycle_availability,
        )

    def _parse_configurations_for_artifacts(
        self,
        base_code_index: Any,
        ext_code_indexes: Dict[str, Any],
    ) -> tuple:
        """Парсит base + extension Configurations для подачи в form workers.

        Использует тот же `MetadataLoader.load_configurations` путь, что full-load
        ([orchestrator.py](app/indexer/orchestrator.py)). Падения логируются — phase 2/3
        продолжатся с None и BINDS_TO ребра не пересоздадутся (graceful degradation,
        но это лучше, чем дроп всего цикла).
        """
        base_cfg: Any = None
        ext_cfgs: Dict[str, Any] = {}
        source = getattr(self.settings_obj, "metadata_source", "txt")
        try:
            from indexer.metadata_loader import MetadataLoader

            ml = MetadataLoader()
            if source == "xml":
                from pathlib import Path as _P

                code_dir = _P(self.settings_obj.code_directory)
                configs = ml.load_configurations(
                    code_dir, code_index=base_code_index, source="xml"
                )
                if configs:
                    base_cfg = configs[0]
            else:
                metadata_dir = getattr(self.settings_obj, "metadata_directory", None)
                if metadata_dir is not None:
                    configs = ml.load_configurations(metadata_dir, source="txt")
                    if configs:
                        base_cfg = configs[0]
        except Exception:
            logger.exception("Phase 2-4: base Configuration parse failed")

        # Extensions.
        try:
            from indexer.metadata_loader import MetadataLoader
            from pathlib import Path as _P

            ml_ext = MetadataLoader()
            extensions_dir = getattr(self.settings_obj, "extensions_directory", None)
            if extensions_dir is not None and extensions_dir.exists():
                for ext_dir_name, ext_idx in ext_code_indexes.items():
                    ext_dir = extensions_dir / ext_dir_name
                    if source == "xml":
                        ext_code_dir = ext_dir / "code"
                        if ext_code_dir.exists():
                            try:
                                configs = ml_ext.load_configurations(
                                    ext_code_dir, code_index=ext_idx, source="xml",
                                    is_extension=True,
                                )
                                if configs:
                                    ext_cfgs[ext_dir_name] = configs[0]
                            except Exception:
                                logger.exception(
                                    "Phase 2-4: ext=%s Configuration parse failed (XML)",
                                    ext_dir_name,
                                )
                    else:
                        ext_meta_dir = ext_dir / "metadata"
                        if ext_meta_dir.exists():
                            try:
                                configs = ml_ext.load_configurations(
                                    ext_meta_dir, source="txt", is_extension=True,
                                )
                                if configs:
                                    ext_cfgs[ext_dir_name] = configs[0]
                            except Exception:
                                logger.exception(
                                    "Phase 2-4: ext=%s Configuration parse failed (TXT)",
                                    ext_dir_name,
                                )
        except Exception:
            logger.exception("Phase 2-4: extension Configuration parse failed")

        return base_cfg, ext_cfgs

    @staticmethod
    def _detect_base_config_name(state: IncrementalLoadingState) -> str:
        """Best-effort: имя базовой конфигурации из configuration_state."""
        try:
            conn = state._connect()
            for source_type in ("xml", "txt"):
                row = conn.execute(
                    "SELECT configuration_qn FROM configuration_state "
                    "WHERE project_name=? AND source_type=? LIMIT 1",
                    (state.project_name, source_type),
                ).fetchone()
                if row and row[0]:
                    full = row[0]
                    prefix = f"{state.project_name}/"
                    return full[len(prefix):] if full.startswith(prefix) else full
        except Exception:
            logger.exception("Phase 2-4: _detect_base_config_name failed")
        return ""

    def _should_run_full_reconcile(self) -> bool:
        # Interval check.
        if self._last_full_scan_at is not None:
            interval_hours = max(
                1, int(self.settings_obj.incremental_full_reconcile_interval_hours)
            )
            elapsed_hours = (time.time() - self._last_full_scan_at) / 3600.0
            if elapsed_hours < interval_hours:
                return False
        # Window check.
        return _within_full_reconcile_window(
            datetime.now(),
            self.settings_obj.incremental_full_reconcile_window_start,
            self.settings_obj.incremental_full_reconcile_window_end,
        )

    # ------------------------------------------------------------------
    # Embedding re-pass
    # ------------------------------------------------------------------

    def _probe_embedding_recovery(
        self, *, description_recovery: bool, object_summary_recovery: bool,
    ):
        """Make the single bounded provider request owned by this recovery cycle."""
        try:
            from graphdb.embedding_service import probe_embedding_availability

            logger.info(
                "Scheduled embedding recovery probe started: descriptions=%s "
                "object_summary=%s",
                description_recovery,
                object_summary_recovery,
            )
            availability = probe_embedding_availability()
            if availability.available:
                logger.info(
                    "Scheduled embedding recovery probe succeeded: dimension=%s",
                    availability.dimension,
                )
            else:
                logger.warning(
                    "Scheduled embedding recovery probe unavailable (%s); "
                    "will retry next scheduled cycle",
                    availability.reason,
                )
            return availability
        except Exception:
            # A probe implementation/configuration error must not fail metadata
            # incremental.  The recoverable state remains and retries next cycle.
            logger.exception("Scheduled embedding recovery probe failed")
            return None

    def _ensure_recovery_vector_indexes(
        self,
        embedding_availability,
        *,
        description_recovery: bool,
        object_summary_recovery: bool,
    ) -> bool:
        """Repair vector DDL and verify target indexes are ONLINE."""
        dimension = getattr(embedding_availability, "dimension", None)
        if not dimension:
            logger.warning(
                "Scheduled embedding recovery cannot ensure vector indexes: "
                "probe dimension is unavailable"
            )
            return False
        required = []
        if description_recovery:
            if getattr(
                self.settings_obj, "enable_routine_description_embedding", False,
            ):
                required.append("vec_routine_doc_description")
            if getattr(
                self.settings_obj, "enable_metadata_description_embedding", False,
            ):
                required.append("vec_metadataobject_description")
        if object_summary_recovery:
            required.append("vec_object_summary_embedding")
        try:
            self.loader.create_vector_indexes(dimension=int(dimension))
            from graphdb.indexes import wait_for_vector_indexes_online

            ready = wait_for_vector_indexes_online(
                self.loader.driver,
                required,
                database=getattr(
                    self.settings_obj, "neo4j_database", "neo4j",
                ),
                timeout_seconds=10.0,
            )
            if ready:
                logger.info(
                    "Scheduled embedding recovery verified vector indexes ONLINE: %s",
                    ", ".join(required) or "none",
                )
            return ready
        except Exception:
            logger.exception("Scheduled embedding recovery vector-index ensure failed")
            return False

    def _run_post_sync_embedding_recovery(
        self, *, embedding_availability=None,
    ) -> None:
        try:
            from graphdb.vector_indexer import VectorIndexer

            vi = VectorIndexer(
                self.loader.driver,
                embedding_availability=embedding_availability,
            )
            asyncio.run(vi.start_indexing())
        except Exception:
            logger.exception("Scheduled full embedding recovery failed")

    def _run_post_sync_embedding_pass(
        self, *, embedding_availability=None,
    ) -> None:
        try:
            from graphdb.vector_indexer import VectorIndexer
        except Exception:
            logger.warning("VectorIndexer unavailable; skipping post-sync embedding re-pass")
            return
        try:
            vi = VectorIndexer(
                self.loader.driver,
                embedding_availability=embedding_availability,
            )
            # Эта обёртка добавлена в фазе 5 (vector_indexer.py).
            if hasattr(vi, "run_metadata_descriptions_pass"):
                asyncio.run(vi.run_metadata_descriptions_pass(self.settings_obj.project_name))
            else:
                logger.warning(
                    "VectorIndexer.run_metadata_descriptions_pass not implemented; "
                    "post-sync embedding re-pass skipped"
                )
        except Exception:
            logger.exception("Post-sync embedding re-pass failed")

    def _run_post_sync_routine_embedding_pass(
        self, *, embedding_availability=None,
    ) -> None:
        try:
            from graphdb.vector_indexer import VectorIndexer
        except Exception:
            logger.warning("VectorIndexer unavailable; skipping routine embedding re-pass")
            return
        try:
            vi = VectorIndexer(
                self.loader.driver,
                embedding_availability=embedding_availability,
            )
            asyncio.run(vi.run_routine_descriptions_pass(self.settings_obj.project_name))
        except Exception:
            logger.exception("Post-sync routine embedding re-pass failed")

    def _run_post_sync_object_summary_pass(
        self,
        state: IncrementalLoadingState,
        report: IncrementalReport,
        *,
        embedding_availability=None,
    ) -> bool:
        """Run bounded object-summary reconciliation outside scheduler_lock."""
        try:
            from object_summary.recoil import run_scheduled_object_summary_pass
            stats = run_scheduled_object_summary_pass(
                self.loader.driver,
                state,
                report,
                embedding_availability=embedding_availability,
            )
            return bool(stats.hash_backfilled or stats.succeeded)
        except Exception:
            logger.exception("Post-sync object-summary pass failed")
            return False


def run_incremental_once(
    *,
    loader: Any,
    settings_obj: Any,
    state_path: Path,
    embedding_availability: Optional["EmbeddingAvailability"] = None,
) -> tuple[bool, Optional[float], bool]:
    """Синхронный startup-цикл инкрементальной загрузки.

    open state -> validate source -> один _cycle под локом -> close state.
    Cycle включает MetadataIncrementalSync.run() и xml_full_scan_run (если
    активен XML и попали в окно). Post-sync metadata embedding re-pass
    пропускается: vector indexer стартует следом и сам покрывает изменённые
    метаданные.

    Возвращает (success, last_full_scan_at, cycle_ran).
    - success: validation source прошла; ничего не сломалось.
    - last_full_scan_at: не None, если XML full scan действительно отработал
      в этом процессе. Пробрасывается в periodic scheduler, чтобы избежать
      дубль full scan при рестарте посреди окна.
    - cycle_ran: True если этот процесс реально взял scheduler_lock и
      выполнил sync.run(). False если конкурентный worker удерживал lock —
      этот процесс не блокируется ожиданием, но caller должен залогировать
      пропуск явно (фоновые индексеры стартуют как degraded mode).
    """
    scheduler = IncrementalLoadingScheduler(
        loader=loader,
        settings_obj=settings_obj,
        state_path=state_path,
        run_first_cycle=False,
    )
    state = IncrementalLoadingState(state_path, settings_obj.project_name)
    try:
        if not scheduler._detect_and_validate_source(state):
            return False, None, False
        # Startup cycle: vector DDL uses the bounded embedding probe, and the
        # owned EmbeddingAvailability flows to BSL Phase 5 (which runs inside
        # this cycle, before the post-bootstrap pipeline).
        cycle_ran = scheduler._cycle(
            state,
            include_xml_full_scan=True,
            include_post_sync_embedding=False,
            use_startup_probe_for_vectors=True,
            embedding_availability=embedding_availability,
        )
        return True, scheduler._last_full_scan_at, cycle_ran
    finally:
        state.close()
