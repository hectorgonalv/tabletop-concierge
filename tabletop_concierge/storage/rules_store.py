"""SQLite FTS5 rulebook index with spoiler-level gating and local PDF ingestion."""

from __future__ import annotations

import difflib
import json
import re
import sqlite3
from pathlib import Path

from ..schemas.models import RuleCitation


def _sanitize_fts_query(question: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9]{2,}", question.lower())
    stopwords = {
        "the",
        "and",
        "for",
        "with",
        "does",
        "what",
        "when",
        "how",
        "can",
        "you",
        "are",
        "this",
        "that",
        "from",
        "about",
        "into",
        "during",
        "before",
        "after",
    }
    filtered = [t for t in tokens if t not in stopwords] or tokens
    if not filtered:
        return ""
    return " OR ".join(f'"{tok}"' for tok in dict.fromkeys(filtered[:12]))


class RulesStore:
    """Persistent SQLite FTS5 store indexing synthetic rulebooks and local PDFs."""

    def __init__(self, db_path: Path, synthetic_rules_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        self._seed_synthetic_rules(synthetic_rules_path)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS rule_sections (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    game_name TEXT NOT NULL,
                    section_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    spoiler_level INTEGER NOT NULL DEFAULT 0,
                    content TEXT NOT NULL,
                    source_type TEXT NOT NULL DEFAULT 'synthetic_rulebook',
                    UNIQUE(game_name, section_id)
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS rule_sections_fts USING fts5(
                    game_name,
                    section_id,
                    title,
                    content,
                    content='rule_sections',
                    content_rowid='id'
                );

                CREATE TRIGGER IF NOT EXISTS rule_sections_ai AFTER INSERT ON rule_sections BEGIN
                    INSERT INTO rule_sections_fts(rowid, game_name, section_id, title, content)
                    VALUES (new.id, new.game_name, new.section_id, new.title, new.content);
                END;

                CREATE TRIGGER IF NOT EXISTS rule_sections_ad AFTER DELETE ON rule_sections BEGIN
                    INSERT INTO rule_sections_fts(
                        rule_sections_fts, rowid, game_name, section_id, title, content
                    )
                    VALUES (
                        'delete', old.id, old.game_name, old.section_id, old.title, old.content
                    );
                END;

                CREATE TRIGGER IF NOT EXISTS rule_sections_au AFTER UPDATE ON rule_sections BEGIN
                    INSERT INTO rule_sections_fts(
                        rule_sections_fts, rowid, game_name, section_id, title, content
                    )
                    VALUES (
                        'delete', old.id, old.game_name, old.section_id, old.title, old.content
                    );
                    INSERT INTO rule_sections_fts(rowid, game_name, section_id, title, content)
                    VALUES (new.id, new.game_name, new.section_id, new.title, new.content);
                END;
                """
            )

    def _seed_synthetic_rules(self, synthetic_rules_path: Path) -> None:
        if not synthetic_rules_path.is_file():
            raise FileNotFoundError(
                f"Synthetic rulebooks JSON not found at {synthetic_rules_path}"
            )
        payload = json.loads(synthetic_rules_path.read_text(encoding="utf-8"))
        games = payload.get("games")
        if not isinstance(games, list) or not games:
            raise ValueError(f"Synthetic rulebooks JSON at {synthetic_rules_path} has no 'games'.")

        with self._connect() as conn:
            for game in games:
                game_name = game["game_name"].strip()
                for sec in game["sections"]:
                    conn.execute(
                        """
                        INSERT INTO rule_sections (
                            game_name, section_id, title, spoiler_level, content, source_type
                        )
                        VALUES (?, ?, ?, ?, ?, 'synthetic_rulebook')
                        ON CONFLICT(game_name, section_id) DO UPDATE SET
                            title = excluded.title,
                            spoiler_level = excluded.spoiler_level,
                            content = excluded.content,
                            source_type = excluded.source_type
                        """,
                        (
                            game_name,
                            sec["section_id"].strip(),
                            sec["title"].strip(),
                            int(sec["spoiler_level"]),
                            sec["content"].strip(),
                        ),
                    )

    def list_indexed_games(self) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT game_name FROM rule_sections ORDER BY game_name"
            ).fetchall()
        return [str(r["game_name"]) for r in rows]

    def resolve_game_name(self, query_game: str) -> tuple[str | None, list[str]]:
        """Require exact case-insensitive match; fail closed with suggestions on partial names."""
        indexed = self.list_indexed_games()
        normalized = query_game.strip().lower()
        for name in indexed:
            if name.lower() == normalized:
                return name, []
        substring = [n for n in indexed if normalized in n.lower()]
        close = difflib.get_close_matches(query_game.strip(), indexed, n=5, cutoff=0.4)
        suggestions = list(dict.fromkeys(substring + close)) or indexed
        return None, suggestions

    def search_rules(
        self,
        game_name: str,
        question: str,
        *,
        max_spoiler_level: int = 0,
        limit: int = 3,
    ) -> tuple[list[RuleCitation], int]:
        """Search indexed rules with SQL-level spoiler filtering and blocked-spoiler counts."""
        fts_query = _sanitize_fts_query(question)
        if not fts_query:
            return [], 0

        with self._connect() as conn:
            allowed_rows = conn.execute(
                """
                SELECT rs.game_name, rs.section_id, rs.title, rs.spoiler_level,
                       rs.content, rs.source_type
                FROM rule_sections_fts fts
                JOIN rule_sections rs ON rs.id = fts.rowid
                WHERE rule_sections_fts MATCH ?
                  AND lower(rs.game_name) = lower(?)
                  AND rs.spoiler_level <= ?
                ORDER BY bm25(rule_sections_fts)
                LIMIT ?
                """,
                (fts_query, game_name, max_spoiler_level, limit),
            ).fetchall()

            blocked_row = conn.execute(
                """
                SELECT COUNT(*) AS blocked_count
                FROM rule_sections_fts fts
                JOIN rule_sections rs ON rs.id = fts.rowid
                WHERE rule_sections_fts MATCH ?
                  AND lower(rs.game_name) = lower(?)
                  AND rs.spoiler_level > ?
                """,
                (fts_query, game_name, max_spoiler_level),
            ).fetchone()

        allowed = [
            RuleCitation(
                game_name=str(row["game_name"]),
                section_id=str(row["section_id"]),
                title=str(row["title"]),
                spoiler_level=int(row["spoiler_level"]),
                content=str(row["content"]),
                source_type=str(row["source_type"]),  # type: ignore[arg-type]
            )
            for row in allowed_rows
        ]
        blocked_spoilers = int(blocked_row["blocked_count"]) if blocked_row is not None else 0
        return allowed, blocked_spoilers

    def ingest_local_pdf(
        self,
        game_name: str,
        filename: str,
        local_rulebooks_dir: Path,
    ) -> int:
        """Parse and index a local PDF stored strictly inside local_rulebooks_dir."""
        base_dir = local_rulebooks_dir.resolve()
        candidate = (base_dir / filename).resolve()
        if candidate.parent != base_dir:
            raise ValueError(
                "Path traversal detected: PDF must reside directly in local_rulebooks."
            )
        if not candidate.is_file():
            raise FileNotFoundError(
                f"Local PDF {filename!r} not found inside {base_dir}."
            )

        try:
            from pypdf import PdfReader  # type: ignore[import-untyped]
            from pypdf.errors import PyPdfError  # type: ignore[import-untyped]
        except ImportError as exc:
            raise RuntimeError(
                "pypdf is required to ingest local rulebook PDFs. Run `uv sync`."
            ) from exc

        try:
            reader = PdfReader(str(candidate))
            if getattr(reader, "is_encrypted", False):
                raise ValueError(f"PDF {filename!r} is encrypted and cannot be indexed.")
            extracted_pages: list[tuple[int, str]] = []
            for page_idx, page in enumerate(reader.pages, start=1):
                text = (page.extract_text() or "").strip()
                if text:
                    extracted_pages.append((page_idx, text))
        except PyPdfError as exc:
            raise ValueError(f"PDF {filename!r} is unreadable or corrupted: {exc}") from exc

        if not extracted_pages:
            raise ValueError(f"PDF {filename!r} contained no extractable text pages.")

        with self._connect() as conn:
            for page_idx, text in extracted_pages:
                section_id = f"PDF-P{page_idx}"
                conn.execute(
                    """
                    INSERT INTO rule_sections (
                        game_name, section_id, title, spoiler_level, content, source_type
                    )
                    VALUES (?, ?, ?, 0, ?, 'local_pdf')
                    ON CONFLICT(game_name, section_id) DO UPDATE SET
                        title = excluded.title,
                        content = excluded.content,
                        source_type = 'local_pdf'
                    """,
                    (game_name.strip(), section_id, f"{filename} Page {page_idx}", text),
                )
        return len(extracted_pages)
