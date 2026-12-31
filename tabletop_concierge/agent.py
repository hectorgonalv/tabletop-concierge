"""ADK App entrypoint exposing `root_agent`, `app`, and persistent Runner factory."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from google.adk.apps.app import App, EventsCompactionConfig, ResumabilityConfig
from google.adk.memory import InMemoryMemoryService
from google.adk.runners import Runner
from google.adk.sessions import DatabaseSessionService

from .agents.orchestrator import build_root_agent
from .config.secrets import resolve_gemini_api_key
from .config.settings import AppSettings, get_settings
from .memory.async_memory import AsyncPreferenceMemoryConsolidator
from .observability.logging import configure_json_logging
from .observability.tracing import configure_tracing
from .plugins.guardrail_plugin import TabletopPolicyGuardrailPlugin
from .plugins.observability_plugin import AgentOpsObservabilityPlugin
from .storage.campaign_store import CampaignStore
from .storage.catalog_store import CatalogStore
from .storage.rules_store import RulesStore
from .tools.campaign_tools import configure_campaign_store
from .tools.matchmaker_tools import configure_catalog_store
from .tools.rules_tools import configure_rules_policy, configure_rules_store

_DEFAULT_BUNDLE: tuple[App, AsyncPreferenceMemoryConsolidator, CampaignStore] | None = None


def _ensure_sqlite_parent_dir(db_url: str) -> None:
    """Create parent directory for local file-based SQLite SQLAlchemy URLs."""
    for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
        if db_url.startswith(prefix):
            raw_path = db_url[len(prefix) :]
            if raw_path and raw_path != ":memory:":
                Path(raw_path).parent.mkdir(parents=True, exist_ok=True)


def _sync_runtime_auth_env(cfg: AppSettings) -> None:
    """Forward configured Vertex AI or Secret Manager credentials without breaking offline tests."""
    if cfg.google_genai_use_vertexai:
        if cfg.google_cloud_project:
            resolve_gemini_api_key(cfg)
    elif cfg.gemini_api_key_secret_name and not os.environ.get("GEMINI_API_KEY"):
        resolve_gemini_api_key(cfg)
    elif cfg.gemini_api_key:
        resolve_gemini_api_key(cfg)


def build_application(
    settings: AppSettings | None = None,
    *,
    record_traces_in_memory: bool = False,
) -> tuple[App, AsyncPreferenceMemoryConsolidator, CampaignStore]:
    """Wire stores, plugins, compaction, resumability, and multi-agent topology into an ADK App."""
    cfg = settings or get_settings()
    _sync_runtime_auth_env(cfg)

    configure_json_logging(
        cfg.log_level,
        use_cloud_dlp=cfg.enable_cloud_dlp,
        gcp_project_id=cfg.google_cloud_project,
    )
    configure_tracing(
        service_name=cfg.otel_service_name,
        otlp_endpoint=cfg.otel_exporter_otlp_endpoint,
        enable_cloud_trace=cfg.enable_cloud_trace,
        gcp_project_id=cfg.google_cloud_project,
        record_in_memory=record_traces_in_memory,
    )

    catalog_store = CatalogStore(cfg.game_catalog_path)
    rules_store = RulesStore(cfg.rules_db_path, cfg.synthetic_rules_path)
    campaign_store = CampaignStore(
        cfg.campaign_db_path,
        use_cloud_dlp=cfg.enable_cloud_dlp,
        gcp_project_id=cfg.google_cloud_project,
    )

    configure_catalog_store(catalog_store)
    configure_rules_store(rules_store)
    configure_rules_policy(
        allow_spoiler_level=cfg.allow_spoiler_level,
        local_rulebooks_dir=cfg.local_rulebooks_dir,
    )
    configure_campaign_store(campaign_store)

    consolidator = AsyncPreferenceMemoryConsolidator(
        campaign_store,
        use_cloud_dlp=cfg.enable_cloud_dlp,
        gcp_project_id=cfg.google_cloud_project,
    )
    observability_plugin = AgentOpsObservabilityPlugin(
        memory_consolidator=consolidator,
        use_cloud_dlp=cfg.enable_cloud_dlp,
        gcp_project_id=cfg.google_cloud_project,
    )
    guardrail_plugin = TabletopPolicyGuardrailPlugin(
        allow_spoiler_level=cfg.allow_spoiler_level
    )

    coordinator = build_root_agent(cfg)
    # Register observability BEFORE guardrails so blocked tool calls still emit
    # correlated `tool_intent` logs and linked OTel child spans.
    adk_app = App(
        name="tabletop_concierge",
        root_agent=coordinator,
        plugins=[observability_plugin, guardrail_plugin],
        events_compaction_config=EventsCompactionConfig(
            compaction_interval=cfg.compaction_interval,
            overlap_size=cfg.compaction_overlap_size,
        ),
        resumability_config=ResumabilityConfig(is_resumable=True),
    )
    return adk_app, consolidator, campaign_store


def create_persistent_runner(
    settings: AppSettings | None = None,
    *,
    record_traces_in_memory: bool = False,
) -> tuple[Runner, AsyncPreferenceMemoryConsolidator, CampaignStore]:
    """Create a production-style ADK Runner with DatabaseSessionService and MemoryService."""
    cfg = settings or get_settings()
    _ensure_sqlite_parent_dir(cfg.session_db_url)
    adk_app, consolidator, campaign_store = build_application(
        cfg, record_traces_in_memory=record_traces_in_memory
    )
    session_service = DatabaseSessionService(db_url=cfg.session_db_url)
    memory_service = InMemoryMemoryService()
    runner = Runner(
        app=adk_app,
        session_service=session_service,
        memory_service=memory_service,
    )
    return runner, consolidator, campaign_store


def _get_default_bundle() -> tuple[App, AsyncPreferenceMemoryConsolidator, CampaignStore]:
    global _DEFAULT_BUNDLE
    if _DEFAULT_BUNDLE is None:
        _DEFAULT_BUNDLE = build_application()
    return _DEFAULT_BUNDLE


def __getattr__(name: str) -> Any:
    """Lazily expose `app`, `root_agent`, and `memory_consolidator` for ADK loaders."""
    if name == "app":
        return _get_default_bundle()[0]
    if name == "root_agent":
        return _get_default_bundle()[0].root_agent
    if name == "memory_consolidator":
        return _get_default_bundle()[1]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
