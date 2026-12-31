"""Campaign Scribe tools with native ADK Human-in-the-Loop confirmation hooks."""

from __future__ import annotations

from typing import Any

from google.adk.tools.tool_context import ToolContext
from pydantic import ValidationError

from ..config.settings import get_settings
from ..schemas.models import (
    CampaignReadResponse,
    CampaignUpdateRequest,
    GuidedToolError,
    HouseRuleRequest,
)
from ..storage.campaign_store import CampaignStore

_CAMPAIGN_STORE: CampaignStore | None = None


def configure_campaign_store(store: CampaignStore | None) -> None:
    """Inject a CampaignStore instance (used at startup and in isolated unit tests)."""
    global _CAMPAIGN_STORE
    _CAMPAIGN_STORE = store


def _get_campaign_store() -> CampaignStore:
    global _CAMPAIGN_STORE
    if _CAMPAIGN_STORE is None:
        settings = get_settings()
        _CAMPAIGN_STORE = CampaignStore(
            settings.campaign_db_path,
            use_cloud_dlp=settings.enable_cloud_dlp,
            gcp_project_id=settings.google_cloud_project,
        )
    return _CAMPAIGN_STORE


def _resolve_user_id(tool_context: ToolContext) -> str:
    inv_ctx = getattr(tool_context, "_invocation_context", None)
    session_user = getattr(getattr(inv_ctx, "session", None), "user_id", None)
    state = getattr(tool_context, "state", None) or {}
    return str(
        state.get("user:id")
        or getattr(tool_context, "user_id", None)
        or session_user
        or "default_host"
    )


def read_campaign_and_house_rules(
    tool_context: ToolContext,
    campaign_id: str | None = None,
    game_name: str | None = None,
) -> dict[str, Any]:
    """Read persisted legacy campaign checkpoints, group house rules, and user preferences.

    Use this tool before updating a campaign or when a host asks where their party left off
    or what custom house rules the play group uses.

    Args:
        campaign_id: Optional specific campaign identifier (e.g. `aethelgard_friday_group`).
        game_name: Optional board game title to filter stored house rules.

    Returns:
        A JSON-serializable `CampaignReadResponse` dict with persisted `campaigns`,
        `house_rules`, and `group_preferences`, or a `GuidedToolError` if missing.
    """
    store = _get_campaign_store()
    if campaign_id:
        record = store.get_campaign(campaign_id.strip())
        if record is None:
            existing = [c.campaign_id for c in store.list_campaigns()]
            return GuidedToolError(
                error_code="CAMPAIGN_NOT_FOUND",
                message=f"No saved campaign checkpoint found for campaign_id={campaign_id!r}.",
                recovery_hint=(
                    "Either check one of the existing campaign IDs in `suggested_alternatives` "
                    "or create a new checkpoint with `propose_campaign_checkpoint_update`."
                ),
                suggested_alternatives=existing,
            ).model_dump()
        campaigns = [record]
    else:
        campaigns = store.list_campaigns()

    house_rules = store.list_house_rules(game_name=game_name)
    prefs = store.get_preferences(_resolve_user_id(tool_context))

    return CampaignReadResponse(
        campaigns=campaigns,
        house_rules=house_rules,
        group_preferences=prefs,
    ).model_dump()


