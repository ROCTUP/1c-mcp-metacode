from __future__ import annotations

import importlib.util
import inspect
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))


from _dependency_stubs import ensure_config_stub  # noqa: E402

ensure_config_stub(
    project_name="TEST",
    neo4j_database="neo4j",
    enable_routine_description_embedding=True,
    enable_metadata_description_embedding=False,
    object_summary_categories=["Справочники", "Документы"],
    object_summary_generate_for_extensions=False,
    object_summary_extension_names=["*"],
    object_summary_extension_object_scope="own",
)

if "indexer" not in sys.modules:
    _indexer_pkg = types.ModuleType("indexer")
    _indexer_pkg.__path__ = [str(APP / "indexer")]
    sys.modules["indexer"] = _indexer_pkg

_spec = importlib.util.spec_from_file_location(
    "indexer.index_inventory",
    APP / "indexer" / "index_inventory.py",
)
index_inventory = importlib.util.module_from_spec(_spec)
sys.modules["indexer.index_inventory"] = index_inventory
_spec.loader.exec_module(index_inventory)

from graphdb import object_summary_queries  # noqa: E402


class _FakeResult:
    def __init__(self, n: int) -> None:
        self._n = n

    def single(self):
        return {"n": self._n}


class _FakeSession:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.queries = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def run(self, cypher, **params):
        self.queries.append((cypher, params))
        return _FakeResult(self.handler(cypher, params))


class _FakeDriver:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.sessions = []

    def session(self, **_kwargs):
        session = _FakeSession(self.handler)
        self.sessions.append(session)
        return session


def _settings(**overrides):
    values = {
        "project_name": "TEST",
        "neo4j_database": "neo4j",
        "enable_routine_description_embedding": True,
        "enable_metadata_description_embedding": False,
        "object_summary_categories": ["Справочники", "Документы"],
        "object_summary_generate_for_extensions": False,
        "object_summary_extension_names": ["*"],
        "object_summary_extension_object_scope": "own",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class IndexInventoryTests(unittest.TestCase):
    def test_embedding_flags_select_routine_and_metadata_queries(self) -> None:
        seen = []

        def handler(cypher, _params):
            seen.append(cypher)
            if "doc_description" in cypher:
                return 10
            if "Синоним" in cypher:
                return 5
            return 0

        driver = _FakeDriver(handler)
        both = index_inventory.count_embedding_universe(
            driver,
            project_name="TEST",
            include_routines=True,
            include_metadata=True,
        )
        self.assertEqual(15, both)
        self.assertEqual(2, len(seen))
        self.assertTrue(any("doc_description" in query for query in seen))
        self.assertTrue(any("Синоним" in query for query in seen))
        self.assertTrue(all("IS NULL" not in query for query in seen))

        seen.clear()
        routines_only = index_inventory.count_embedding_universe(
            _FakeDriver(handler),
            project_name="TEST",
            include_routines=True,
            include_metadata=False,
        )
        self.assertEqual(10, routines_only)
        self.assertEqual(1, len(seen))
        self.assertIn("doc_description", seen[0])

        self.assertEqual(
            0,
            index_inventory.count_embedding_universe(
                _FakeDriver(handler),
                project_name="TEST",
                include_routines=False,
                include_metadata=False,
            ),
        )

    def test_collect_reuses_statistics_and_respects_embedding_flags(self) -> None:
        def handler(cypher, _params):
            if "doc_description" in cypher:
                return 3
            if "Синоним" in cypher:
                return 7
            if "category_name" in cypher:
                return 20
            return 0

        counts = index_inventory.collect_index_object_counts(
            _FakeDriver(handler),
            {"MetadataObject": 17971, "Routine": 720993},
            settings_obj=_settings(
                enable_routine_description_embedding=True,
                enable_metadata_description_embedding=True,
            ),
        )
        self.assertEqual(
            {
                "INCREMENTAL": 17971,
                "EMBEDDING": 10,
                "BSL": 720993,
                "OBJECT_SUMMARY": 20,
            },
            counts,
        )

        routine_only = index_inventory.collect_index_object_counts(
            _FakeDriver(handler),
            {"MetadataObject": 100, "Routine": 200},
            settings_obj=_settings(
                enable_routine_description_embedding=True,
                enable_metadata_description_embedding=False,
            ),
        )
        self.assertEqual(3, routine_only["EMBEDDING"])

    def test_object_summary_universe_queries_omit_missing_path_filter(self) -> None:
        base_src = inspect.getsource(object_summary_queries.count_summary_universe)
        ext_src = inspect.getsource(object_summary_queries.count_extension_universe)
        backlog_src = inspect.getsource(object_summary_queries.count_generation_candidates)
        self.assertNotIn("object_summary_path IS NULL", base_src)
        self.assertNotIn("object_summary_path IS NULL", ext_src)
        self.assertIn("object_summary_path IS NULL", backlog_src)
        self.assertIn("NOT m.config_name CONTAINS '$ext$'", base_src)
        self.assertIn("CONTAINS '$ext$'", ext_src)

    def test_object_summary_universe_adds_extensions_when_enabled(self) -> None:
        def handler(cypher, _params):
            if "$ext$" in cypher and "CONTAINS" in cypher and "NOT m.config_name" not in cypher:
                return 4
            if "category_name" in cypher:
                return 11
            return 0

        with mock.patch.object(index_inventory, "settings", _settings()):
            total = index_inventory.count_object_summary_universe(
                _FakeDriver(handler),
                project_name="TEST",
                settings_obj=_settings(object_summary_generate_for_extensions=True),
            )
        self.assertEqual(15, total)


if __name__ == "__main__":
    unittest.main()
