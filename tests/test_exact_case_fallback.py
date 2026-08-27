from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

from _dependency_stubs import ensure_config_stub, ensure_neo4j_stubs  # noqa: E402

ensure_config_stub(
    response_format="json",
    response_compact_refs=True,
    response_json_compact=True,
    enable_debug=False,
    query_default_limit=50,
    query_max_results=200,
    project_name="P",
    allowed_projects=["P"],
    vec_max_category_filters=5,
)
ensure_neo4j_stubs(loader=True)

from mcpsrv import typed_tools  # noqa: E402


class _FakeMcp:
    def __init__(self) -> None:
        self.fn = None

    def tool(self):
        def decorator(fn):
            self.fn = fn
            return fn

        return decorator


class ExactCaseFallbackTests(unittest.TestCase):
    def test_get_metadata_retries_case_insensitive_after_indexed_miss(self) -> None:
        calls = []
        row = {
            "config_name": "Base",
            "category": "Документы",
            "name": "СчетФактураВыданный",
            "qualified_name": "P/Base/Документы/СчетФактураВыданный",
            "config_qn": "P/Base",
            "is_extension": False,
        }

        def run_query(_loader, cypher, _params, _project):
            calls.append(cypher)
            return [row] if "toLower(m.name) = toLower($name)" in cypher else []

        for object_name in ("счетфактуравыданный", "СчЕтФаКтУрАвЫдАнНыЙ"):
            with self.subTest(object_name=object_name):
                calls.clear()
                with mock.patch.object(typed_tools, "_init_loader", return_value=object()), \
                     mock.patch.object(typed_tools, "_resolve_project", return_value="P"), \
                     mock.patch.object(typed_tools, "resolve_config", return_value=None), \
                     mock.patch.object(typed_tools, "default_base_config", return_value="Base"), \
                     mock.patch.object(typed_tools, "_run_query", side_effect=run_query):
                    text = typed_tools.get_metadata(
                        mode="objects",
                        object_name=object_name,
                        object_match="exact",
                        limit=5,
                    )

                parsed = json.loads(text)
                self.assertEqual(parsed["page"]["returned"], 1)
                self.assertEqual(len(calls), 2)
                self.assertIn("m.name = $name", calls[0])
                self.assertIn("toLower(m.name) = toLower($name)", calls[1])

    def test_child_exact_query_remains_case_insensitive(self) -> None:
        calls = []

        def run_query(_loader, cypher, _params, _project):
            calls.append(cypher)
            if "is_extension: true" in cypher:
                return []
            return [{
                "config_name": "Base",
                "category": "Документы",
                "object": "Акт",
                "owner_qn": "P/Base/Документы/Акт",
                "name": "Контрагент",
                "qualified_name": "P/Base/Документы/Акт/Attribute/Контрагент",
            }]

        for element_name in ("контрагент", "КоНтРаГеНт"):
            with self.subTest(element_name=element_name):
                calls.clear()
                with mock.patch.object(typed_tools, "_init_loader", return_value=object()), \
                     mock.patch.object(typed_tools, "_resolve_project", return_value="P"), \
                     mock.patch.object(typed_tools, "resolve_config", return_value=None), \
                     mock.patch.object(typed_tools, "_run_query", side_effect=run_query):
                    text = typed_tools.find_metadata_elements(
                        "attribute", element_name, element_match="exact", limit=5,
                    )

                parsed = json.loads(text)
                self.assertEqual(parsed["page"]["returned"], 1)
                query = next(q for q in calls if "HAS_ATTRIBUTE" in q)
                self.assertIn("toLower(a.name) = toLower($name)", query)

    def test_routine_exact_retries_name_norm_after_canonical_miss(self) -> None:
        mcp = _FakeMcp()
        typed_tools._register_search_bsl_routines(mcp)
        self.assertIsNotNone(mcp.fn)
        calls = []
        row = {
            "name": "ПолучитьКурсВалюты",
            "routine_type": "Function",
            "export": True,
            "directives": [],
            "id": "routine-1",
            "config_name": "Base",
            "owner_qn": "P/Base/ОбщиеМодули/РаботаСКурсамиВалют",
            "owner_category": "ОбщиеМодули",
            "signature": "Функция ПолучитьКурсВалюты() Экспорт",
            "file_path": "code/CommonModules/РаботаСКурсамиВалют/Module.bsl",
            "line": 10,
            "module_type": "CommonModule",
        }

        def run_query(_loader, cypher, _params, _project):
            calls.append(cypher)
            return [row] if "r.name_norm = toLower($text)" in cypher else []

        for search_text in ("получитькурсвалюты", "ПоЛуЧиТьКуРсВаЛюТы"):
            with self.subTest(search_text=search_text):
                calls.clear()
                with mock.patch.object(typed_tools, "_init_loader", return_value=object()), \
                     mock.patch.object(typed_tools, "_resolve_project", return_value="P"), \
                     mock.patch.object(typed_tools, "resolve_config", return_value=None), \
                     mock.patch.object(typed_tools, "default_base_config", return_value="Base"), \
                     mock.patch.object(typed_tools, "_run_query", side_effect=run_query):
                    text = mcp.fn(
                        mode="name",
                        search_text=search_text,
                        search_match="exact",
                        limit=5,
                    )

                parsed = json.loads(text)
                self.assertEqual(parsed["page"]["returned"], 1)
                self.assertEqual(len(calls), 2)
                self.assertIn("name: $text", calls[0])
                self.assertIn("r.name_norm = toLower($text)", calls[1])


if __name__ == "__main__":
    unittest.main()
