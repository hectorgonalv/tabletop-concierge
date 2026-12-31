"""Positive and negative boundary tests for CatalogStore and Matchmaker tools."""

from __future__ import annotations

from pathlib import Path

import pytest

from tabletop_concierge.storage.catalog_store import CatalogStore
from tabletop_concierge.tools.matchmaker_tools import (
    filter_owned_games_by_constraints,
    get_game_details_and_expansions,
    get_saved_group_preferences,
)
from tests.conftest import FakeToolContext

_CSV_HEADERS = (
    "bgg_id,name,item_type,base_game_bgg_id,year_published,min_players,max_players,"
    "best_players,recommended_players,min_playtime_min,max_playtime_min,playing_time_min,"
    "bgg_weight,bgg_average_rating,bgg_rank,recommended_age,language_dependence\n"
)


def test_catalog_rejects_missing_required_headers(tmp_path: Path) -> None:
    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text("name,players\nCatan,4\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing required headers"):
        CatalogStore(bad_csv)


def test_catalog_rejects_invalid_player_range(tmp_path: Path) -> None:
    bad_csv = tmp_path / "inverted.csv"
    bad_csv.write_text(
        _CSV_HEADERS + "1,Broken Game,standalone,,2024,5,2,3,3,30,60,45,2.5,7.5,10,10+,None\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Invalid player range"):
        CatalogStore(bad_csv)


def test_catalog_rejects_duplicates_extra_cols_and_corrupt_numbers(tmp_path: Path) -> None:
    dup_csv = tmp_path / "dup.csv"
    dup_csv.write_text(
        _CSV_HEADERS
        + "1,Game A,standalone,,2024,2,4,3,3,30,60,45,2.5,7.5,10,10+,None\n"
        + "1,Game B,standalone,,2024,2,4,3,3,30,60,45,2.5,7.5,11,10+,None\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicates bgg_id"):
        CatalogStore(dup_csv)

    extra_csv = tmp_path / "extra.csv"
    extra_csv.write_text(
        _CSV_HEADERS + "2,Extra Col,standalone,,2024,2,4,3,3,30,60,45,2.5,7.5,10,10+,None,BAD\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="extra unheadered columns"):
        CatalogStore(extra_csv)

    nan_csv = tmp_path / "nan.csv"
    nan_csv.write_text(
        _CSV_HEADERS + "2,NaN Game,standalone,,2024,2,4,3,3,30,60,45,nan,7.5,10,10+,None\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="non-finite bgg_weight"):
        CatalogStore(nan_csv)

    oob_csv = tmp_path / "oob.csv"
    oob_csv.write_text(
        _CSV_HEADERS + "3,OOB Game,standalone,,2024,2,4,3,3,30,60,45,9.9,7.5,10,10+,None\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="out-of-range bgg_weight"):
        CatalogStore(oob_csv)


def test_filter_owned_games_honors_all_constraints(isolated_stores: dict) -> None:
    res = filter_owned_games_by_constraints(
        player_count=4,
        max_playtime_min=120,
        min_weight=2.5,
        max_weight=3.6,
        limit=5,
    )
    assert res["status"] == "ok"
    assert res["returned_count"] >= 3
    for game in res["games"]:
        assert game["item_type"] == "standalone"
        assert game["min_players"] <= 4 <= game["max_players"]
        assert game["playing_time_min"] <= 120
        assert 2.5 <= game["bgg_weight"] <= 3.6


def test_filter_returns_guided_error_on_excessive_player_count(isolated_stores: dict) -> None:
    res = filter_owned_games_by_constraints(player_count=18)
    assert res["status"] == "error"
    assert res["error_code"] == "PLAYER_COUNT_EXCEEDS_SHELF_MAX"
    assert "recovery_hint" in res and len(res["recovery_hint"]) > 20
    assert len(res["suggested_alternatives"]) >= 1


def test_filter_returns_guided_error_on_inverted_weights(isolated_stores: dict) -> None:
    res = filter_owned_games_by_constraints(player_count=3, min_weight=4.5, max_weight=2.0)
    assert res["status"] == "error"
    assert res["error_code"] == "INVALID_FILTER_PARAMETERS"
    assert "min_weight" in res["recovery_hint"]


def test_filter_returns_guided_error_on_impossible_combination(isolated_stores: dict) -> None:
    res = filter_owned_games_by_constraints(
        player_count=4, max_playtime_min=15, min_weight=4.5, max_weight=5.0
    )
    assert res["status"] == "error"
    assert res["error_code"] == "NO_MATCHING_GAMES"
    assert "Relax" in res["recovery_hint"]


def test_game_details_joins_colon_subtitled_expansions_and_handles_typos(
    isolated_stores: dict,
) -> None:
    root_res = get_game_details_and_expansions("Root")
    assert root_res["status"] == "ok"
    assert root_res["game"]["name"] == "Root"
    assert root_res["expansion_count"] >= 5

    # Regression test: colon-subtitled standalone joins all 10 expansions via base_game_bgg_id.
    ew_res = get_game_details_and_expansions("Endless Winter: Paleoamericans")
    assert ew_res["status"] == "ok"
    assert ew_res["expansion_count"] == 10

    miss_res = get_game_details_and_expansions("Terraforming Marss")
    assert miss_res["status"] == "error"
    assert miss_res["error_code"] == "GAME_NOT_FOUND_ON_SHELF"
    assert "Terraforming Mars" in miss_res["suggested_alternatives"]


def test_matchmaker_can_read_saved_group_preferences(isolated_stores: dict) -> None:
    store = isolated_stores["campaign_store"]
    store.upsert_preference("host_pref_test", "typical_player_count", "4")
    store.upsert_preference("host_pref_test", "typical_max_playtime_min", "90")

    ctx = FakeToolContext(agent_name="matchmaker_agent", user_id="host_pref_test", state={})
    res = get_saved_group_preferences(ctx)
    assert res["status"] == "ok"
    assert res["preferences"]["typical_player_count"] == "4"
    assert res["preferences"]["typical_max_playtime_min"] == "90"
