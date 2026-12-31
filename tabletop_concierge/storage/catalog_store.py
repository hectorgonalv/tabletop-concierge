"""Header-validated CSV loader and constraint filter for the board game catalog."""

from __future__ import annotations

import csv
import difflib
import math
from pathlib import Path

from ..schemas.models import GameCatalogItem, GameFilterRequest

REQUIRED_CSV_HEADERS = frozenset(
    {
        "bgg_id",
        "name",
        "item_type",
        "base_game_bgg_id",
        "year_published",
        "min_players",
        "max_players",
        "best_players",
        "recommended_players",
        "min_playtime_min",
        "max_playtime_min",
        "playing_time_min",
        "bgg_weight",
        "bgg_average_rating",
        "bgg_rank",
        "recommended_age",
        "language_dependence",
    }
)


def _parse_optional_non_negative_int(
    raw: str | None, *, field_name: str, row_num: int
) -> int | None:
    if raw is None or raw.strip() == "":
        return None
    val = int(raw.strip())
    if val < 0:
        raise ValueError(f"Catalog row {row_num} has negative {field_name}={val}.")
    return val


def _parse_optional_positive_float(
    raw: str | None, *, field_name: str, row_num: int, min_val: float, max_val: float
) -> float | None:
    """Parse an optional BGG float metric; treat 0/blank as unrated and reject corrupt values."""
    if raw is None or raw.strip() == "":
        return None
    val = float(raw.strip())
    if not math.isfinite(val):
        raise ValueError(f"Catalog row {row_num} has non-finite {field_name}={raw!r}.")
    if val == 0.0:
        return None
    if not (min_val <= val <= max_val):
        raise ValueError(
            f"Catalog row {row_num} has out-of-range {field_name}={val} "
            f"(expected {min_val}..{max_val} or 0/blank for unrated)."
        )
    return val


def _parse_int_list(raw: str | None, *, field_name: str, row_num: int) -> list[int]:
    if raw is None or raw.strip() == "":
        return []
    result: list[int] = []
    for token in raw.split(","):
        cleaned = token.strip().rstrip("+")
        if not cleaned:
            continue
        if not cleaned.isdigit():
            raise ValueError(
                f"Catalog row {row_num} has non-numeric token {token!r} in {field_name}."
            )
        result.append(int(cleaned))
    return result


