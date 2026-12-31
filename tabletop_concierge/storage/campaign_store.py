"""Persistent SQLite storage for single-table campaigns, house rules, and group preferences."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from ..observability.pii_redactor import redact_pii
from ..schemas.models import (
    CampaignCheckpointRecord,
    CampaignUpdateRequest,
    HouseRuleRecord,
    HouseRuleRequest,
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class CampaignStore:
    """Single-table SQLite store enforcing PII redaction before persisting any user text."""

    def __init__(
        self,
        db_path: Path,
        *,
        use_cloud_dlp: bool = False,
        gcp_project_id: str | None = None,
    ) -> None:
        self._db_path = db_path
        self._use_cloud_dlp = use_cloud_dlp
        self._gcp_project_id = gcp_project_id
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _scrub(self, text: str) -> str:
        return redact_pii(
            text,
            use_cloud_dlp=self._use_cloud_dlp,
            gcp_project_id=self._gcp_project_id,
        ).redacted_text

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS campaign_checkpoints (
                    campaign_id TEXT PRIMARY KEY,
                    game_name TEXT NOT NULL,
                    scenario_id TEXT NOT NULL,
                    party_members_json TEXT NOT NULL,
                    unlocked_locations_json TEXT NOT NULL,
                    notes TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS house_rules (
                    rule_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    game_name TEXT NOT NULL COLLATE NOCASE,
                    rule_title TEXT NOT NULL COLLATE NOCASE,
                    rule_text TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(game_name, rule_title)
                );

                CREATE TABLE IF NOT EXISTS group_preferences (
                    user_id TEXT NOT NULL,
                    pref_key TEXT NOT NULL,
                    pref_value TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (user_id, pref_key)
                );
                """
            )

    def get_campaign(self, campaign_id: str) -> CampaignCheckpointRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM campaign_checkpoints WHERE campaign_id = ?",
                (campaign_id,),
            ).fetchone()
        if row is None:
            return None
        return CampaignCheckpointRecord(
            campaign_id=str(row["campaign_id"]),
            game_name=str(row["game_name"]),
            scenario_id=str(row["scenario_id"]),
            party_members=json.loads(row["party_members_json"]),
            unlocked_locations=json.loads(row["unlocked_locations_json"]),
            notes=str(row["notes"]),
            updated_at=str(row["updated_at"]),
        )

    def list_campaigns(self) -> list[CampaignCheckpointRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM campaign_checkpoints ORDER BY updated_at DESC"
            ).fetchall()
        return [
            CampaignCheckpointRecord(
                campaign_id=str(r["campaign_id"]),
                game_name=str(r["game_name"]),
                scenario_id=str(r["scenario_id"]),
                party_members=json.loads(r["party_members_json"]),
                unlocked_locations=json.loads(r["unlocked_locations_json"]),
                notes=str(r["notes"]),
                updated_at=str(r["updated_at"]),
            )
            for r in rows
        ]

    def upsert_campaign(self, req: CampaignUpdateRequest) -> CampaignCheckpointRecord:
        """Persist campaign checkpoint after scrubbing PII from all text fields."""
        clean_game = self._scrub(req.game_name.strip())
        clean_scenario = self._scrub(req.scenario_id.strip())
        clean_members = [self._scrub(m) for m in req.party_members]
        clean_locations = [self._scrub(loc) for loc in req.unlocked_locations]
        clean_notes = self._scrub(req.notes)
        now = _utc_now_iso()

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO campaign_checkpoints (
                    campaign_id, game_name, scenario_id,
                    party_members_json, unlocked_locations_json, notes, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(campaign_id) DO UPDATE SET
                    game_name = excluded.game_name,
                    scenario_id = excluded.scenario_id,
                    party_members_json = excluded.party_members_json,
                    unlocked_locations_json = excluded.unlocked_locations_json,
                    notes = excluded.notes,
                    updated_at = excluded.updated_at
                """,
                (
                    req.campaign_id,
                    clean_game,
                    clean_scenario,
                    json.dumps(clean_members),
                    json.dumps(clean_locations),
                    clean_notes,
                    now,
                ),
            )

        saved = self.get_campaign(req.campaign_id)
        if saved is None:  # pragma: no cover - defensive invariant
            raise RuntimeError(f"Failed to read back saved campaign {req.campaign_id!r}.")
        return saved

    def find_house_rule(self, game_name: str, rule_title: str) -> HouseRuleRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM house_rules
                WHERE game_name = ? COLLATE NOCASE AND rule_title = ? COLLATE NOCASE
                """,
                (game_name.strip(), rule_title.strip()),
            ).fetchone()
        if row is None:
            return None
        return HouseRuleRecord(
            rule_id=int(row["rule_id"]),
            game_name=str(row["game_name"]),
            rule_title=str(row["rule_title"]),
            rule_text=str(row["rule_text"]),
            updated_at=str(row["updated_at"]),
        )

    def list_house_rules(self, game_name: str | None = None) -> list[HouseRuleRecord]:
        with self._connect() as conn:
            if game_name:
                rows = conn.execute(
                    """
                    SELECT * FROM house_rules
                    WHERE game_name = ? COLLATE NOCASE
                    ORDER BY rule_id ASC
                    """,
                    (game_name.strip(),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM house_rules ORDER BY game_name ASC, rule_id ASC"
                ).fetchall()
        return [
            HouseRuleRecord(
                rule_id=int(r["rule_id"]),
                game_name=str(r["game_name"]),
                rule_title=str(r["rule_title"]),
                rule_text=str(r["rule_text"]),
                updated_at=str(r["updated_at"]),
            )
            for r in rows
        ]

    def upsert_house_rule(self, req: HouseRuleRequest) -> HouseRuleRecord:
        """Persist a group house rule after PII scrubbing (case-insensitive upsert)."""
        clean_game = self._scrub(req.game_name.strip())
        clean_title = self._scrub(req.rule_title.strip())
        clean_text = self._scrub(req.rule_text.strip())
        now = _utc_now_iso()

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO house_rules (game_name, rule_title, rule_text, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(game_name, rule_title) DO UPDATE SET
                    rule_text = excluded.rule_text,
                    updated_at = excluded.updated_at
                """,
                (clean_game, clean_title, clean_text, now),
            )
            row = conn.execute(
                """
                SELECT * FROM house_rules
                WHERE game_name = ? COLLATE NOCASE AND rule_title = ? COLLATE NOCASE
                """,
                (clean_game, clean_title),
            ).fetchone()

        return HouseRuleRecord(
            rule_id=int(row["rule_id"]),
            game_name=str(row["game_name"]),
            rule_title=str(row["rule_title"]),
            rule_text=str(row["rule_text"]),
            updated_at=str(row["updated_at"]),
        )

    def upsert_preference(self, user_id: str, pref_key: str, pref_value: str) -> None:
        """Persist a PII-scrubbed play-group preference (called by async memory consolidation)."""
        clean_val = self._scrub(pref_value)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO group_preferences (user_id, pref_key, pref_value, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id, pref_key) DO UPDATE SET
                    pref_value = excluded.pref_value,
                    updated_at = excluded.updated_at
                """,
                (user_id, pref_key, clean_val, _utc_now_iso()),
            )

    def get_preferences(self, user_id: str) -> dict[str, str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT pref_key, pref_value FROM group_preferences WHERE user_id = ?",
                (user_id,),
            ).fetchall()
        return {str(r["pref_key"]): str(r["pref_value"]) for r in rows}
