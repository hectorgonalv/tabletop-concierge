"""Persistent storage backends for game catalog, FTS5 rulebooks, and campaign state."""

from .campaign_store import CampaignStore
from .catalog_store import CatalogStore
from .rules_store import RulesStore

__all__ = ["CampaignStore", "CatalogStore", "RulesStore"]
