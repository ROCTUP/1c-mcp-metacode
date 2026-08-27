from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

from _dependency_stubs import ensure_config_stub  # noqa: E402

ensure_config_stub(project_name="БУХ_ПРОД")

from mcpsrv import resolvers  # noqa: E402


class _FakeLoader:
    def __init__(self, rows=None):
        self.rows = rows if rows is not None else [
            {
                "category_name": "Документы",
                "name": "СчетФактураВыданный",
                "qualified_name": "БУХ_ПРОД/БУХ_ПРОД/Документы/СчетФактураВыданный",
                "qn": "БУХ_ПРОД/БУХ_ПРОД/Документы/СчетФактураВыданный",
            }
        ]
        self.calls = []

    def execute_query_readonly(self, cypher, params=None):
        self.calls.append((cypher, params or {}))
        return list(self.rows)


class ResolverScopeTests(unittest.TestCase):
    def setUp(self) -> None:
        resolvers._BASE_CONFIG_CACHE.clear()

    def test_short_ref_map_seek_uses_project_and_base_config(self) -> None:
        loader = _FakeLoader()
        with mock.patch.object(resolvers, "default_base_config", return_value="БУХ_ПРОД"):
            qn = resolvers.normalize_qn_ref(
                loader, "Документы.СчетФактураВыданный", "БУХ_ПРОД", None,
            )
        self.assertEqual(qn, "БУХ_ПРОД/БУХ_ПРОД/Документы/СчетФактураВыданный")
        self.assertEqual(len(loader.calls), 1)
        cypher, params = loader.calls[0]
        self.assertIn("project_name: $project", cypher)
        self.assertIn("config_name: $config_name", cypher)
        self.assertIn("category_name: $category", cypher)
        self.assertIn("name: $name", cypher)
        self.assertNotIn("MATCH (n)", cypher)
        self.assertNotIn("toLower(m.category_name)", cypher)
        self.assertEqual(params["project"], "БУХ_ПРОД")
        self.assertEqual(params["config_name"], "БУХ_ПРОД")
        self.assertEqual(params["name"], "СчетФактураВыданный")
        self.assertEqual(params["category"], "Документы")

    def test_full_qn_uses_exact_label_union(self) -> None:
        loader = _FakeLoader()
        qn = "БУХ_ПРОД/БУХ_ПРОД/Документы/СчетФактураВыданный"
        got = resolvers.normalize_qn_ref(loader, qn, "БУХ_ПРОД", None)
        self.assertEqual(got, qn)
        self.assertTrue(loader.calls)
        cypher, params = loader.calls[0]
        self.assertIn("MATCH (n:MetadataObject {qualified_name: $ref})", cypher)
        self.assertEqual(params["ref"], qn)
        self.assertNotIn("toLower(n.qualified_name)", cypher)

    def test_strict_resolve_pins_base_config(self) -> None:
        loader = _FakeLoader()
        with mock.patch.object(resolvers, "default_base_config", return_value="БУХ_ПРОД"):
            row = resolvers._resolve_object_strictly(
                loader, "Документы.СчетФактураВыданный", "БУХ_ПРОД", None,
            )
        self.assertEqual(row["name"], "СчетФактураВыданный")
        cypher, params = loader.calls[0]
        self.assertIn("config_name: $config_name", cypher)
        self.assertEqual(params["config_name"], "БУХ_ПРОД")
        self.assertNotIn("MATCH (n)", cypher)


if __name__ == "__main__":
    unittest.main()
