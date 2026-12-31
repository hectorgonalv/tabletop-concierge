"""Game-Night Matchmaker tools backed by the sanitized BGG shelf catalog and group memory."""

from __future__ import annotations

from typing import Any

from google.adk.tools.tool_context import ToolContext
from pydantic import ValidationError

from ..config.settings import get_settings
from ..schemas.models import (
    GameDetailsRequest,
    GameDetailsResponse,
    GameFilterRequest,
    GameFilterResponse,
    GroupPreferencesResponse,
    GuidedToolError,
)
from ..storage.catalog_store import CatalogStore
from .campaign_tools import _get_campaign_store, _resolve_user_id

_CATALOG_STORE: CatalogStore | None = None


def configure_catalog_store(store: CatalogStore | None) -> None:
    """Inject a CatalogStore instance (used at startup and in isolated unit tests)."""
    global _CATALOG_STORE
    _CATALOG_STORE = store


def _get_catalog_store() -> CatalogStore:
    global _CATALOG_STORE
    if _CATALOG_STORE is None:
        _CATALOG_STORE = CatalogStore(get_settings().game_catalog_path)
    return _CATALOG_STORE


def get_saved_group_preferences(tool_context: ToolContext) -> dict[str, Any]:
    """Retrieve play-group preferences consolidated asynchronously from past game-night sessions.

    Call this tool when the host asks for recommendations without stating their usual
    player count, time budget, or preferred complexity/genres.

    Returns:
        A JSON-serializable `GroupPreferencesResponse` dict with saved group preferences.
    """
    user_id = _resolve_user_id(tool_context)
    prefs = _get_campaign_store().get_preferences(user_id)
    return GroupPreferencesResponse(user_id=user_id, preferences=prefs).model_dump()


def filter_owned_games_by_constraints(
    player_count: int,
    max_playtime_min: int | None = None,
    min_weight: float | None = None,
    max_weight: float | None = None,
    include_expansions: bool = False,
    prefer_best_at_count: bool = True,
    limit: int = 5,
) -> dict[str, Any]:
    """Filter owned board games from the shelf by player count, duration, and complexity weight.

    Use this tool whenever a host asks what board game to play tonight given group size,
    available time, or desired complexity (BGG weight 1.0 = light party game, 5.0 = heavy Euro).
    Results prioritize games voted "best" at the requested player count on BoardGameGeek.

    Args:
        player_count: Exact number of players sitting down (integer between 1 and 20).
        max_playtime_min: Optional upper bound on total playtime in minutes (10 to 1440).
        min_weight: Optional minimum BGG complexity weight (1.0 to 5.0).
        max_weight: Optional maximum BGG complexity weight (1.0 to 5.0).
        include_expansions: Set True to include expansion boxes; defaults to standalone base games.
        prefer_best_at_count: Set True to rank games voted "best" for player_count first.
        limit: Maximum number of recommendations to return (1 to 15, default 5).

    Returns:
        A JSON-serializable dict matching `GameFilterResponse` on success, or `GuidedToolError`
        with concrete recovery_hint instructions if constraints are invalid or return zero matches.
    """
    try:
        req = GameFilterRequest(
            player_count=player_count,
            max_playtime_min=max_playtime_min,
            min_weight=min_weight,
            max_weight=max_weight,
            include_expansions=include_expansions,
            prefer_best_at_count=prefer_best_at_count,
            limit=limit,
        )
    except ValidationError as exc:
        return GuidedToolError(
            error_code="INVALID_FILTER_PARAMETERS",
            message=f"Filter parameters failed schema validation: {exc.errors()[0]['msg']}",
            recovery_hint=(
                "Fix the invalid parameter and re-call `filter_owned_games_by_constraints`. "
                "Ensure player_count is 1..20, max_playtime_min is 10..1440, and "
                "1.0 <= min_weight <= max_weight <= 5.0."
            ),
        ).model_dump()

    store = _get_catalog_store()
    max_supported = store.max_supported_players(include_expansions=req.include_expansions)
    if req.player_count > max_supported:
        large_games = [
            g.name for g in store.games if g.item_type == "standalone" and g.max_players >= 8
        ][:5]
        return GuidedToolError(
            error_code="PLAYER_COUNT_EXCEEDS_SHELF_MAX",
            message=(
                f"No game on the shelf supports {req.player_count} players "
                f"(maximum supported is {max_supported})."
            ),
            recovery_hint=(
                f"Inform the host that the shelf max is {max_supported} players, suggest "
                "splitting into two tables, or re-query with player_count <= "
                f"{max_supported}."
            ),
            suggested_alternatives=large_games,
        ).model_dump()

    total, top_games = store.filter_games(req)
    if total == 0:
        return GuidedToolError(
            error_code="NO_MATCHING_GAMES",
            message=(
                f"No owned games matched player_count={req.player_count}, "
                f"max_playtime_min={req.max_playtime_min}, "
                f"weight=[{req.min_weight}, {req.max_weight}]."
            ),
            recovery_hint=(
                "Relax one constraint and re-call `filter_owned_games_by_constraints`: "
                "try increasing max_playtime_min by 30 minutes or widening min_weight/max_weight."
            ),
        ).model_dump()

    return GameFilterResponse(
        total_matches=total,
        returned_count=len(top_games),
        applied_filters=req.model_dump(exclude_none=True),
        games=top_games,
    ).model_dump()


def get_game_details_and_expansions(game_title: str) -> dict[str, Any]:
    """Look up exact shelf metadata and owned expansions for a specific board game title.

    Use this tool when a host asks about a named game on their shelf (for example,
    player counts, best player count, complexity weight, or which expansions are owned).

    Args:
        game_title: Exact or near-exact title of the board game to inspect.

    Returns:
        A JSON-serializable `GameDetailsResponse` dict containing `game` metadata and its
        `expansions` list, or a `GuidedToolError` with closest matching shelf titles.
    """
    try:
        req = GameDetailsRequest(game_title=game_title)
    except ValidationError as exc:
        return GuidedToolError(
            error_code="INVALID_GAME_TITLE",
            message=f"game_title failed schema validation: {exc.errors()[0]['msg']}",
            recovery_hint="Ask the user for the full game title or filter the shelf first.",
        ).model_dump()

    store = _get_catalog_store()
    game, expansions, suggestions = store.find_game_with_expansions(req.game_title)
    if game is None:
        return GuidedToolError(
            error_code="GAME_NOT_FOUND_ON_SHELF",
            message=f"Could not find {req.game_title!r} in the owned board game catalog.",
            recovery_hint=(
                "If one of `suggested_alternatives` matches what the user meant, re-call "
                "`get_game_details_and_expansions` with that exact title; otherwise inform "
                "the user the game is not on the shelf."
            ),
            suggested_alternatives=suggestions,
        ).model_dump()

    return GameDetailsResponse(
        game=game,
        expansion_count=len(expansions),
        expansions=expansions,
    ).model_dump()