class CatalogStore:
    """In-memory indexed catalog loaded fail-closed from a validated CSV file."""

    def __init__(self, csv_path: Path) -> None:
        self._csv_path = csv_path
        self._games: list[GameCatalogItem] = self._load_csv(csv_path)

    @property
    def games(self) -> list[GameCatalogItem]:
        return list(self._games)

    @staticmethod
    def _load_csv(csv_path: Path) -> list[GameCatalogItem]:
        if not csv_path.is_file():
            raise FileNotFoundError(f"Game catalog CSV not found at {csv_path}")

        with csv_path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            headers = set(reader.fieldnames or [])
            missing = sorted(REQUIRED_CSV_HEADERS - headers)
            if missing:
                raise ValueError(
                    f"Game catalog CSV at {csv_path} is missing required headers: {missing}"
                )

            items: list[GameCatalogItem] = []
            seen_ids: set[str] = set()
            for row_num, row in enumerate(reader, start=2):
                if None in row:
                    raise ValueError(
                        f"Catalog row {row_num} has extra unheadered columns: {row[None]!r}."
                    )
                bgg_id = (row["bgg_id"] or "").strip()
                name = (row["name"] or "").strip()
                if not bgg_id or not name:
                    raise ValueError(
                        f"Catalog row {row_num} has empty required bgg_id or name."
                    )
                if bgg_id in seen_ids:
                    raise ValueError(
                        f"Catalog row {row_num} ({name!r}) duplicates bgg_id={bgg_id!r}."
                    )
                seen_ids.add(bgg_id)

                item_type = (row["item_type"] or "").strip().lower()
                if item_type not in {"standalone", "expansion"}:
                    raise ValueError(
                        f"Catalog row {row_num} ({name!r}) has invalid item_type {item_type!r}."
                    )
                base_game_id = (row["base_game_bgg_id"] or "").strip() or None

                min_players = int((row["min_players"] or "").strip())
                max_players = int((row["max_players"] or "").strip())
                raw_rank = _parse_optional_non_negative_int(
                    row["bgg_rank"], field_name="bgg_rank", row_num=row_num
                )
                raw_weight = _parse_optional_positive_float(
                    row["bgg_weight"],
                    field_name="bgg_weight",
                    row_num=row_num,
                    min_val=1.0,
                    max_val=5.0,
                )
                raw_rating = _parse_optional_positive_float(
                    row["bgg_average_rating"],
                    field_name="bgg_average_rating",
                    row_num=row_num,
                    min_val=0.01,
                    max_val=10.0,
                )

                items.append(
                    GameCatalogItem(
                        bgg_id=bgg_id,
                        name=name,
                        item_type=item_type,  # type: ignore[arg-type]
                        base_game_bgg_id=base_game_id,
                        year_published=_parse_optional_non_negative_int(
                            row["year_published"], field_name="year_published", row_num=row_num
                        ),
                        min_players=min_players,
                        max_players=max_players,
                        best_players=_parse_int_list(
                            row["best_players"], field_name="best_players", row_num=row_num
                        ),
                        recommended_players=_parse_int_list(
                            row["recommended_players"],
                            field_name="recommended_players",
                            row_num=row_num,
                        ),
                        min_playtime_min=_parse_optional_non_negative_int(
                            row["min_playtime_min"],
                            field_name="min_playtime_min",
                            row_num=row_num,
                        ),
                        max_playtime_min=_parse_optional_non_negative_int(
                            row["max_playtime_min"],
                            field_name="max_playtime_min",
                            row_num=row_num,
                        ),
                        playing_time_min=_parse_optional_non_negative_int(
                            row["playing_time_min"],
                            field_name="playing_time_min",
                            row_num=row_num,
                        ),
                        bgg_weight=raw_weight,
                        bgg_average_rating=raw_rating,
                        bgg_rank=raw_rank if raw_rank and raw_rank > 0 else None,
                        recommended_age=(row["recommended_age"] or "").strip(),
                        language_dependence=(row["language_dependence"] or "").strip(),
                    )
                )

        if not items:
            raise ValueError(f"Game catalog CSV at {csv_path} contains zero game rows.")
        return items

    def max_supported_players(self, include_expansions: bool = False) -> int:
        pool = [
            g for g in self._games if include_expansions or g.item_type == "standalone"
        ]
        if not pool:
            return 0
        return max(g.max_players for g in pool)

    def filter_games(self, req: GameFilterRequest) -> tuple[int, list[GameCatalogItem]]:
        """Filter and rank games matching all specified constraints."""
        matches: list[GameCatalogItem] = []
        for game in self._games:
            if not req.include_expansions and game.item_type != "standalone":
                continue
            if not (game.min_players <= req.player_count <= game.max_players):
                continue
            effective_playtime = game.playing_time_min or game.max_playtime_min
            if req.max_playtime_min is not None:
                if effective_playtime is None or effective_playtime == 0:
                    continue
                if effective_playtime > req.max_playtime_min:
                    continue
            if req.min_weight is not None:
                if game.bgg_weight is None or game.bgg_weight < req.min_weight:
                    continue
            if req.max_weight is not None:
                if game.bgg_weight is None or game.bgg_weight > req.max_weight:
                    continue
            matches.append(game)

        def _sort_key(game: GameCatalogItem) -> tuple[int, int, float, str]:
            is_best = int(req.prefer_best_at_count and req.player_count in game.best_players)
            is_rec = 1 if req.player_count in game.recommended_players else 0
            rating = game.bgg_average_rating or 0.0
            return (-is_best, -is_rec, -rating, game.name.lower())

        matches.sort(key=_sort_key)
        return len(matches), matches[: req.limit]

    def find_game_with_expansions(
        self, query_title: str
    ) -> tuple[GameCatalogItem | None, list[GameCatalogItem], list[str]]:
        """Find a game by exact case-insensitive match and join expansions by base_game_bgg_id."""
        normalized = query_title.strip().lower()
        exact = next((g for g in self._games if g.name.lower() == normalized), None)
        if exact is None:
            names = [g.name for g in self._games]
            close = difflib.get_close_matches(query_title.strip(), names, n=5, cutoff=0.45)
            substring = [g.name for g in self._games if normalized in g.name.lower()][:5]
            suggestions = list(dict.fromkeys(substring + close))[:5]
            return None, [], suggestions

        expansions = [
            g
            for g in self._games
            if g.item_type == "expansion" and g.base_game_bgg_id == exact.bgg_id
        ]
        return exact, expansions, []
