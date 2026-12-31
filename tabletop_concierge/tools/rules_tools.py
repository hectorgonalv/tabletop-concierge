"""Rules Adjudicator tools backed by SQLite FTS5 synthetic rulebooks and local PDFs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ..config.settings import get_settings
from ..schemas.models import (
    GuidedToolError,
    PdfIngestRequest,
    PdfIngestResponse,
    RuleLookupRequest,
    RuleLookupResponse,
)
from ..storage.rules_store import RulesStore

_RULES_STORE: RulesStore | None = None
_ALLOW_SPOILER_LEVEL: int | None = None
_LOCAL_RULEBOOKS_DIR: Path | None = None


def configure_rules_store(store: RulesStore | None) -> None:
    """Inject a RulesStore instance (used at startup and in isolated unit tests)."""
    global _RULES_STORE
    _RULES_STORE = store


def configure_rules_policy(
    *,
    allow_spoiler_level: int | None = None,
    local_rulebooks_dir: Path | None = None,
) -> None:
    """Inject explicit spoiler policy and local PDF directory from AppSettings."""
    global _ALLOW_SPOILER_LEVEL, _LOCAL_RULEBOOKS_DIR
    _ALLOW_SPOILER_LEVEL = allow_spoiler_level
    _LOCAL_RULEBOOKS_DIR = local_rulebooks_dir


def _get_rules_store() -> RulesStore:
    global _RULES_STORE
    if _RULES_STORE is None:
        settings = get_settings()
        _RULES_STORE = RulesStore(
            db_path=settings.rules_db_path,
            synthetic_rules_path=settings.synthetic_rules_path,
        )
    return _RULES_STORE


def _get_allow_spoiler_level() -> int:
    if _ALLOW_SPOILER_LEVEL is not None:
        return _ALLOW_SPOILER_LEVEL
    return get_settings().allow_spoiler_level


def _get_local_rulebooks_dir() -> Path:
    if _LOCAL_RULEBOOKS_DIR is not None:
        return _LOCAL_RULEBOOKS_DIR
    return get_settings().local_rulebooks_dir


def lookup_rulebook_citations(
    game_name: str,
    question: str,
    max_spoiler_level: int = 0,
    limit: int = 3,
) -> dict[str, Any]:
    """Search indexed rulebooks and return grounded section citations with spoiler protection.

    Use this tool before answering any board game rules question. Never invent rules from
    memory; always cite the returned `section_id` values verbatim.

    Args:
        game_name: Exact title of the board game whose rules should be searched.
        question: Specific rule interaction, phase order, or edge-case question.
        max_spoiler_level: Requested spoiler ceiling (0 = spoiler-free core rules; capped by
            application ALLOW_SPOILER_LEVEL policy).
        limit: Maximum number of rule sections to return (1 to 8, default 3).

    Returns:
        A JSON-serializable dict matching `RuleLookupResponse` with grounded citations,
        or a `GuidedToolError` explaining why no citations were returned and how to recover.
    """
    try:
        req = RuleLookupRequest(
            game_name=game_name,
            question=question,
            max_spoiler_level=max_spoiler_level,
            limit=limit,
        )
    except ValidationError as exc:
        return GuidedToolError(
            error_code="INVALID_RULE_QUERY",
            message=f"Rule lookup arguments failed validation: {exc.errors()[0]['msg']}",
            recovery_hint=(
                "Provide a valid game_name (>=2 chars), question (>=3 chars), "
                "and max_spoiler_level between 0 and 3, then retry `lookup_rulebook_citations`."
            ),
        ).model_dump()

    enforced_spoiler_ceiling = min(req.max_spoiler_level, _get_allow_spoiler_level())

    store = _get_rules_store()
    resolved_game, suggestions = store.resolve_game_name(req.game_name)
    if resolved_game is None:
        return GuidedToolError(
            error_code="RULEBOOK_NOT_INDEXED",
            message=f"No rulebook is currently indexed for {req.game_name!r}.",
            recovery_hint=(
                "Tell the user no rulebook is indexed for that game yet. If they meant one of "
                "`suggested_alternatives`, re-call `lookup_rulebook_citations` with that exact "
                "name; otherwise explain they can place a local PDF in data/local_rulebooks/ "
                "and call `ingest_local_rulebook_pdf`."
            ),
            suggested_alternatives=suggestions,
        ).model_dump()

    citations, blocked_spoilers = store.search_rules(
        resolved_game,
        req.question,
        max_spoiler_level=enforced_spoiler_ceiling,
        limit=req.limit,
    )

    if not citations and blocked_spoilers > 0:
        return GuidedToolError(
            error_code="SPOILER_CONTENT_BLOCKED",
            message=(
                f"Matched {blocked_spoilers} sealed legacy section(s) for {resolved_game!r}, "
                f"but all exceeded the active spoiler ceiling (level {enforced_spoiler_ceiling})."
            ),
            recovery_hint=(
                "Do NOT reveal sealed envelope or late-campaign plot details. Inform the user "
                "that those sections are spoiler-protected under the current table policy."
            ),
        ).model_dump()

    if not citations:
        return GuidedToolError(
            error_code="NO_MATCHING_RULE_SECTION",
            message=(
                f"No indexed rule section for {resolved_game!r} matched the query terms "
                f"in {req.question!r}."
            ),
            recovery_hint=(
                "Retry `lookup_rulebook_citations` once with broader mechanic keywords from the "
                "game; if still empty, state clearly that the rule is not covered in the indexed "
                "rulebook rather than guessing."
            ),
        ).model_dump()

    return RuleLookupResponse(
        game_name=resolved_game,
        citations=citations,
        blocked_spoiler_sections=blocked_spoilers,
    ).model_dump()


def ingest_local_rulebook_pdf(game_name: str, filename: str) -> dict[str, Any]:
    """Index a local, gitignored rulebook PDF stored in `data/local_rulebooks/`.

    Use this tool only when the user explicitly asks to load a PDF rulebook they placed
    inside their local `data/local_rulebooks/` folder. Copyrighted PDFs are never committed
    to Git; they are indexed locally into SQLite FTS5 for citation lookup.

    Args:
        game_name: Board game title under which extracted PDF pages should be indexed.
        filename: Bare PDF filename inside `data/local_rulebooks/` (must end in `.pdf`).

    Returns:
        A JSON-serializable `PdfIngestResponse` dict, or a `GuidedToolError` with clear
        recovery instructions if the file is missing, invalid, or attempts path traversal.
    """
    try:
        req = PdfIngestRequest(game_name=game_name, filename=filename)
    except ValidationError as exc:
        return GuidedToolError(
            error_code="INVALID_PDF_REQUEST",
            message=f"Invalid PDF ingestion request: {exc.errors()[0]['msg']}",
            recovery_hint=(
                "Use a bare `.pdf` filename (no folders or `..`) located directly inside "
                "data/local_rulebooks/ and retry `ingest_local_rulebook_pdf`."
            ),
        ).model_dump()

    store = _get_rules_store()
    local_dir = _get_local_rulebooks_dir()
    try:
        pages = store.ingest_local_pdf(req.game_name, req.filename, local_dir)
    except FileNotFoundError:
        return GuidedToolError(
            error_code="LOCAL_PDF_NOT_FOUND",
            message=f"Could not find {req.filename!r} inside {local_dir}.",
            recovery_hint=(
                "Ask the user to copy the PDF into `data/local_rulebooks/` and confirm "
                "the exact filename before retrying."
            ),
        ).model_dump()
    except (ValueError, RuntimeError) as exc:
        return GuidedToolError(
            error_code="PDF_INGESTION_FAILED",
            message=str(exc),
            recovery_hint="Verify the PDF contains selectable text and `pypdf` is installed.",
        ).model_dump()

    return PdfIngestResponse(
        game_name=req.game_name,
        filename=req.filename,
        pages_indexed=pages,
    ).model_dump()
