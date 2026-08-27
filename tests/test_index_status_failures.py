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
    from graphdb import bsl_code_indexer
    from graphdb.object_summary_pipeline import ObjectSummaryIndexer
    from graphdb.vector_indexer import VectorIndexer
    from incremental.scheduler import IncrementalLoadingScheduler
    from mcpsrv import index_status, server
    from object_summary import coordinator
except ImportError as exc:  # pragma: no cover - host without runtime deps
    raise unittest.SkipTest(f"runtime dependencies unavailable: {exc}") from exc


def _settings() -> SimpleNamespace:
    return SimpleNamespace(
        incremental_loading_enabled=True,
        enable_routine_description_embedding=True,
        enable_metadata_description_embedding=False,
        enable_bsl_code_search=True,
        object_summary_enabled=True,
    )


class IndexStatusFailurePathTests(unittest.TestCase):
    def setUp(self) -> None:
        index_status.init_from_settings(_settings())

    def test_scheduler_crash_terminalizes_incremental(self) -> None:
        scheduler = object.__new__(IncrementalLoadingScheduler)
        with mock.patch.object(
            scheduler, "_main_loop", side_effect=RuntimeError("private detail")
        ):
            scheduler.run()

        task = index_status.build_status_payload()["background_tasks"]["INCREMENTAL"]
        self.assertEqual("failed", task["status"])
        self.assertEqual("preflight_failed", task["error_code"])
        self.assertNotIn("private", str(task))

    def test_fatal_incremental_blocks_pending_startup_pipelines(self) -> None:
        server._mark_pending_startup_pipelines_failed()
        tasks = index_status.build_status_payload()["background_tasks"]

        self.assertEqual("pending", tasks["INCREMENTAL"]["status"])
        for name in ("EMBEDDING", "BSL", "OBJECT_SUMMARY"):
            self.assertEqual("failed", tasks[name]["status"])
            self.assertEqual("preflight_failed", tasks[name]["error_code"])
            self.assertEqual(1, tasks[name]["failed"])
            self.assertIn("ошибка INCREMENTAL", tasks[name]["note"])

    def test_vector_worker_exception_is_visible_to_coordinator(self) -> None:
        class Worker:
            worker_id = 1
            had_error = False
            _outage = None

            async def run(self) -> None:
                raise RuntimeError("worker failed")

        worker = Worker()
        indexer = object.__new__(VectorIndexer)
        asyncio.run(indexer._run_worker(worker))
        self.assertTrue(worker.had_error)

    def test_bsl_constructor_failure_does_not_leave_pending(self) -> None:
        loader = SimpleNamespace(driver=object())
        with (
            mock.patch.object(
                bsl_code_indexer.settings, "enable_bsl_code_search", True
            ),
            mock.patch.object(bsl_code_indexer.time, "sleep", return_value=None),
            mock.patch.object(
                bsl_code_indexer,
                "BslCodeSearchIndexer",
                side_effect=RuntimeError("sqlite init failed"),
            ),
        ):
            thread = bsl_code_indexer.start_bsl_code_indexing_background(loader)
            self.assertIsNotNone(thread)
            thread.join(timeout=5)

        task = index_status.build_status_payload()["background_tasks"]["BSL"]
        self.assertEqual("failed", task["status"])
        self.assertEqual("unexpected_error", task["error_code"])
        self.assertEqual(1, task["failed"])

    def test_bsl_embedding_outage_keeps_specific_error_code(self) -> None:
        indexer = object.__new__(bsl_code_indexer.BslCodeSearchIndexer)
        generation = index_status.begin(
            "BSL", "B", "bsl_phase_b", total=None
        )
        indexer._status_generation = generation
        indexer._status_failed = False
        indexer._status_failed_items = 0
        indexer._status_error_code = ""
        indexer._bsl_vector_enabled = lambda: True
        indexer._run_phase_b_and_finalize = mock.Mock(
            side_effect=bsl_code_indexer.EmbeddingUnavailableError("offline")
        )

        with mock.patch.object(bsl_code_indexer, "trim_process_memory"):
            outcome = indexer._safe_run_phase_b_and_finalize("scope", 1)

        self.assertEqual(bsl_code_indexer.PhaseBOutcome.FAILED, outcome)
        self.assertEqual("provider_unavailable", indexer._status_error_code)

    def test_object_summary_exception_publishes_failed_count(self) -> None:
        indexer = ObjectSummaryIndexer(object())
        with (
            mock.patch(
                "graphdb.object_summary_pipeline.settings.object_summary_enabled",
                True,
            ),
            mock.patch.object(coordinator, "try_acquire", return_value=True),
            mock.patch.object(coordinator, "release"),
            mock.patch.object(
                indexer,
                "_start_owned",
                new=mock.AsyncMock(side_effect=RuntimeError("private detail")),
            ),
            self.assertRaises(RuntimeError),
        ):
            asyncio.run(indexer.start())

        task = index_status.build_status_payload()["background_tasks"][
            "OBJECT_SUMMARY"
        ]
        self.assertEqual("failed", task["status"])
        self.assertEqual(1, task["failed"])
        self.assertNotIn("private", str(task))


if __name__ == "__main__":
    unittest.main()
