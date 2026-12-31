"""Typed application configuration wired 1-to-1 to .env.example."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional when env already populated
    load_dotenv = None

REPO_ROOT = Path(__file__).resolve().parents[2]


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or raw.strip() == "":
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean environment value: {raw!r}")


def _parse_int(raw: str | None, default: int, name: str) -> int:
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got {raw!r}") from exc


def _resolve_path(raw: str | None, default_rel: str) -> Path:
    candidate = Path(raw.strip()) if raw and raw.strip() else Path(default_rel)
    if candidate.is_absolute():
        return candidate
    return (REPO_ROOT / candidate).resolve()


def _resolve_session_db_url(raw: str | None) -> str:
    url = (raw or "sqlite+aiosqlite:///./data/runtime/sessions.db").strip()
    for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
        if url.startswith(prefix):
            remainder = url[len(prefix) :]
            if remainder and remainder != ":memory:" and not Path(remainder).is_absolute():
                resolved = (REPO_ROOT / remainder).resolve()
                return f"{prefix}{resolved}"
    return url


class AppSettings(BaseModel):
    """Immutable runtime settings validated at startup."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Authentication & GCP
    google_genai_use_vertexai: bool = False
    google_cloud_project: str | None = None
    google_cloud_location: str = "global"
    gemini_api_key: str | None = None
    gemini_api_key_secret_name: str | None = None

    # Strategic model routing: fast Flash for filtering/retrieval/logging, Pro for reasoning
    fast_model_name: str = "gemini-helium"
    reasoning_model_name: str = "gemini-4-neon"

    # Storage & compaction
    session_db_url: str = f"sqlite+aiosqlite:///{(REPO_ROOT / 'data/runtime/sessions.db')}"
    campaign_db_path: Path = REPO_ROOT / "data/runtime/campaign_state.db"
    rules_db_path: Path = REPO_ROOT / "data/runtime/rules_index.db"
    game_catalog_path: Path = REPO_ROOT / "data/game_catalog.csv"
    synthetic_rules_path: Path = REPO_ROOT / "data/synthetic_rulebooks.json"
    local_rulebooks_dir: Path = REPO_ROOT / "data/local_rulebooks"
    compaction_interval: int = Field(default=4, gt=0)
    compaction_overlap_size: int = Field(default=1, ge=0)

    # Observability, tracing & privacy guardrails
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    otel_service_name: str = "tabletop-concierge"
    otel_exporter_otlp_endpoint: str | None = None
    enable_cloud_trace: bool = False
    enable_cloud_dlp: bool = False
    allow_spoiler_level: int = Field(default=0, ge=0, le=3)

    @model_validator(mode="after")
    def _validate_consistency(self) -> AppSettings:
        if self.compaction_overlap_size >= self.compaction_interval:
            raise ValueError(
                "COMPACTION_OVERLAP_SIZE must be strictly less than COMPACTION_INTERVAL "
                f"(got overlap={self.compaction_overlap_size}, "
                f"interval={self.compaction_interval})."
            )
        if self.enable_cloud_dlp and not self.google_cloud_project:
            raise ValueError(
                "ENABLE_CLOUD_DLP=true requires GOOGLE_CLOUD_PROJECT to be set."
            )
        if self.enable_cloud_trace and not self.google_cloud_project:
            raise ValueError(
                "ENABLE_CLOUD_TRACE=true requires GOOGLE_CLOUD_PROJECT to be set."
            )
        return self

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> AppSettings:
        """Build validated AppSettings from environment variables."""
        if env is None and load_dotenv is not None:
            load_dotenv(REPO_ROOT / ".env", override=False)
        source = os.environ if env is None else env

        def _opt_str(key: str) -> str | None:
            val = source.get(key)
            if val is None or val.strip() == "":
                return None
            return val.strip()

        raw_log_level = (source.get("LOG_LEVEL") or "INFO").strip().upper()

        return cls(
            google_genai_use_vertexai=_parse_bool(source.get("GOOGLE_GENAI_USE_VERTEXAI"), False),
            google_cloud_project=_opt_str("GOOGLE_CLOUD_PROJECT"),
            google_cloud_location=(source.get("GOOGLE_CLOUD_LOCATION") or "global").strip(),
            gemini_api_key=_opt_str("GEMINI_API_KEY"),
            gemini_api_key_secret_name=_opt_str("GEMINI_API_KEY_SECRET_NAME"),
            fast_model_name=(source.get("FAST_MODEL_NAME") or "gemini-helium").strip(),
            reasoning_model_name=(source.get("REASONING_MODEL_NAME") or "gemini-4-neon").strip(),
            session_db_url=_resolve_session_db_url(source.get("SESSION_DB_URL")),
            campaign_db_path=_resolve_path(
                source.get("CAMPAIGN_DB_PATH"), "data/runtime/campaign_state.db"
            ),
            rules_db_path=_resolve_path(source.get("RULES_DB_PATH"), "data/runtime/rules_index.db"),
            game_catalog_path=_resolve_path(
                source.get("GAME_CATALOG_PATH"), "data/game_catalog.csv"
            ),
            synthetic_rules_path=_resolve_path(
                source.get("SYNTHETIC_RULES_PATH"), "data/synthetic_rulebooks.json"
            ),
            local_rulebooks_dir=_resolve_path(
                source.get("LOCAL_RULEBOOKS_DIR"), "data/local_rulebooks"
            ),
            compaction_interval=_parse_int(
                source.get("COMPACTION_INTERVAL"), 4, "COMPACTION_INTERVAL"
            ),
            compaction_overlap_size=_parse_int(
                source.get("COMPACTION_OVERLAP_SIZE"), 1, "COMPACTION_OVERLAP_SIZE"
            ),
            log_level=raw_log_level,  # type: ignore[arg-type]
            otel_service_name=(source.get("OTEL_SERVICE_NAME") or "tabletop-concierge").strip(),
            otel_exporter_otlp_endpoint=_opt_str("OTEL_EXPORTER_OTLP_ENDPOINT"),
            enable_cloud_trace=_parse_bool(source.get("ENABLE_CLOUD_TRACE"), False),
            enable_cloud_dlp=_parse_bool(source.get("ENABLE_CLOUD_DLP"), False),
            allow_spoiler_level=_parse_int(
                source.get("ALLOW_SPOILER_LEVEL"), 0, "ALLOW_SPOILER_LEVEL"
            ),
        )


@lru_cache(maxsize=1)
def get_settings() -> AppSettings:
    """Return cached AppSettings loaded from the environment."""
    return AppSettings.from_env()
