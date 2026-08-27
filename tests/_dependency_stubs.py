"""Shared dependency-light import stubs for unit tests.

The stubs are deliberately cumulative and lenient so importing one test module
cannot poison modules imported later by ``unittest discover``. Tests should use
these helpers instead of installing one-off incomplete modules in ``sys.modules``.
"""

from __future__ import annotations

import sys
import tempfile
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Tuple


_TEST_DATA_DIR = Path(tempfile.gettempdir()) / "metacode-unit-tests"
_BASE_SETTINGS = {
    "object_summary_profile_size_policy": "medium",
    "object_summary_directory": _TEST_DATA_DIR / "object_summary",
    "runtime_metrics_sqlite_path": str(_TEST_DATA_DIR / "runtime_metrics.sqlite"),
}


class LenientSettings(SimpleNamespace):
    """Settings double whose unspecified optional values behave as disabled."""

    def __getattr__(self, _name: str) -> Any:
        return None


def ensure_config_stub(**defaults: Any) -> Tuple[Any, bool]:
    """Return ``(settings, using_stub)`` and install one shared stub if needed."""
    defaults = {**_BASE_SETTINGS, **defaults}
    existing = sys.modules.get("config")
    if existing is not None and getattr(existing, "__test_stub__", False):
        settings = existing.settings
        for key, value in defaults.items():
            if getattr(settings, key, None) is None:
                setattr(settings, key, value)
        return settings, True

    try:
        module = __import__("config")
        return module.settings, False
    except ModuleNotFoundError as exc:
        if exc.name not in {"pydantic", "pydantic_settings", "dotenv"}:
            raise

    module = types.ModuleType("config")
    module.__test_stub__ = True
    module.settings = LenientSettings(**defaults)
    module.onec_config_name = defaults.get("project_name")
    sys.modules["config"] = module
    return module.settings, True


def ensure_neo4j_stubs(*, loader: bool = False) -> None:
    """Install a single superset of Neo4j/loader doubles when dependencies are absent."""
    neo4j = sys.modules.get("neo4j")
    if neo4j is None:
        try:
            neo4j = __import__("neo4j")
        except ModuleNotFoundError:
            neo4j = types.ModuleType("neo4j")
            neo4j.__test_stub__ = True
            sys.modules["neo4j"] = neo4j

    graph = sys.modules.get("neo4j.graph")
    if graph is None:
        graph = types.ModuleType("neo4j.graph")
        graph.Node = type("Node", (), {})
        graph.Relationship = type("Relationship", (), {})
        sys.modules["neo4j.graph"] = graph
    neo4j.graph = graph

    exceptions = sys.modules.get("neo4j.exceptions")
    if exceptions is None:
        exceptions = types.ModuleType("neo4j.exceptions")

        class Neo4jError(Exception):
            pass

        exceptions.Neo4jError = Neo4jError
        sys.modules["neo4j.exceptions"] = exceptions
    neo4j.exceptions = exceptions

    if loader and "neo4j_loader" not in sys.modules:
        fake_loader = types.ModuleType("neo4j_loader")

        class Neo4jLoader:
            pass

        fake_loader.Neo4jLoader = Neo4jLoader
        sys.modules["neo4j_loader"] = fake_loader
