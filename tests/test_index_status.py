from __future__ import annotations

import asyncio
import json
import sys
import types
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))


from _dependency_stubs import ensure_config_stub  # noqa: E402

_, _USING_CONFIG_STUB = ensure_config_stub(
    incremental_loading_enabled=True,
    enable_routine_description_embedding=True,
    enable_metadata_description_embedding=False,
    enable_bsl_code_search=True,
    object_summary_enabled=True,
)
_HAS_RUNTIME_DEPS = not _USING_CONFIG_STUB


from mcpsrv import index_status  # noqa: E402


def _settings(**overrides):
    values = {
        "incremental_loading_enabled": True,
        "enable_routine_description_embedding": True,
        "enable_metadata_description_embedding": False,
        "enable_bsl_code_search": True,
        "object_summary_enabled": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class IndexStatusRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        index_status.init_from_settings(_settings())

    def test_init_has_exact_four_pipelines_and_feature_states(self) -> None:
        index_status.init_from_settings(
            _settings(
                enable_routine_description_embedding=False,
                enable_metadata_description_embedding=False,
                object_summary_enabled=False,
            )
        )
        tasks = index_status.build_status_payload()["background_tasks"]
        self.assertEqual(
            ["INCREMENTAL", "EMBEDDING", "BSL", "OBJECT_SUMMARY"],
            list(tasks),
        )
        self.assertNotIn("RERANK", tasks)
        self.assertEqual("pending", tasks["INCREMENTAL"]["status"])
        self.assertEqual("skipped", tasks["EMBEDDING"]["status"])
        self.assertIn("embedding=false", tasks["EMBEDDING"]["note"])
        self.assertEqual("skipped", tasks["OBJECT_SUMMARY"]["status"])
        self.assertIn(
            "OBJECT_SUMMARY_ENABLED=false",
            tasks["OBJECT_SUMMARY"]["note"],
        )

    def test_known_and_unknown_progress_are_centralized(self) -> None:
        generation = index_status.begin(
            "INCREMENTAL", "SCAN", "incremental_scan",
        )
        index_status.update("INCREMENTAL", generation, done=500)
        task = index_status.build_status_payload()["background_tasks"]["INCREMENTAL"]
        self.assertIsNone(task["total"])
        self.assertFalse(task["total_known"])
        self.assertEqual("SCAN 500/?", task["progress"])

        index_status.update(
            "INCREMENTAL",
            generation,
            phase="METADATA",
            note="incremental_metadata",
            done=500,
            total=3000,
        )
        task = index_status.build_status_payload()["background_tasks"]["INCREMENTAL"]
        self.assertTrue(task["total_known"])
        self.assertEqual("METADATA 500/3000", task["progress"])

        bsl_generation = index_status.begin(
            "BSL", "A", "bsl_phase_a", total=10,
        )
        index_status.update("BSL", bsl_generation, done=5)
        bsl = index_status.build_status_payload()["background_tasks"]["BSL"]
        self.assertEqual("A", bsl["phase"])
        self.assertEqual("Phase A 5/10", bsl["progress"])

    def test_stale_generation_cannot_overwrite_new_pass(self) -> None:
        old = index_status.begin("BSL", "A", "bsl_phase_a", total=10)
        new = index_status.begin("BSL", "B", "bsl_phase_b", total=20)
        self.assertFalse(index_status.update("BSL", old, done=10))
        self.assertFalse(index_status.finish("BSL", old, "completed"))
        self.assertFalse(index_status.finish("BSL", old, "invalid-status"))
        self.assertTrue(index_status.update("BSL", new, done=5))
        task = index_status.build_status_payload()["background_tasks"]["BSL"]
        self.assertEqual("B", task["phase"])
        self.assertEqual(5, task["done"])

    def test_public_snapshot_is_an_isolated_copy(self) -> None:
        first = index_status.build_status_payload()
        first["background_tasks"]["INCREMENTAL"]["status"] = "tampered"
        second = index_status.build_status_payload()
        self.assertEqual(
            "pending",
            second["background_tasks"]["INCREMENTAL"]["status"],
        )

    def test_unallowlisted_public_text_is_dropped(self) -> None:
        secret = r"C:\private\dump\Object.QN provider-response"
        generation = index_status.begin("EMBEDDING", secret, secret)
        index_status.finish(
            "EMBEDDING", generation, "failed", secret,
            done=1, total=1, failed=1, note=secret,
        )
        payload = index_status.build_status_payload()
        encoded = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("private", encoded)
        self.assertNotIn("provider-response", encoded)
        task = payload["background_tasks"]["EMBEDDING"]
        self.assertEqual("", task["phase"])
        self.assertEqual("", task["note"])
        self.assertEqual("", task["error_code"])

    def test_terminal_semantics_require_evidence(self) -> None:
        generation = index_status.begin(
            "OBJECT_SUMMARY", "S2", "object_s2", total=None,
        )
        index_status.finish("OBJECT_SUMMARY", generation, "completed")
        task = index_status.build_status_payload()["background_tasks"]["OBJECT_SUMMARY"]
        self.assertEqual("failed", task["status"])
        self.assertEqual("partial_failure", task["error_code"])

        generation = index_status.begin(
            "OBJECT_SUMMARY", "S1", "object_s1", total=0,
        )
        index_status.finish("OBJECT_SUMMARY", generation, "completed")
        task = index_status.build_status_payload()["background_tasks"]["OBJECT_SUMMARY"]
        self.assertEqual("completed", task["status"])
        self.assertEqual("S1 0/0", task["progress"])
        self.assertIsNotNone(task["started_at"])
        self.assertIsNotNone(task["finished_at"])

        generation = index_status.begin(
            "EMBEDDING", "ROUTINE", "embedding_routine", total=10,
        )
        index_status.finish(
            "EMBEDDING", generation, "completed",
            done=9, total=10, deferred=1,
        )
        task = index_status.build_status_payload()["background_tasks"]["EMBEDDING"]
        self.assertEqual("failed", task["status"])
        self.assertEqual("partial_failure", task["error_code"])

    def test_next_incremental_at_is_optional_and_isolated(self) -> None:
        payload = index_status.build_status_payload()
        self.assertNotIn("next_incremental_at", payload)

        index_status.set_next_incremental_at("2026-08-22T10:00:00Z")
        payload = index_status.build_status_payload()
        self.assertEqual("2026-08-22T10:00:00Z", payload["next_incremental_at"])
        payload["next_incremental_at"] = "tampered"
        self.assertEqual(
            "2026-08-22T10:00:00Z",
            index_status.build_status_payload()["next_incremental_at"],
        )

        index_status.set_next_incremental_at(None)
        self.assertNotIn("next_incremental_at", index_status.build_status_payload())
        index_status.set_next_incremental_at("   ")
        self.assertNotIn("next_incremental_at", index_status.build_status_payload())

        index_status.set_next_incremental_at("2026-08-22T10:00:00Z")
        index_status.init_from_settings(_settings())
        self.assertNotIn("next_incremental_at", index_status.build_status_payload())

    def test_object_count_is_null_without_cache(self) -> None:
        with mock.patch("console.cache.get_stats_cache", return_value=None):
            payload = index_status.build_status_payload()
        for name in index_status.PIPELINES:
            self.assertIsNone(payload["background_tasks"][name]["object_count"])

    def test_object_count_is_attached_from_stats_cache(self) -> None:
        cache = {
            "index_object_counts": {
                "INCREMENTAL": 17971,
                "EMBEDDING": 12,
                "BSL": 720993,
                "OBJECT_SUMMARY": 4500,
            }
        }
        with mock.patch("console.cache.get_stats_cache", return_value=cache):
            payload = index_status.build_status_payload()
        tasks = payload["background_tasks"]
        self.assertEqual(17971, tasks["INCREMENTAL"]["object_count"])
        self.assertEqual(12, tasks["EMBEDDING"]["object_count"])
        self.assertEqual(720993, tasks["BSL"]["object_count"])
        self.assertEqual(4500, tasks["OBJECT_SUMMARY"]["object_count"])
        payload["background_tasks"]["BSL"]["object_count"] = 1
        with mock.patch("console.cache.get_stats_cache", return_value=cache):
            isolated = index_status.build_status_payload()
        self.assertEqual(720993, isolated["background_tasks"]["BSL"]["object_count"])


class IndexStatusSurfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not _HAS_RUNTIME_DEPS:
            raise unittest.SkipTest("runtime dependencies are not installed")
        try:
            from mcpsrv import server, typed_tools
        except ImportError as exc:  # pragma: no cover - environment dependency
            raise unittest.SkipTest(f"FastMCP route dependencies unavailable: {exc}")
        cls.server = server
        cls.typed_tools = typed_tools

    def setUp(self) -> None:
        index_status.init_from_settings(_settings())

    def test_http_handler_serializes_registry_snapshot(self) -> None:
        generation = index_status.begin(
            "INCREMENTAL", "SCAN", "incremental_scan",
        )
        index_status.update("INCREMENTAL", generation, done=7)
        response = asyncio.run(self.server._status_endpoint(None))
        self.assertEqual(200, response.status_code)
        self.assertEqual(
            index_status.build_status_payload(),
            json.loads(response.body),
        )

    def test_custom_route_status_exists_with_console_on_and_off(self) -> None:
        class FakeMCP:
            def __init__(self) -> None:
                self.routes = []

            def custom_route(self, path, methods):
                def decorator(endpoint):
                    self.routes.append((path, tuple(methods), endpoint))
                    return endpoint
                return decorator

        async def console_endpoint(_request):
            return None

        fake_console_routes = types.ModuleType("console.routes")
        fake_console_routes.build_console_routes = lambda _transport: [
            SimpleNamespace(
                path="/console-test",
                methods={"GET"},
                endpoint=console_endpoint,
            )
        ]

        for enabled in (False, True):
            with self.subTest(console=enabled):
                fake_mcp = FakeMCP()
                with (
                    mock.patch.object(self.server, "mcp", fake_mcp),
                    mock.patch.object(
                        self.server.settings, "web_console_enabled", enabled,
                    ),
                    mock.patch.dict(
                        sys.modules, {"console.routes": fake_console_routes},
                    ),
                ):
                    self.server._attach_routes_via_custom_route("streamable-http")
                paths = [route[0] for route in fake_mcp.routes]
                self.assertIn("/status", paths)
                self.assertEqual(enabled, "/console-test" in paths)

    def test_asgi_status_precedes_mount_with_console_on_and_off(self) -> None:
        try:
            from starlette.routing import Mount
        except ImportError as exc:  # pragma: no cover - environment dependency
            self.skipTest(str(exc))

        async def mcp_asgi(_scope, _receive, _send):
            return None

        async def console_endpoint(_request):
            return None

        from starlette.routing import Route

        fake_console_routes = types.ModuleType("console.routes")
        fake_console_routes.build_console_routes = lambda _transport: [
            Route("/console-test", endpoint=console_endpoint, methods=["GET"])
        ]

        for enabled in (False, True):
            with self.subTest(console=enabled):
                captured = {}

                def fake_run(app, **_kwargs):
                    captured["app"] = app

                with (
                    mock.patch.object(
                        self.server.settings, "web_console_enabled", enabled,
                    ),
                    mock.patch.object(
                        self.server, "_extract_mcp_asgi", return_value=mcp_asgi,
                    ),
                    mock.patch("uvicorn.run", side_effect=fake_run),
                    mock.patch.dict(
                        sys.modules, {"console.routes": fake_console_routes},
                    ),
                ):
                    self.server._run_with_asgi_composition(
                        "streamable-http", uses_sse=False,
                    )

                routes = captured["app"].routes
                self.assertEqual("/status", routes[0].path)
                self.assertIsInstance(routes[-1], Mount)
                paths = [getattr(route, "path", "") for route in routes]
                self.assertEqual(enabled, "/console-test" in paths)

    def test_tool_returns_same_logical_payload_and_is_always_registered(self) -> None:
        expected = index_status.build_status_payload()
        with mock.patch.object(
            self.typed_tools.settings, "response_format", "json",
        ):
            self.assertEqual(
                expected,
                json.loads(self.typed_tools.get_indexing_status()),
            )

        class FakeMCP:
            def __init__(self) -> None:
                self.names = []

            def tool(self):
                def decorator(fn):
                    self.names.append(fn.__name__)
                    return fn
                return decorator

        wrappers = [
            "_register_get_access_rights",
            "_register_get_metadata_details",
            "_register_get_form_structure",
            "_register_find_form_links",
            "_register_get_event_subscriptions",
            "_register_find_dependency_paths",
            "_register_inspect_metadata_object",
            "_register_get_extension_object_diff",
        ]
        fake = FakeMCP()
        with ExitStack() as stack:
            for name in wrappers:
                stack.enter_context(
                    mock.patch.object(self.typed_tools, name, return_value=None)
                )
            self.typed_tools._register_metadata_tools(fake)
        self.assertIn("get_indexing_status", fake.names)


if __name__ == "__main__":
    unittest.main()
