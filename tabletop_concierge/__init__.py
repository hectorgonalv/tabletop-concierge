"""Tabletop Concierge ADK package with lazy app/root_agent exports (zero import-time I/O)."""

from __future__ import annotations

import importlib
from typing import Any

__all__ = ["agent", "app", "root_agent"]


def __getattr__(name: str) -> Any:
    if name == "agent":
        return importlib.import_module(".agent", __name__)
    if name in {"app", "root_agent"}:
        agent_module = importlib.import_module(".agent", __name__)
        return getattr(agent_module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
