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
    project_name="БУХ_ПРОД",
)
ensure_neo4j_stubs(loader=True)

from graphdb.movements import (  # noqa: E402
    iter_movement_refs,
    register_seek_categories,
)
from graphdb.types import normalize_type_for_display  # noqa: E402
from mcpsrv.typed_tools import (  # noqa: E402
    _compose_usages_ref,
    _paths_result_categories,
    _plain_usage_path,
    _resolve_register_targets,
    _resolve_usages_target_qns,
    _shape_find_metadata_usages_result,
    find_metadata_usages,
)


class UsagePathTests(unittest.TestCase):
    def test_plain_attribute_path_drops_section(self) -> None:
        self.assertEqual(
            _plain_usage_path(
                "Документы", "АктОРасхождениях", "Контрагент", kind="attribute",
            ),
            "Документы.АктОРасхождениях.Контрагент",
        )

    def test_plain_tabular_keeps_tp_name(self) -> None:
        self.assertEqual(
            _plain_usage_path(
                "Документы", "АвансовыйОтчет", "Контрагент",
                kind="tabular_attribute", tabular_name="ВозвратнаяТара",
            ),
            "Документы.АвансовыйОтчет.ВозвратнаяТара.Контрагент",
        )

    def test_compose_ref_adds_category(self) -> None:
        self.assertEqual(
            _compose_usages_ref("Контрагенты", "Справочники"),
            "Справочники.Контрагенты",
        )
        self.assertEqual(
            _compose_usages_ref("Справочники.Контрагенты", "Справочники"),
            "Справочники.Контрагенты",
        )

    def test_shape_paths_has_kind_type_count(self) -> None:
        rows = [
            {
                "path": "Документы.АктОРасхождениях.Контрагент",
                "kind": "attribute",
                "type_raw": ["СправочникСсылка.Контрагенты"],
                "config_name": "БухгалтерияПредприятия",
                "qualified_name": "P/C/Документы/АктОРасхождениях/Attribute/Контрагент",
            },
            {"path": "extra", "kind": "attribute", "type_raw": "x"},
        ]
        shaped = _shape_find_metadata_usages_result(
            "paths", rows, lim=1, off=0, total=199,
        )
        self.assertEqual(shaped["page"]["count"], 199)
        self.assertTrue(shaped["page"]["has_more"])
        self.assertEqual(shaped["paths"][0]["ref"], "Документы.АктОРасхождениях.Контрагент")
        self.assertEqual(shaped["paths"][0]["kind"], "attribute")
        self.assertEqual(shaped["paths"][0]["type"], "СправочникСсылка.Контрагенты")
        self.assertNotIn("target_qn", shaped["paths"][0])

    def test_result_category_absent_or_blank_is_no_filter(self) -> None:
        self.assertIsNone(_paths_result_categories(None))
        self.assertIsNone(_paths_result_categories(""))
        self.assertIsNone(_paths_result_categories("   "))

    def test_result_category_aliases(self) -> None:
        self.assertEqual(_paths_result_categories("Документы"), ["Документы"])
        self.assertEqual(_paths_result_categories("Документ"), ["Документы"])
        self.assertEqual(
            set(_paths_result_categories("Регистры") or []),
            {
                "РегистрыСведений",
                "РегистрыНакопления",
                "РегистрыБухгалтерии",
                "РегистрыРасчета",
            },
        )

    def test_unknown_result_category_raises(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            _paths_result_categories("__NO_SUCH_CATEGORY__")
        self.assertIn("unknown result_category='__NO_SUCH_CATEGORY__'", str(ctx.exception))

    def test_unknown_result_category_skips_query(self) -> None:
        fake_loader = object()
        with mock.patch("mcpsrv.typed_tools._init_loader", return_value=fake_loader), \
             mock.patch("mcpsrv.typed_tools._resolve_project", return_value="БУХ_ПРОД"), \
             mock.patch("mcpsrv.typed_tools.resolve_config", return_value=None), \
             mock.patch("mcpsrv.typed_tools.default_base_config", return_value="БухгалтерияПредприятия"), \
             mock.patch("mcpsrv.typed_tools._run_query") as run_query:
            out = find_metadata_usages(
                "paths",
                "Контрагенты",
                target_category="Справочники",
                result_category="__NO_SUCH_CATEGORY__",
            )
        self.assertTrue(out.startswith("Error: unknown result_category="))
        self.assertIn("__NO_SUCH_CATEGORY__", out)
        run_query.assert_not_called()

    def test_plain_format_skips_compact(self) -> None:
        from mcpsrv.typed_tools import _fmt_dict

        data = _shape_find_metadata_usages_result(
            "paths",
            [{
                "path": "Документы.АктОРасхождениях.Контрагент",
                "kind": "attribute",
                "type_raw": "СправочникСсылка.Контрагенты",
                "config_name": "БухгалтерияПредприятия",
            }],
            lim=20, off=0, total=1,
        )
        with mock.patch("mcpsrv.typed_tools.compact_refs_dict") as compact:
            text = _fmt_dict(data, apply_compact_refs=True, format="plain")
        compact.assert_not_called()
        parsed = json.loads(text)
        self.assertEqual(parsed["paths"][0]["ref"], "Документы.АктОРасхождениях.Контрагент")
        self.assertEqual(parsed["page"]["count"], 1)

    def test_include_extensions_expands_targets_and_consumer_scope(self) -> None:
        fake_loader = object()
        calls = []

        def run_query(_loader, cypher, params, project_name):
            calls.append((cypher, dict(params), project_name))
            if "is_extension: true" in cypher:
                return [{"c": 1}]
            if "RETURN count(*) AS cnt" in cypher:
                return [{"cnt": 1}]
            return [{
                "path": "Документы.РасширенныйДокумент.Контрагент",
                "kind": "attribute",
                "type_raw": "СправочникСсылка.Контрагенты",
                "config_name": "Расширение$ext$",
                "qualified_name": "P/Расширение$ext$/Документы/РасширенныйДокумент/Attribute/Контрагент",
            }]

        with mock.patch("mcpsrv.typed_tools._init_loader", return_value=fake_loader), \
             mock.patch("mcpsrv.typed_tools._resolve_project", return_value="P"), \
             mock.patch("mcpsrv.typed_tools.resolve_config", return_value=None), \
             mock.patch("mcpsrv.typed_tools.default_base_config", return_value="Base"), \
             mock.patch(
                 "mcpsrv.typed_tools._resolve_usages_target_qns",
                 return_value=["P/Base/Справочники/Контрагенты", "P/Расширение$ext$/Справочники/Контрагенты"],
             ), \
             mock.patch("mcpsrv.typed_tools._run_query", side_effect=run_query):
            out = find_metadata_usages(
                "paths",
                "Контрагенты",
                target_category="Справочники",
                include_extensions=True,
                limit=10,
            )

        parsed = json.loads(out)
        self.assertEqual(parsed["page"]["count"], 1)
        self.assertEqual(parsed["paths"][0]["config_name"], "Расширение$ext$")
        count_query, count_params, _ = next(c for c in calls if "RETURN count(*) AS cnt" in c[0])
        self.assertNotIn("m.config_name = $config_name", count_query)
        self.assertEqual(len(count_params["target_qns"]), 2)

    def test_explicit_config_overrides_include_extensions(self) -> None:
        fake_loader = object()
        calls = []

        def run_query(_loader, cypher, params, project_name):
            calls.append((cypher, dict(params), project_name))
            if "RETURN count(*) AS cnt" in cypher:
                return [{"cnt": 1}]
            return [{
                "path": "Документы.РасширенныйДокумент.Контрагент",
                "kind": "attribute",
                "type_raw": "СправочникСсылка.Контрагенты",
                "config_name": "Chosen$ext$",
                "qualified_name": "P/Chosen$ext$/Документы/РасширенныйДокумент/Attribute/Контрагент",
            }]

        with mock.patch("mcpsrv.typed_tools._init_loader", return_value=fake_loader), \
             mock.patch("mcpsrv.typed_tools._resolve_project", return_value="P"), \
             mock.patch("mcpsrv.typed_tools.resolve_config", return_value="Chosen$ext$"), \
             mock.patch("mcpsrv.typed_tools.default_base_config") as default_base, \
             mock.patch(
                 "mcpsrv.typed_tools._resolve_usages_target_qns",
                 return_value=["P/Chosen$ext$/Справочники/Контрагенты"],
             ) as resolve_targets, \
             mock.patch("mcpsrv.typed_tools._run_query", side_effect=run_query):
            out = find_metadata_usages(
                "paths",
                "Контрагенты",
                target_category="Справочники",
                config="Chosen",
                include_extensions=True,
                limit=10,
            )

        parsed = json.loads(out)
        self.assertEqual(parsed["paths"][0]["config_name"], "Chosen$ext$")
        default_base.assert_not_called()
        self.assertFalse(resolve_targets.call_args.kwargs["include_extensions"])
        self.assertEqual(resolve_targets.call_args.args[4], "Chosen$ext$")
        count_query, count_params, _ = next(c for c in calls if "RETURN count(*) AS cnt" in c[0])
        self.assertIn("m.config_name = $config_name", count_query)
        self.assertEqual(count_params["config_name"], "Chosen$ext$")

    def test_objects_include_extension_consumers_and_context(self) -> None:
        fake_loader = object()
        calls = []

        def run_query(_loader, cypher, params, project_name):
            calls.append((cypher, dict(params), project_name))
            if "is_extension: true" in cypher:
                return [{"c": 1}]
            return [{
                "config_name": "Ext$ext$",
                "category": "Документы",
                "name": "РасширенныйДокумент",
                "qualified_name": "P/Ext$ext$/Документы/РасширенныйДокумент",
                "config_qn": "P/Ext$ext$",
                "is_extension": True,
                "adoption": {"role": "extension", "base_config_name": "Base"},
            }]

        with mock.patch("mcpsrv.typed_tools._init_loader", return_value=fake_loader), \
             mock.patch("mcpsrv.typed_tools._resolve_project", return_value="P"), \
             mock.patch("mcpsrv.typed_tools.resolve_config", return_value=None), \
             mock.patch("mcpsrv.typed_tools.default_base_config", return_value="Base"), \
             mock.patch("mcpsrv.typed_tools._run_query", side_effect=run_query):
            out = find_metadata_usages(
                "objects",
                "Контрагенты",
                target_category="Справочники",
                target_match="exact",
                include_extensions=True,
                limit=10,
            )

        parsed = json.loads(out)
        self.assertTrue(parsed["configurations"][0]["is_extension"])
        self.assertEqual(
            parsed["object_groups"][0]["objects"][0]["adoption"]["role"],
            "extension",
        )
        usage_query = next(q for q, _, _ in calls if "HAS_ATTRIBUTE" in q)
        self.assertNotIn("config_name: $config_name", usage_query)

    def test_register_movements_include_extension_targets_and_documents(self) -> None:
        fake_loader = object()
        calls = []
        resolved = [
            {
                "category_name": "РегистрыБухгалтерии",
                "name": "Хозрасчетный",
                "qualified_name": "P/Base/РегистрыБухгалтерии/Хозрасчетный",
                "config_name": "Base",
            },
            {
                "category_name": "РегистрыБухгалтерии",
                "name": "Хозрасчетный",
                "qualified_name": "P/Ext$ext$/РегистрыБухгалтерии/Хозрасчетный",
                "config_name": "Ext$ext$",
            },
        ]

        def run_query(_loader, cypher, params, project_name):
            calls.append((cypher, dict(params), project_name))
            if "is_extension: true" in cypher:
                return [{"c": 1}]
            if "RETURN count(DISTINCT d) AS cnt" in cypher:
                return [{"cnt": 1}]
            return [{
                "config_name": "Ext$ext$",
                "category": "Документы",
                "name": "РасширенныйДокумент",
                "qualified_name": "P/Ext$ext$/Документы/РасширенныйДокумент",
                "config_qn": "P/Ext$ext$",
                "is_extension": True,
                "adoption": {"role": "extension", "base_config_name": "Base"},
            }]

        with mock.patch("mcpsrv.typed_tools._init_loader", return_value=fake_loader), \
             mock.patch("mcpsrv.typed_tools._resolve_project", return_value="P"), \
             mock.patch("mcpsrv.typed_tools.resolve_config", return_value=None), \
             mock.patch("mcpsrv.typed_tools.default_base_config", return_value="Base"), \
             mock.patch(
                 "mcpsrv.typed_tools._resolve_register_targets", return_value=resolved,
             ) as resolve_registers, \
             mock.patch("mcpsrv.typed_tools._run_query", side_effect=run_query):
            out = find_metadata_usages(
                "register_movements",
                "Хозрасчетный",
                include_extensions=True,
                limit=10,
            )

        parsed = json.loads(out)
        self.assertEqual(parsed["page"]["count"], 1)
        self.assertTrue(parsed["configurations"][0]["is_extension"])
        self.assertTrue(resolve_registers.call_args.kwargs["include_extensions"])
        data_query, data_params, _ = next(
            c for c in calls if "DO_MOVEMENTS_IN" in c[0] and "SKIP $offset" in c[0]
        )
        self.assertNotIn("config_name: $config_name", data_query)
        self.assertEqual(len(data_params["target_qns"]), 2)

    def test_usages_target_qns_include_same_object_in_extensions(self) -> None:
        resolved = {
            "category_name": "Справочники",
            "name": "Контрагенты",
            "qualified_name": "P/Base/Справочники/Контрагенты",
        }
        rows = [
            resolved,
            {**resolved, "qualified_name": "P/Ext$ext$/Справочники/Контрагенты"},
        ]
        with mock.patch("mcpsrv.typed_tools.resolve_object_ref", return_value=resolved), \
             mock.patch("mcpsrv.typed_tools._seek_metadata_object", return_value=rows) as seek:
            qns = _resolve_usages_target_qns(
                object(), "Контрагенты", "Справочники", "P", "Base",
                include_extensions=True,
            )
        self.assertEqual(qns, [
            "P/Base/Справочники/Контрагенты",
            "P/Ext$ext$/Справочники/Контрагенты",
        ])
        self.assertIsNone(seek.call_args.kwargs["config_name"])


class MovementParseTests(unittest.TestCase):
    def test_all_four_prefixes(self) -> None:
        refs = iter_movement_refs([
            "РегистрБухгалтерии.Хозрасчетный",
            "РегистрНакопления.НДСНачисленный",
            "РегистрСведений.ЖурналУчетаСчетовФактур",
            "РегистрРасчета.Удержания",
        ])
        cats = {c for _, c, _ in refs}
        self.assertEqual(
            cats,
            {
                "РегистрыБухгалтерии",
                "РегистрыНакопления",
                "РегистрыСведений",
                "РегистрыРасчета",
            },
        )

    def test_pipe_string(self) -> None:
        refs = iter_movement_refs("РегистрБухгалтерии.Хозрасчетный|РегистрСведений.Foo")
        self.assertEqual(
            [(c, n) for _, c, n in refs],
            [("РегистрыБухгалтерии", "Хозрасчетный"), ("РегистрыСведений", "Foo")],
        )

    def test_seek_categories_drop_chart_of_accounts(self) -> None:
        self.assertEqual(
            register_seek_categories(None),
            [
                "РегистрыСведений",
                "РегистрыНакопления",
                "РегистрыБухгалтерии",
                "РегистрыРасчета",
            ],
        )
        self.assertEqual(
            register_seek_categories("Регистры", [
                "РегистрыСведений", "РегистрыНакопления",
                "РегистрыБухгалтерии", "РегистрыРасчета",
            ]),
            [
                "РегистрыСведений",
                "РегистрыНакопления",
                "РегистрыБухгалтерии",
                "РегистрыРасчета",
            ],
        )
        self.assertEqual(
            register_seek_categories("ПланыСчетов", ["ПланыСчетов"]),
            ["ПланыСчетов"],
        )

    def test_type_list_normalizes(self) -> None:
        self.assertEqual(
            normalize_type_for_display(["СправочникСсылка.Контрагенты"]),
            "СправочникСсылка.Контрагенты",
        )

    def test_register_resolve_uses_one_category_set_query(self) -> None:
        class Loader:
            def __init__(self):
                self.calls = []

            def execute_query_readonly(self, cypher, params):
                self.calls.append((cypher, params))
                return [{
                    "category_name": "РегистрыБухгалтерии",
                    "name": "Хозрасчетный",
                    "qualified_name": "P/Base/РегистрыБухгалтерии/Хозрасчетный",
                    "config_name": "Base",
                }]

        loader = Loader()
        rows = _resolve_register_targets(
            loader, "Хозрасчетный", "P", "Base", None,
        )
        self.assertEqual(len(loader.calls), 1)
        cypher, params = loader.calls[0]
        self.assertIn("m.category_name IN $categories", cypher)
        self.assertEqual(set(params["categories"]), {
            "РегистрыСведений", "РегистрыНакопления",
            "РегистрыБухгалтерии", "РегистрыРасчета",
        })
        self.assertNotIn("ПланыСчетов", params["categories"])
        self.assertEqual(rows[0]["category_name"], "РегистрыБухгалтерии")

    def test_register_resolve_explicit_category_queries_only_that_kind(self) -> None:
        class Loader:
            def __init__(self):
                self.calls = []

            def execute_query_readonly(self, cypher, params):
                self.calls.append((cypher, params))
                category = params["categories"][0]
                return [{
                    "category_name": category,
                    "name": "Тестовый",
                    "qualified_name": f"P/Base/{category}/Тестовый",
                    "config_name": "Base",
                }]

        aliases = (
            ("РегистрСведений", "РегистрыСведений"),
            ("РегистрНакопления", "РегистрыНакопления"),
            ("РегистрБухгалтерии", "РегистрыБухгалтерии"),
            ("РегистрРасчета", "РегистрыРасчета"),
        )
        for supplied, expected in aliases:
            with self.subTest(category=supplied):
                loader = Loader()
                rows = _resolve_register_targets(
                    loader, "Тестовый", "P", "Base", supplied,
                )
                self.assertEqual(len(loader.calls), 1)
                self.assertEqual(loader.calls[0][1]["categories"], [expected])
                self.assertEqual(rows[0]["category_name"], expected)

    def test_register_resolve_allows_same_category_across_extensions(self) -> None:
        class Loader:
            def execute_query_readonly(self, _cypher, _params):
                return [
                    {
                        "category_name": "РегистрыБухгалтерии",
                        "name": "Хозрасчетный",
                        "qualified_name": "P/Base/РегистрыБухгалтерии/Хозрасчетный",
                        "config_name": "Base",
                    },
                    {
                        "category_name": "РегистрыБухгалтерии",
                        "name": "Хозрасчетный",
                        "qualified_name": "P/Ext$ext$/РегистрыБухгалтерии/Хозрасчетный",
                        "config_name": "Ext$ext$",
                    },
                ]

        rows = _resolve_register_targets(
            Loader(), "Хозрасчетный", "P", "Base", None,
            include_extensions=True,
        )
        self.assertEqual(len(rows), 2)

    def test_register_resolve_rejects_cross_category_ambiguity(self) -> None:
        class Loader:
            def execute_query_readonly(self, _cypher, _params):
                return [
                    {
                        "category_name": "РегистрыСведений",
                        "name": "Одинаковый",
                        "qualified_name": "P/Base/РегистрыСведений/Одинаковый",
                        "config_name": "Base",
                    },
                    {
                        "category_name": "РегистрыНакопления",
                        "name": "Одинаковый",
                        "qualified_name": "P/Base/РегистрыНакопления/Одинаковый",
                        "config_name": "Base",
                    },
                ]

        with self.assertRaisesRegex(ValueError, "Ambiguous register name"):
            _resolve_register_targets(Loader(), "Одинаковый", "P", "Base", None)


if __name__ == "__main__":
    unittest.main()
