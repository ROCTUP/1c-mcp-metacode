from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

try:
    from graphdb import embedding_service, vector_indexer
    from graphdb.embedding_service import EmbeddingAvailability
    from graphdb.vector_indexer import VectorIndexer
    from incremental import scheduler as scheduler_module
    from incremental.scheduler import (
        IncrementalLoadingScheduler,
        _embedding_recovery_targets,
    )
    from mcpsrv import index_status, runtime_state
except ImportError as exc:  # pragma: no cover - host without runtime deps
    raise unittest.SkipTest(f"runtime dependencies unavailable: {exc}") from exc


def _settings(**overrides) -> SimpleNamespace:
    values = {
        "project_name": "TEST",
        "metadata_source": "txt",
        "neo4j_database": "neo4j",
        "incremental_loading_enabled": True,
        "incremental_loading_schedule_enabled": True,
        "incremental_loading_interval_minutes": 60,
        "incremental_startup_lock_takeover": False,
        "enable_routine_description_embedding": True,
        "enable_metadata_description_embedding": True,
        "enable_bsl_code_search": True,
        "object_summary_enabled": False,
        "web_console_enabled": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _empty_report() -> SimpleNamespace:
    return SimpleNamespace(
        embedding_repass_needed_qns=set(),
        added_qns=set(),
        changed_qns=set(),
        deleted_qns=set(),
        extension_reports={},
        errors=[],
        removed_extension_scopes=[],
        has_graph_changes=False,
        detailed_summary_lines=lambda: [],
    )


def _mark_description_provider_unavailable() -> None:
    generation = index_status.begin(
        "EMBEDDING", "PREFLIGHT", "embedding_preflight", total=1,
    )
    index_status.finish(
        "EMBEDDING",
        generation,
        "failed",
        "provider_unavailable",
        done=1,
        total=1,
        failed=1,
    )
    runtime_state.set_degraded_reason(
        "embedding:routine_metadata",
        "embedding unavailable: timeout",
    )


class ScheduledEmbeddingRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        runtime_state.clear_degraded_reason("embedding:routine_metadata")
        runtime_state.clear_degraded_reason("embedding:object_summary")

    def tearDown(self) -> None:
        runtime_state.clear_degraded_reason("embedding:routine_metadata")
        runtime_state.clear_degraded_reason("embedding:object_summary")

    def _scheduler_fixture(self, settings_obj: SimpleNamespace):
        loader = mock.Mock()
        loader.driver = object()
        scheduler = IncrementalLoadingScheduler(
            loader=loader,
            settings_obj=settings_obj,
            state_path=Path("unused.sqlite"),
            run_first_cycle=False,
        )
        state = mock.Mock()
        state.try_acquire_lock.return_value = True
        state.list_pending_extension_cleanups.return_value = []
        report = _empty_report()
        return scheduler, loader, state, report

    def test_recovery_targets_are_state_driven(self) -> None:
        settings_obj = _settings(object_summary_enabled=True)
        index_status.init_from_settings(settings_obj)
        self.assertEqual(
            (False, False), _embedding_recovery_targets(settings_obj)
        )

        _mark_description_provider_unavailable()
        self.assertEqual(
            (True, False), _embedding_recovery_targets(settings_obj)
        )

        runtime_state.set_degraded_reason(
            "embedding:object_summary",
            "embedding unavailable: timeout",
        )
        self.assertEqual(
            (True, True), _embedding_recovery_targets(settings_obj)
        )

        runtime_state.clear_degraded_reason("embedding:routine_metadata")
        generation = index_status.begin(
            "EMBEDDING", "METADATA", "embedding_metadata", total=1,
        )
        index_status.finish(
            "EMBEDDING",
            generation,
            "failed",
            "partial_failure",
            done=0,
            total=1,
            failed=1,
        )
        self.assertEqual(
            (True, True), _embedding_recovery_targets(settings_obj)
        )

    def test_empty_scheduled_cycle_recovers_without_restart_or_delta(self) -> None:
        settings_obj = _settings()
        index_status.init_from_settings(settings_obj)
        _mark_description_provider_unavailable()
        scheduler, loader, state, report = self._scheduler_fixture(settings_obj)
        availability = EmbeddingAvailability(
            enabled=True, available=True, dimension=4096,
        )
        sync = mock.Mock()
        sync.run.return_value = report

        with (
            mock.patch.object(
                scheduler_module, "MetadataIncrementalSync", return_value=sync,
            ),
            mock.patch.object(
                scheduler,
                "_run_artifact_phases",
                return_value=(set(), set(), False, None),
            ) as artifacts,
            mock.patch.object(
                scheduler, "_run_post_sync_embedding_recovery",
            ) as recover,
            mock.patch.object(
                embedding_service,
                "probe_embedding_availability",
                return_value=availability,
            ) as probe,
            mock.patch(
                "graphdb.indexes.wait_for_vector_indexes_online",
                return_value=True,
            ) as indexes_online,
        ):
            self.assertTrue(scheduler._cycle(state))

        probe.assert_called_once_with()
        loader.create_vector_indexes.assert_called_once_with(dimension=4096)
        self.assertIsNone(
            artifacts.call_args.kwargs["embedding_availability"],
        )
        indexes_online.assert_called_once()
        recover.assert_called_once_with(embedding_availability=availability)
        incremental = index_status.build_status_payload()["background_tasks"][
            "INCREMENTAL"
        ]
        self.assertEqual("completed", incremental["status"])

    def test_healthy_cycle_makes_no_paid_probe(self) -> None:
        settings_obj = _settings()
        index_status.init_from_settings(settings_obj)
        scheduler, loader, state, report = self._scheduler_fixture(settings_obj)
        sync = mock.Mock()
        sync.run.return_value = report

        with (
            mock.patch.object(
                scheduler_module, "MetadataIncrementalSync", return_value=sync,
            ),
            mock.patch.object(
                scheduler,
                "_run_artifact_phases",
                return_value=(set(), set(), False, None),
            ),
            mock.patch.object(
                scheduler, "_run_post_sync_embedding_recovery",
            ) as recover,
            mock.patch.object(
                embedding_service, "probe_embedding_availability",
            ) as probe,
        ):
            self.assertTrue(scheduler._cycle(state))

        probe.assert_not_called()
        recover.assert_not_called()
        loader.create_vector_indexes.assert_not_called()

    def test_unavailable_provider_is_probed_once_per_degraded_cycle(self) -> None:
        settings_obj = _settings()
        index_status.init_from_settings(settings_obj)
        _mark_description_provider_unavailable()
        scheduler, loader, state, report = self._scheduler_fixture(settings_obj)
        unavailable = EmbeddingAvailability(
            enabled=True,
            available=False,
            reason="timeout",
        )
        sync = mock.Mock()
        sync.run.return_value = report

        with (
            mock.patch.object(
                scheduler_module, "MetadataIncrementalSync", return_value=sync,
            ),
            mock.patch.object(
                scheduler,
                "_run_artifact_phases",
                return_value=(set(), set(), False, None),
            ),
            mock.patch.object(
                scheduler, "_run_post_sync_embedding_recovery",
            ) as recover,
            mock.patch.object(
                embedding_service,
                "probe_embedding_availability",
                return_value=unavailable,
            ) as probe,
        ):
            self.assertTrue(scheduler._cycle(state))
            self.assertTrue(scheduler._cycle(state))

        self.assertEqual(2, probe.call_count)
        recover.assert_not_called()
        loader.create_vector_indexes.assert_not_called()

    def test_lock_denied_cycle_makes_no_recovery_probe(self) -> None:
        settings_obj = _settings()
        index_status.init_from_settings(settings_obj)
        _mark_description_provider_unavailable()
        scheduler, loader, state, _ = self._scheduler_fixture(settings_obj)
        state.try_acquire_lock.return_value = False

        with mock.patch.object(
            embedding_service, "probe_embedding_availability",
        ) as probe:
            self.assertFalse(scheduler._cycle(state))

        probe.assert_not_called()
        loader.create_vector_indexes.assert_not_called()

    def test_routine_and_metadata_delta_use_one_full_status_owner(self) -> None:
        settings_obj = _settings()
        index_status.init_from_settings(settings_obj)
        scheduler, _, state, report = self._scheduler_fixture(settings_obj)
        report.embedding_repass_needed_qns = {"metadata-qn"}
        sync = mock.Mock()
        sync.run.return_value = report

        with (
            mock.patch.object(
                scheduler_module, "MetadataIncrementalSync", return_value=sync,
            ),
            mock.patch.object(
                scheduler,
                "_run_artifact_phases",
                return_value=(
                    {"metadata-qn"}, {"routine-id"}, False, None,
                ),
            ),
            mock.patch.object(
                scheduler, "_run_post_sync_embedding_recovery",
            ) as full_pass,
            mock.patch.object(
                scheduler, "_run_post_sync_routine_embedding_pass",
            ) as routine_pass,
            mock.patch.object(
                scheduler, "_run_post_sync_embedding_pass",
            ) as metadata_pass,
        ):
            self.assertTrue(scheduler._cycle(state))

        full_pass.assert_not_called()
        routine_pass.assert_called_once()
        metadata_pass.assert_called_once()


class VectorRecoveryCompletionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings_obj = _settings()
        index_status.init_from_settings(self.settings_obj)
        _mark_description_provider_unavailable()

    def tearDown(self) -> None:
        runtime_state.clear_degraded_reason("embedding:routine_metadata")

    def test_full_pass_marks_completed_and_clears_degraded(self) -> None:
        availability = EmbeddingAvailability(
            enabled=True, available=True, dimension=4096,
        )
        indexer = VectorIndexer(
            object(), embedding_availability=availability,
        )
        outcome = SimpleNamespace(
            had_error=False,
            outage_exhausted=False,
            outage_reason="",
            total_failed=0,
            total_processed=0,
            total=0,
            deferred=0,
        )

        with (
            mock.patch.object(
                vector_indexer.settings,
                "enable_routine_description_embedding",
                True,
            ),
            mock.patch.object(
                vector_indexer.settings,
                "enable_metadata_description_embedding",
                True,
            ),
            mock.patch.object(
                indexer, "_check_vector_index_exists", return_value=True,
            ),
            mock.patch.object(
                vector_indexer, "get_embedding_service", return_value=object(),
            ),
            mock.patch.object(
                indexer, "_ensure_project_fingerprint", new=mock.AsyncMock(),
            ),
            mock.patch.object(
                indexer,
                "_index_routine_descriptions",
                new=mock.AsyncMock(return_value=outcome),
            ),
            mock.patch.object(
                indexer,
                "_index_metadata_descriptions",
                new=mock.AsyncMock(return_value=outcome),
            ),
        ):
            asyncio.run(indexer.start_indexing())

        embedding = index_status.build_status_payload()["background_tasks"][
            "EMBEDDING"
        ]
        self.assertEqual("completed", embedding["status"])
        self.assertNotIn(
            "embedding:routine_metadata",
            runtime_state.get_degraded_reasons(),
        )

    def test_partial_pass_remains_a_recovery_target(self) -> None:
        availability = EmbeddingAvailability(
            enabled=True, available=True, dimension=4096,
        )
        indexer = VectorIndexer(
            object(), embedding_availability=availability,
        )
        incomplete = SimpleNamespace(
            had_error=True,
            outage_exhausted=False,
            outage_reason="",
            total_failed=1,
            total_processed=0,
            total=1,
            deferred=1,
        )

        with (
            mock.patch.object(
                vector_indexer.settings,
                "enable_routine_description_embedding",
                True,
            ),
            mock.patch.object(
                vector_indexer.settings,
                "enable_metadata_description_embedding",
                True,
            ),
            mock.patch.object(
                indexer, "_check_vector_index_exists", return_value=True,
            ),
            mock.patch.object(
                vector_indexer, "get_embedding_service", return_value=object(),
            ),
            mock.patch.object(
                indexer, "_ensure_project_fingerprint", new=mock.AsyncMock(),
            ),
            mock.patch.object(
                indexer,
                "_index_routine_descriptions",
                new=mock.AsyncMock(return_value=incomplete),
            ),
            mock.patch.object(
                indexer,
                "_index_metadata_descriptions",
                new=mock.AsyncMock(return_value=incomplete),
            ),
        ):
            asyncio.run(indexer.start_indexing())

        embedding = index_status.build_status_payload()["background_tasks"][
            "EMBEDDING"
        ]
        self.assertEqual("partial_failure", embedding["error_code"])
        self.assertIn(
            "embedding:routine_metadata",
            runtime_state.get_degraded_reasons(),
        )
        self.assertEqual(
            (True, False), _embedding_recovery_targets(self.settings_obj)
        )


if __name__ == "__main__":
    unittest.main()
