"""Strict JSON schemas for Tabletop Concierge tools and guided error handling."""

from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class GuidedToolError(BaseModel):
    """Structured error returned to the LLM with actionable recovery steps."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["error"] = "error"
    error_code: str = Field(..., description="Machine-readable error identifier.")
    message: str = Field(..., description="Clear human-readable explanation of what failed.")
    recovery_hint: str = Field(
        ...,
        description="Explicit next-step instructions telling the LLM how to recover or re-query.",
    )
    suggested_alternatives: list[str] = Field(
        default_factory=list,
        description="Optional valid titles, values, or parameter adjustments.",
    )


class GameCatalogItem(BaseModel):
    """A single board game or expansion from the sanitized catalog."""

    model_config = ConfigDict(extra="forbid")

    bgg_id: str
    name: str
    item_type: Literal["standalone", "expansion"]
    base_game_bgg_id: str | None = None
    year_published: int | None = None
    min_players: int = Field(..., ge=1)
    max_players: int = Field(..., ge=1)
    best_players: list[int] = Field(default_factory=list)
    recommended_players: list[int] = Field(default_factory=list)
    min_playtime_min: int | None = Field(default=None, ge=0)
    max_playtime_min: int | None = Field(default=None, ge=0)
    playing_time_min: int | None = Field(default=None, ge=0)
    bgg_weight: float | None = Field(default=None, ge=1.0, le=5.0)
    bgg_average_rating: float | None = Field(default=None, ge=0.0, le=10.0)
    bgg_rank: int | None = Field(default=None, ge=1)
    recommended_age: str = ""
    language_dependence: str = ""

    @model_validator(mode="after")
    def _validate_ranges(self) -> GameCatalogItem:
        if self.min_players > self.max_players:
            raise ValueError(
                f"Invalid player range for {self.name!r}: "
                f"min_players ({self.min_players}) > max_players ({self.max_players})."
            )
        return self


class GameFilterRequest(BaseModel):
    """Validated query constraints for filtering owned board games."""

    model_config = ConfigDict(extra="forbid")

    player_count: int = Field(
        ...,
        ge=1,
        le=20,
        description="Exact number of players sitting down for game night (1 to 20).",
    )
    max_playtime_min: int | None = Field(
        default=None,
        ge=10,
        le=1440,
        description="Maximum acceptable playtime in minutes.",
    )
    min_weight: float | None = Field(
        default=None,
        ge=1.0,
        le=5.0,
        description="Minimum BGG complexity weight (1.0 light to 5.0 heavy).",
    )
    max_weight: float | None = Field(
        default=None,
        ge=1.0,
        le=5.0,
        description="Maximum BGG complexity weight (1.0 light to 5.0 heavy).",
    )
    include_expansions: bool = Field(
        default=False,
        description="Whether to include expansion boxes alongside standalone base games.",
    )
    prefer_best_at_count: bool = Field(
        default=True,
        description="Prioritize games voted 'best' at the requested player_count on BGG.",
    )
    limit: int = Field(
        default=5,
        ge=1,
        le=15,
        description="Maximum number of candidate games to return.",
    )

    @field_validator("min_weight", "max_weight")
    @classmethod
    def _reject_non_finite(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("Weight bounds must be finite numbers between 1.0 and 5.0.")
        return value

    @model_validator(mode="after")
    def _validate_weight_order(self) -> GameFilterRequest:
        if (
            self.min_weight is not None
            and self.max_weight is not None
            and self.min_weight > self.max_weight
        ):
            raise ValueError(
                f"min_weight ({self.min_weight}) cannot exceed max_weight ({self.max_weight})."
            )
        return self


class GameFilterResponse(BaseModel):
    """Structured result returned by the game-night matchmaker tool."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"] = "ok"
    total_matches: int
    returned_count: int
    applied_filters: dict[str, Any]
    games: list[GameCatalogItem]


class GameDetailsRequest(BaseModel):
    """Validated request for looking up a specific board game and its owned expansions."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    game_title: str = Field(..., min_length=2, description="Title of the board game.")


class GameDetailsResponse(BaseModel):
    """Structured metadata for a single shelf game and its owned expansions."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"] = "ok"
    game: GameCatalogItem
    expansion_count: int
    expansions: list[GameCatalogItem]