def propose_campaign_checkpoint_update(
    campaign_id: str,
    game_name: str,
    scenario_id: str,
    party_members: list[str],
    tool_context: ToolContext,
    unlocked_locations: list[str] | None = None,
    notes: str = "",
) -> dict[str, Any]:
    """Create or overwrite a legacy campaign checkpoint with Human-in-the-Loop confirmation.

    High-stakes protection: creating a brand-new initial checkpoint saves immediately,
    whereas overwriting ANY existing campaign checkpoint pauses execution via ADK's
    `tool_context.request_confirmation(...)` hook and waits for explicit human approval.

    Args:
        campaign_id: Alphanumeric/underscore/hyphen identifier for the campaign.
        game_name: Name of the campaign board game (e.g. `Chronicles of Aethelgard: Legacy`).
        scenario_id: Completed or active scenario identifier (e.g. `Scenario-4`).
        party_members: List of 1 to 12 player/character names in the party.
        unlocked_locations: Optional list of map locations or nodes unlocked so far.
        notes: Optional session summary notes (PII is automatically scrubbed before saving).

    Returns:
        A JSON-serializable dict with status `saved`, `pending_confirmation`,
        `confirmed_and_saved`, `rejected_by_user`, or `GuidedToolError` on invalid inputs.
    """
    try:
        req = CampaignUpdateRequest(
            campaign_id=campaign_id,
            game_name=game_name,
            scenario_id=scenario_id,
            party_members=party_members,
            unlocked_locations=unlocked_locations or [],
            notes=notes,
        )
    except ValidationError as exc:
        return GuidedToolError(
            error_code="INVALID_CAMPAIGN_PAYLOAD",
            message=f"Campaign checkpoint payload failed validation: {exc.errors()[0]['msg']}",
            recovery_hint=(
                "Ensure campaign_id uses only letters/numbers/_/-, party_members is a non-empty "
                "list without blanks, and retry `propose_campaign_checkpoint_update`."
            ),
        ).model_dump()

    store = _get_campaign_store()
    existing = store.get_campaign(req.campaign_id)

    # Low-stakes path: brand-new initial checkpoint auto-saves cleanly.
    if existing is None:
        saved = store.upsert_campaign(req)
        tool_context.state["user:last_campaign_id"] = saved.campaign_id
        return {
            "status": "saved",
            "hitl_required": False,
            "message": (
                f"Created new campaign checkpoint '{saved.campaign_id}' at {saved.scenario_id}."
            ),
            "checkpoint": saved.model_dump(),
        }

    # High-stakes path: overwriting an existing legacy checkpoint requires explicit human approval.
    confirmation = getattr(tool_context, "tool_confirmation", None)
    if confirmation is None:
        tool_context.request_confirmation(
            hint=(
                f"Confirm overwriting existing campaign '{existing.campaign_id}' "
                f"({existing.game_name}) from {existing.scenario_id} to {req.scenario_id}?"
            ),
            payload={
                "action": "overwrite_campaign_checkpoint",
                "campaign_id": req.campaign_id,
                "previous_scenario": existing.scenario_id,
                "new_scenario": req.scenario_id,
            },
        )
        return {
            "status": "pending_confirmation",
            "hitl_required": True,
            "message": (
                f"Paused before overwriting existing campaign '{existing.campaign_id}' "
                f"(currently at {existing.scenario_id}). Awaiting explicit human confirmation."
            ),
        }

    if confirmation.confirmed:
        saved = store.upsert_campaign(req)
        tool_context.state["user:last_campaign_id"] = saved.campaign_id
        return {
            "status": "confirmed_and_saved",
            "hitl_required": True,
            "message": (
                f"Human approval received. Overwrote campaign '{saved.campaign_id}' "
                f"to {saved.scenario_id}."
            ),
            "checkpoint": saved.model_dump(),
        }

    return {
        "status": "rejected_by_user",
        "hitl_required": True,
        "message": (
            f"Overwrite of campaign '{existing.campaign_id}' was rejected by the user. "
            f"Preserved previous state at {existing.scenario_id}."
        ),
        "checkpoint": existing.model_dump(),
    }


def save_group_house_rule(
    game_name: str,
    rule_title: str,
    rule_text: str,
    tool_context: ToolContext,
) -> dict[str, Any]:
    """Save or update a play-group house rule after explicit Human-in-the-Loop approval.

    Changing official table rules affects every future rules ruling for the group, so this
    tool ALWAYS pauses via `tool_context.request_confirmation(...)` before committing to SQLite.

    Args:
        game_name: Title of the board game this house rule applies to.
        rule_title: Short descriptive name for the house rule (3 to 120 chars).
        rule_text: Exact wording of the custom table rule (5 to 1500 chars).

    Returns:
        A JSON-serializable dict with status `pending_confirmation`, `confirmed_and_saved`,
        `rejected_by_user`, or `GuidedToolError` on validation failure.
    """
    try:
        req = HouseRuleRequest(
            game_name=game_name,
            rule_title=rule_title,
            rule_text=rule_text,
        )
    except ValidationError as exc:
        return GuidedToolError(
            error_code="INVALID_HOUSE_RULE",
            message=f"House rule arguments failed validation: {exc.errors()[0]['msg']}",
            recovery_hint=(
                "Provide game_name (>=2 chars), rule_title (3..120 chars), and rule_text "
                "(5..1500 chars), then retry `save_group_house_rule`."
            ),
        ).model_dump()

    confirmation = getattr(tool_context, "tool_confirmation", None)
    if confirmation is None:
        tool_context.request_confirmation(
            hint=(
                f"Confirm saving group house rule '{req.rule_title}' for {req.game_name}?"
            ),
            payload={
                "action": "save_group_house_rule",
                "game_name": req.game_name,
                "rule_title": req.rule_title,
            },
        )
        return {
            "status": "pending_confirmation",
            "hitl_required": True,
            "message": (
                f"Paused before saving house rule '{req.rule_title}' for {req.game_name}. "
                "Awaiting explicit human confirmation."
            ),
        }

    if confirmation.confirmed:
        store = _get_campaign_store()
        saved = store.upsert_house_rule(req)
        return {
            "status": "confirmed_and_saved",
            "hitl_required": True,
            "message": f"Human approval received. Saved house rule '{saved.rule_title}'.",
            "house_rule": saved.model_dump(),
        }

    return {
        "status": "rejected_by_user",
        "hitl_required": True,
        "message": f"House rule '{req.rule_title}' was rejected by the user and not saved.",
    }
