"""Multi-agent ADK topology with strategic Flash/Pro model routing."""

from __future__ import annotations

from google.adk.agents import LlmAgent, SequentialAgent
from google.adk.models.google_llm import Gemini
from google.adk.tools import FunctionTool, load_memory
from google.genai import types

from ..config.settings import AppSettings
from ..tools.campaign_tools import (
    propose_campaign_checkpoint_update,
    read_campaign_and_house_rules,
    save_group_house_rule,
)
from ..tools.matchmaker_tools import (
    filter_owned_games_by_constraints,
    get_game_details_and_expansions,
    get_saved_group_preferences,
)
from ..tools.rules_tools import (
    ingest_local_rulebook_pdf,
    lookup_rulebook_citations,
)
from .instructions import (
    CAMPAIGN_SCRIBE_INSTRUCTION,
    COORDINATOR_INSTRUCTION,
    MATCHMAKER_INSTRUCTION,
    RULES_ADJUDICATOR_INSTRUCTION,
    RULES_RETRIEVER_INSTRUCTION,
)


def _default_retry_options() -> types.HttpRetryOptions:
    return types.HttpRetryOptions(
        attempts=5,
        exp_base=2,
        initial_delay=1,
        http_status_codes=[429, 500, 503, 504],
    )


def build_root_agent(settings: AppSettings) -> LlmAgent:
    """Construct the multi-agent Tabletop Concierge hierarchy with Flash vs. Pro routing.

    Routing strategy:
    - FAST_MODEL_NAME (Flash): Coordinator, Matchmaker, Rules Retriever, Campaign Scribe.
    - REASONING_MODEL_NAME (Pro): Rules Adjudicator for complex multi-card and timing logic.
    """
    retry_options = _default_retry_options()
    fast_model = Gemini(model=settings.fast_model_name, retry_options=retry_options)
    reasoning_model = Gemini(model=settings.reasoning_model_name, retry_options=retry_options)

    matchmaker_agent = LlmAgent(
        name="matchmaker_agent",
        model=fast_model,
        description=(
            "Filters the host's owned board game shelf by player count, playtime, and complexity "
            "weight, recalls saved group preferences, and looks up owned expansions."
        ),
        instruction=MATCHMAKER_INSTRUCTION,
        tools=[
            FunctionTool(func=filter_owned_games_by_constraints),
            FunctionTool(func=get_game_details_and_expansions),
            FunctionTool(func=get_saved_group_preferences),
            load_memory,
        ],
    )

    rules_retriever_agent = LlmAgent(
        name="rules_retriever_agent",
        model=fast_model,
        description="Retrieves spoiler-safe rulebook citations from SQLite FTS5 or ingests PDFs.",
        instruction=RULES_RETRIEVER_INSTRUCTION,
        tools=[
            FunctionTool(func=lookup_rulebook_citations),
            FunctionTool(func=ingest_local_rulebook_pdf),
        ],
        output_key="retrieved_rule_citations",
    )

    rules_adjudicator_agent = LlmAgent(
        name="rules_adjudicator_agent",
        model=reasoning_model,
        description=(
            "Applies deep reasoning on retrieved rulebook citations to settle turn-order and "
            "card-interaction disputes with verbatim section IDs."
        ),
        instruction=RULES_ADJUDICATOR_INSTRUCTION,
    )

    rules_pipeline_agent = SequentialAgent(
        name="rules_pipeline_agent",
        description=(
            "Two-stage sequential rules lawyer: Flash retrieves grounded rulebook passages, "
            "then Pro adjudicates the rules question with citations."
        ),
        sub_agents=[rules_retriever_agent, rules_adjudicator_agent],
    )

    campaign_scribe_agent = LlmAgent(
        name="campaign_scribe_agent",
        model=fast_model,
        description=(
            "Reads and persists legacy campaign checkpoints and group house rules with "
            "Human-in-the-Loop approval before overwriting saved state."
        ),
        instruction=CAMPAIGN_SCRIBE_INSTRUCTION,
        tools=[
            FunctionTool(func=read_campaign_and_house_rules),
            FunctionTool(func=propose_campaign_checkpoint_update),
            FunctionTool(func=save_group_house_rule),
        ],
    )

    return LlmAgent(
        name="tabletop_concierge_coordinator",
        model=fast_model,
        description="Root coordinator for Board Game Night matchmaking, rules, and campaigns.",
        instruction=COORDINATOR_INSTRUCTION,
        sub_agents=[
            matchmaker_agent,
            rules_pipeline_agent,
            campaign_scribe_agent,
        ],
    )