class GroupPreferencesResponse(BaseModel):
    """Structured play-group preferences consolidated asynchronously across sessions."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"] = "ok"
    user_id: str
    preferences: dict[str, str]


class RuleLookupRequest(BaseModel):
    """Validated query for retrieving rulebook citations."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    game_name: str = Field(..., min_length=2, description="Title of the board game.")
    question: str = Field(..., min_length=3, description="Specific rules question or mechanic.")
    max_spoiler_level: int = Field(
        default=0,
        ge=0,
        le=3,
        description="Maximum legacy spoiler level allowed (0 = spoiler-free core rules only).",
    )
    limit: int = Field(default=3, ge=1, le=8, description="Maximum citations to return.")


class RuleCitation(BaseModel):
    """A single grounded rulebook passage with citation identifier."""

    model_config = ConfigDict(extra="forbid")

    game_name: str
    section_id: str
    title: str
    spoiler_level: int
    content: str
    source_type: Literal["synthetic_rulebook", "local_pdf"] = "synthetic_rulebook"


class RuleLookupResponse(BaseModel):
    """Structured result from the FTS5 rules store."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"] = "ok"
    game_name: str
    citations: list[RuleCitation]
    blocked_spoiler_sections: int = Field(
        default=0,
        description="Count of matching sections hidden due to spoiler policy.",
    )


class PdfIngestRequest(BaseModel):
    """Validated request for loading a local user-supplied rulebook PDF."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    game_name: str = Field(..., min_length=2, description="Game title to index under.")
    filename: str = Field(
        ...,
        min_length=5,
        description="Filename inside data/local_rulebooks/ (must end in .pdf, no path separators).",
    )

    @field_validator("filename")
    @classmethod
    def _validate_filename(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned.lower().endswith(".pdf"):
            raise ValueError("Only .pdf rulebook files are supported.")
        if "/" in cleaned or "\\" in cleaned or ".." in cleaned:
            raise ValueError("filename must be a bare filename inside data/local_rulebooks/.")
        return cleaned


class PdfIngestResponse(BaseModel):
    """Structured result from ingesting a local PDF into the rules store."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"] = "ok"
    game_name: str
    filename: str
    pages_indexed: int


class CampaignUpdateRequest(BaseModel):
    """Validated request to create or overwrite a legacy campaign checkpoint."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    campaign_id: str = Field(..., min_length=2, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    game_name: str = Field(..., min_length=2)
    scenario_id: str = Field(..., min_length=1, max_length=64)
    party_members: list[str] = Field(..., min_length=1, max_length=12)
    unlocked_locations: list[str] = Field(default_factory=list)
    notes: str = Field(default="", max_length=2000)

    @field_validator("party_members")
    @classmethod
    def _validate_party_members(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip() for item in value]
        if any(not item for item in cleaned):
            raise ValueError("party_members must not contain empty or whitespace-only names.")
        return cleaned

    @field_validator("unlocked_locations")
    @classmethod
    def _validate_unlocked_locations(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip() for item in value]
        if any(not item for item in cleaned):
            raise ValueError("unlocked_locations must not contain empty or whitespace-only values.")
        return cleaned


class CampaignCheckpointRecord(BaseModel):
    """Persisted campaign state returned from SQLite."""

    model_config = ConfigDict(extra="forbid")

    campaign_id: str
    game_name: str
    scenario_id: str
    party_members: list[str]
    unlocked_locations: list[str]
    notes: str
    updated_at: str


class HouseRuleRequest(BaseModel):
    """Validated request to add or modify a group house rule."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    game_name: str = Field(..., min_length=2)
    rule_title: str = Field(..., min_length=3, max_length=120)
    rule_text: str = Field(..., min_length=5, max_length=1500)


class HouseRuleRecord(BaseModel):
    """Persisted house rule record returned from SQLite."""

    model_config = ConfigDict(extra="forbid")

    rule_id: int
    game_name: str
    rule_title: str
    rule_text: str
    updated_at: str


class CampaignReadResponse(BaseModel):
    """Structured read response for campaign checkpoints, house rules, and preferences."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"] = "ok"
    campaigns: list[CampaignCheckpointRecord]
    house_rules: list[HouseRuleRecord]
    group_preferences: dict[str, str]
