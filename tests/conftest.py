"""Shared pytest fixtures isolating SQLite stores and environment state per test."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tabletop_concierge.config.settings import AppSettings, get_settings
from tabletop_concierge.storage.campaign_store import CampaignStore
from tabletop_concierge.storage.catalog_store import CatalogStore
from tabletop_concierge.storage.rules_store import RulesStore
from tabletop_concierge.tools.campaign_tools import configure_campaign_store
from tabletop_concierge.tools.matchmaker_tools import configure_catalog_store
from tabletop_concierge.tools.rules_tools import (
    configure_rules_policy,
    configure_rules_store,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class FakeToolConfirmation:
    """Minimal stand-in for ADK ToolConfirmation for unit testing HITL paths."""

    def __init__(self, confirmed: bool) -> None:
        self.confirmed = confirmed


class FakeToolContext:
    """Minimal stand-in for ADK ToolContext capturing `request_confirmation` calls."""

    def __init__(
        self,
        *,
        agent_name: str = "campaign_scribe_agent",
        invocation_id: str = "inv_test_001",
        user_id: str = "test_host",
        confirmed: bool | None = None,
        state: dict[str, Any] | None = None,
    ) -> None:
        self.agent_name = agent_name
        self.invocation_id = invocation_id
        self.user_id = user_id
        self.function_call_id = "fc_test_001"
        self.state: dict[str, Any] = state if state is not None else {"user:id": user_id}
        self.tool_confirmation = (
            None if confirmed is None else FakeToolConfirmation(confirmed=confirmed)
        )
        self.confirmation_requests: list[dict[str, Any]] = []

    def request_confirmation(
        self, *, hint: str, payload: dict[str, Any] | None = None
    ) -> None:
        self.confirmation_requests.append({"hint": hint, "payload": payload})


@pytest.fixture()
def isolated_stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Wire fresh temporary SQLite databases and clean settings for each test."""
    get_settings.cache_clear()
    local_dir = tmp_path / "local_rulebooks"
    local_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ALLOW_SPOILER_LEVEL", "0")
    monkeypatch.setenv("LOCAL_RULEBOOKS_DIR", str(local_dir))

    settings = AppSettings.from_env(
        env={
            "ALLOW_SPOILER_LEVEL": "0",
            "LOCAL_RULEBOOKS_DIR": str(local_dir),
            "CAMPAIGN_DB_PATH": str(tmp_path / "campaign.db"),
            "RULES_DB_PATH": str(tmp_path / "rules.db"),
        }
    )
    catalog_store = CatalogStore(REPO_ROOT / "data" / "game_catalog.csv")
    rules_store = RulesStore(tmp_path / "rules.db", REPO_ROOT / "data" / "synthetic_rulebooks.json")
    campaign_store = CampaignStore(tmp_path / "campaign.db")

    configure_catalog_store(catalog_store)
    configure_rules_store(rules_store)
    configure_rules_policy(allow_spoiler_level=0, local_rulebooks_dir=local_dir)
    configure_campaign_store(campaign_store)

    yield {
        "settings": settings,
        "catalog_store": catalog_store,
        "rules_store": rules_store,
        "campaign_store": campaign_store,
        "local_rulebooks_dir": local_dir,
    }

    configure_catalog_store(None)
    configure_rules_store(None)
    configure_rules_policy(allow_spoiler_level=None, local_rulebooks_dir=None)
    configure_campaign_store(None)
    get_settings.cache_clear()
