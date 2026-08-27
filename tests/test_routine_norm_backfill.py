from __future__ import annotations

import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

from _dependency_stubs import ensure_config_stub, ensure_neo4j_stubs  # noqa: E402

ensure_config_stub()
ensure_neo4j_stubs()

from graphdb.indexes import (  # noqa: E402
    _ROUTINE_NORM_BACKFILL_BATCH,
    backfill_routine_norm_fields,
)


class _FakeResult:
    def __init__(self, updated: int) -> None:
        self._updated = updated

    def single(self):
        return {"updated": self._updated}


class _FakeSession:
    def __init__(self, updates) -> None:
        self.updates = list(updates)
        self.limits = []

    def run(self, query, **params):
        self.limits.append(params["limit"])
        if "name_norm IS NULL" not in query:
            raise AssertionError(query)
        return _FakeResult(self.updates.pop(0))


class BackfillRoutineNormTests(unittest.TestCase):
    def test_batch_query_limits_and_filters_null(self) -> None:
        self.assertIn("LIMIT $limit", _ROUTINE_NORM_BACKFILL_BATCH)
        self.assertIn("r.name_norm IS NULL", _ROUTINE_NORM_BACKFILL_BATCH)
        self.assertNotIn("IN TRANSACTIONS", _ROUTINE_NORM_BACKFILL_BATCH)

    def test_loops_until_short_batch(self) -> None:
        session = _FakeSession([2000, 2000, 17])
        self.assertEqual(backfill_routine_norm_fields(session, batch_size=2000), 4017)
        self.assertEqual(session.limits, [2000, 2000, 2000])

    def test_empty_graph(self) -> None:
        session = _FakeSession([0])
        self.assertEqual(backfill_routine_norm_fields(session, batch_size=2000), 0)


if __name__ == "__main__":
    unittest.main()
