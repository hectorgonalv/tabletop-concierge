"""Background asyncio memory consolidation that extracts preferences without blocking chat."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from ..observability.logging import get_structured_logger, log_structured_event
from ..observability.pii_redactor import redact_pii
from ..observability.tracing import get_invocation_trace_context
from ..storage.campaign_store import CampaignStore

# Require group-context phrasing so questions like "Does Catan play 6 players?" do not overwrite.
_GROUP_PLAYER_COUNT_RE = re.compile(
    r"\b(?:we\s+(?:usually\s+)?(?:have|are)|group\s+of|party\s+of|hosting)\s+"
    r"(\d{1,2})\s*(?:players?|people|friends)?\b"
    r"|\b(\d{1,2})\s+of\s+us\b",
    re.IGNORECASE,
)
_COMBINED_DURATION_RE = re.compile(
    r"\b(\d{1,2})\s*(?:hours?|hrs?)\s*(?:and\s+)?(\d{1,2})\s*(?:minutes?|mins?)\b",
    re.IGNORECASE,
)
_PLAYTIME_HOURS_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*(?:hours?|hrs?)\b", re.IGNORECASE)
_PLAYTIME_MINS_RE = re.compile(r"\b(\d{2,3})\s*(?:minutes?|mins?)\b", re.IGNORECASE)
_WEIGHT_PREF_RE = re.compile(
    r"\b(heavy\s+euro|heavy\s+games?|medium\s+weight|light\s+party|quick\s+filler|co-?op|legacy)\b",
    re.IGNORECASE,
)


def extract_group_preferences(
    transcript_text: str,
    *,
    use_cloud_dlp: bool = False,
    gcp_project_id: str | None = None,
) -> dict[str, str]:
    """Deterministically extract PII-scrubbed play-group preferences from conversation text."""
    clean = redact_pii(
        transcript_text,
        use_cloud_dlp=use_cloud_dlp,
        gcp_project_id=gcp_project_id,
    ).redacted_text
    prefs: dict[str, str] = {}

    if m_players := _GROUP_PLAYER_COUNT_RE.search(clean):
        raw_count = m_players.group(1) or m_players.group(2)
        if raw_count:
            count = int(raw_count)
            if 1 <= count <= 20:
                prefs["typical_player_count"] = str(count)

    if m_comb := _COMBINED_DURATION_RE.search(clean):
        total_mins = int(m_comb.group(1)) * 60 + int(m_comb.group(2))
        if 15 <= total_mins <= 600:
            prefs["typical_max_playtime_min"] = str(total_mins)
    elif m_hrs := _PLAYTIME_HOURS_RE.search(clean):
        mins = int(round(float(m_hrs.group(1)) * 60))
        if 15 <= mins <= 600:
            prefs["typical_max_playtime_min"] = str(mins)
    elif m_mins := _PLAYTIME_MINS_RE.search(clean):
        mins = int(m_mins.group(1))
        if 10 <= mins <= 600:
            prefs["typical_max_playtime_min"] = str(mins)

    styles = sorted({m.group(1).lower().strip() for m in _WEIGHT_PREF_RE.finditer(clean)})
    if styles:
        prefs["preferred_styles"] = ", ".join(styles)

    return prefs


class AsyncPreferenceMemoryConsolidator:
    """Runs non-blocking background memory extraction and persistence via asyncio tasks."""

    def __init__(
        self,
        campaign_store: CampaignStore,
        *,
        use_cloud_dlp: bool = False,
        gcp_project_id: str | None = None,
    ) -> None:
        self._store = campaign_store
        self._use_cloud_dlp = use_cloud_dlp
        self._gcp_project_id = gcp_project_id
        self._pending_tasks: set[asyncio.Task[Any]] = set()
        self._logger = get_structured_logger("memory.async_consolidator")

    def schedule_consolidation(
        self,
        *,
        user_id: str,
        session_id: str,
        transcript_text: str,
        invocation_id: str | None = None,
        trace_id: str | None = None,
        span_id: str | None = None,
        memory_service: Any | None = None,
        session_obj: Any | None = None,
    ) -> asyncio.Task[dict[str, str]]:
        """Schedule memory consolidation as a non-blocking background task."""
        if trace_id is None and invocation_id is not None:
            trace_id, span_id = get_invocation_trace_context(invocation_id)
        task = asyncio.create_task(
            self._consolidate(
                user_id=user_id,
                session_id=session_id,
                transcript_text=transcript_text,
                trace_id=trace_id,
                span_id=span_id,
                memory_service=memory_service,
                session_obj=session_obj,
            ),
            name=f"memory_consolidation_{session_id}",
        )
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)
        return task

    async def _consolidate(
        self,
        *,
        user_id: str,
        session_id: str,
        transcript_text: str,
        trace_id: str | None = None,
        span_id: str | None = None,
        memory_service: Any | None = None,
        session_obj: Any | None = None,
    ) -> dict[str, str]:
        """Extract preferences, scrub PII, write to SQLite, and sync ADK MemoryService."""
        try:
            prefs = await asyncio.to_thread(
                extract_group_preferences,
                transcript_text,
                use_cloud_dlp=self._use_cloud_dlp,
                gcp_project_id=self._gcp_project_id,
            )
            for key, value in prefs.items():
                await asyncio.to_thread(self._store.upsert_preference, user_id, key, value)

            if memory_service is not None and session_obj is not None:
                add_fn = getattr(memory_service, "add_session_to_memory", None)
                if callable(add_fn):
                    await add_fn(session_obj)

            log_structured_event(
                self._logger,
                "async_memory_consolidated",
                "Completed background preference memory consolidation.",
                trace_id=trace_id,
                span_id=span_id,
                user_id=user_id,
                session_id=session_id,
                updated_keys=sorted(prefs.keys()),
            )
            return prefs
        except Exception as exc:  # pragma: no cover - background task safety net
            log_structured_event(
                self._logger,
                "async_memory_error",
                f"Background memory consolidation failed: {exc}",
                level=logging.ERROR,
                trace_id=trace_id,
                span_id=span_id,
                user_id=user_id,
                session_id=session_id,
            )
            raise

    async def flush(self) -> None:
        """Await all in-flight background consolidation tasks (for clean shutdown/tests)."""
        if not self._pending_tasks:
            return
        await asyncio.gather(*list(self._pending_tasks), return_exceptions=False)
