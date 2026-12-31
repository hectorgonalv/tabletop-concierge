"""Tests for ADK HITL confirmation pause/approve/reject, SQLite persistence, and async memory."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from google.genai import types

from tabletop_concierge.main import run_turn
from tabletop_concierge.memory.async_memory import (
    AsyncPreferenceMemoryConsolidator,
    extract_group_preferences,
)
from tabletop_concierge.tools.campaign_tools import (
    propose_campaign_checkpoint_update,
    read_campaign_and_house_rules,
    save_group_house_rule,
)
from tests.conftest import FakeToolContext


def test_campaign_checkpoint_auto_creates_then_requires_hitl_to_overwrite(
    isolated_stores: dict,
) -> None:
    ctx_create = FakeToolContext()
    created = propose_campaign_checkpoint_update(
        campaign_id="aethelgard_fri",
        game_name="Chronicles of Aethelgard: Legacy",
        scenario_id="Scenario-1",
        party_members=["Maya", "Liam"],
        unlocked_locations=["Watchtower"],
        notes="Contact host at maya@example.com for snacks.",
        tool_context=ctx_create,
    )
    assert created["status"] == "saved"
    assert created["hitl_required"] is False
    assert "maya@example.com" not in created["checkpoint"]["notes"]
    assert "[REDACTED_EMAIL]" in created["checkpoint"]["notes"]

    # Overwriting an existing checkpoint MUST pause for human confirmation.
    ctx_pause = FakeToolContext(confirmed=None)
    paused = propose_campaign_checkpoint_update(
        campaign_id="aethelgard_fri",
        game_name="Chronicles of Aethelgard: Legacy",
        scenario_id="Scenario-4",
        party_members=["Maya", "Liam"],
        unlocked_locations=["Watchtower", "Sunken Vault"],
        notes="Completed Scenario 4.",
        tool_context=ctx_pause,
    )
    assert paused["status"] == "pending_confirmation"
    assert paused["hitl_required"] is True
    assert len(ctx_pause.confirmation_requests) == 1
    store = isolated_stores["campaign_store"]
    assert store.get_campaign("aethelgard_fri").scenario_id == "Scenario-1"

    # Rejection must preserve prior database state.
    ctx_reject = FakeToolContext(confirmed=False)
    rejected = propose_campaign_checkpoint_update(
        campaign_id="aethelgard_fri",
        game_name="Chronicles of Aethelgard: Legacy",
        scenario_id="Scenario-4",
        party_members=["Maya", "Liam"],
        unlocked_locations=["Watchtower", "Sunken Vault"],
        notes="Completed Scenario 4.",
        tool_context=ctx_reject,
    )
    assert rejected["status"] == "rejected_by_user"
    assert store.get_campaign("aethelgard_fri").scenario_id == "Scenario-1"

    # Approval commits the update to SQLite.
    ctx_approve = FakeToolContext(confirmed=True)
    approved = propose_campaign_checkpoint_update(
        campaign_id="aethelgard_fri",
        game_name="Chronicles of Aethelgard: Legacy",
        scenario_id="Scenario-4",
        party_members=["Maya", "Liam"],
        unlocked_locations=["Watchtower", "Sunken Vault"],
        notes="Completed Scenario 4.",
        tool_context=ctx_approve,
    )
    assert approved["status"] == "confirmed_and_saved"
    assert store.get_campaign("aethelgard_fri").scenario_id == "Scenario-4"


def test_house_rule_requires_hitl_and_deduplicates_case_insensitively(
    isolated_stores: dict,
) -> None:
    ctx_pause = FakeToolContext(confirmed=None)
    paused = save_group_house_rule(
        game_name="Starlane Syndicate",
        rule_title="Friendly First-Turn Mulligan",
        rule_text="Each player may redraw one starting contract card once before Turn 1.",
        tool_context=ctx_pause,
    )
    assert paused["status"] == "pending_confirmation"
    assert len(ctx_pause.confirmation_requests) == 1
    assert isolated_stores["campaign_store"].list_house_rules("Starlane Syndicate") == []

    ctx_approve = FakeToolContext(confirmed=True)
    saved = save_group_house_rule(
        game_name="Starlane Syndicate",
        rule_title="Friendly First-Turn Mulligan",
        rule_text="Each player may redraw one starting contract card once before Turn 1.",
        tool_context=ctx_approve,
    )
    assert saved["status"] == "confirmed_and_saved"

    # Same title in lowercase must upsert instead of inserting a duplicate row.
    updated = save_group_house_rule(
        game_name="starlane syndicate",
        rule_title="friendly first-turn mulligan",
        rule_text="Updated wording: each player may redraw up to two starting contracts.",
        tool_context=ctx_approve,
    )
    assert updated["status"] == "confirmed_and_saved"

    read_res = read_campaign_and_house_rules(ctx_approve, game_name="Starlane Syndicate")
    assert read_res["status"] == "ok"
    assert len(read_res["house_rules"]) == 1
    assert "two starting contracts" in read_res["house_rules"][0]["rule_text"]


def test_campaign_update_rejects_blank_party_member_names(isolated_stores: dict) -> None:
    ctx = FakeToolContext()
    res = propose_campaign_checkpoint_update(
        campaign_id="aethelgard_bad",
        game_name="Chronicles of Aethelgard: Legacy",
        scenario_id="Scenario-1",
        party_members=["   "],
        tool_context=ctx,
    )
    assert res["status"] == "error"
    assert res["error_code"] == "INVALID_CAMPAIGN_PAYLOAD"


def test_preference_extractor_parses_combined_durations_and_ignores_one_off_questions() -> None:
    combined = extract_group_preferences("We have 4 players and 1 hour 30 minutes tonight.")
    assert combined["typical_player_count"] == "4"
    assert combined["typical_max_playtime_min"] == "90"

    one_off = extract_group_preferences("Does Catan play 6 players?")
    assert "typical_player_count" not in one_off


@pytest.mark.asyncio
async def test_async_memory_consolidator_persists_scrubbed_preferences(
    isolated_stores: dict,
) -> None:
    store = isolated_stores["campaign_store"]
    consolidator = AsyncPreferenceMemoryConsolidator(store)

    task = consolidator.schedule_consolidation(
        user_id="host_alex",
        session_id="sess_99",
        transcript_text=(
            "We usually have 4 players for 2 hours and love heavy euro and legacy games. "
            "Text me at 555-222-3333 or test@example.com."
        ),
    )
    await consolidator.flush()
    assert task.done()

    prefs = store.get_preferences("host_alex")
    assert prefs["typical_player_count"] == "4"
    assert prefs["typical_max_playtime_min"] == "120"
    assert "heavy euro" in prefs["preferred_styles"]
    assert all("555-222-3333" not in v and "test@example.com" not in v for v in prefs.values())

    ctx_no_state_uid = FakeToolContext(user_id="host_alex", state={})
    read_res = read_campaign_and_house_rules(ctx_no_state_uid)
    assert read_res["group_preferences"]["typical_player_count"] == "4"


@pytest.mark.asyncio
async def test_cli_run_turn_resumes_hitl_confirmation_loop() -> None:
    calls: list[dict] = []

    class FakeHitlRunner:
        async def run_async(
            self,
            *,
            user_id: str,
            session_id: str,
            new_message: types.Content,
            invocation_id: str | None = None,
        ):
            calls.append({"invocation_id": invocation_id, "message": new_message})
            if invocation_id is None:
                yield SimpleNamespace(
                    invocation_id="inv_hitl_42",
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part(
                                function_call=types.FunctionCall(
                                    id="fc_confirm_1",
                                    name="adk_request_confirmation",
                                    args={"toolConfirmation": {"hint": "Overwrite Scenario-1?"}},
                                )
                            )
                        ],
                    ),
                )
            else:
                yield SimpleNamespace(
                    invocation_id=invocation_id,
                    content=types.Content(
                        role="model",
                        parts=[types.Part.from_text(text="Checkpoint updated to Scenario-4.")],
                    ),
                )

    outputs = await run_turn(
        FakeHitlRunner(),
        user_id="host_alex",
        session_id="sess_hitl",
        prompt="Update aethelgard_fri to Scenario-4",
        auto_confirm=True,
    )
    assert len(calls) == 2
    assert calls[1]["invocation_id"] == "inv_hitl_42"
    fr = calls[1]["message"].parts[0].function_response
    assert fr.name == "adk_request_confirmation"
    assert fr.id == "fc_confirm_1"
    assert fr.response == {"confirmed": True}
    assert outputs == ["Checkpoint updated to Scenario-4."]
