"""Active PII scrubbing for messages, logs, and persistent memory pipelines."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

# Ordered from most specific to most general to avoid partial overlaps.
_PII_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "API_KEY",
        re.compile(r"\b(?:AIza[0-9A-Za-z\-_]{20,}|sk-[A-Za-z0-9\-_]{20,})\b"),
        "[REDACTED_SECRET]",
    ),
    (
        "EMAIL",
        re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"),
        "[REDACTED_EMAIL]",
    ),
    (
        "SSN",
        re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
        "[REDACTED_SSN]",
    ),
    (
        "PAYMENT_CARD",
        re.compile(r"\b(?:\d{4}[\s\-]?){3}\d{4}\b"),
        "[REDACTED_CARD]",
    ),
    (
        "PHONE",
        re.compile(
            r"(?<!\w)(?:\+?1[\s.\-]?)?(?:\(\d{3}\)|\d{3})[\s.\-]?\d{3}[\s.\-]?\d{4}(?!\w)"
        ),
        "[REDACTED_PHONE]",
    ),
    (
        "STREET_ADDRESS",
        re.compile(
            r"\b\d{1,5}\s+(?:[A-Za-z0-9.\-]+\s+){1,3}"
            r"(?:Street|St\.?|Avenue|Ave\.?|Road|Rd\.?|Boulevard|Blvd\.?|"
            r"Lane|Ln\.?|Drive|Dr\.?|Court|Ct\.?|Way|Place|Pl\.?|"
            r"Terrace|Ter\.?|Circle|Cir\.?|Parkway|Pkwy\.?)\b",
            re.IGNORECASE,
        ),
        "[REDACTED_ADDRESS]",
    ),
)


@dataclass(frozen=True)
class RedactionResult:
    """Result of scrubbing PII from text."""

    redacted_text: str
    redacted_types: list[str] = field(default_factory=list)
    redaction_count: int = 0


@lru_cache(maxsize=1)
def _get_cloud_dlp_client() -> Any:
    try:
        from google.cloud import dlp_v2  # type: ignore[import-untyped]
    except ImportError as exc:
        raise RuntimeError(
            "ENABLE_CLOUD_DLP=true requires `google-cloud-dlp`. "
            "Install with `uv sync --extra gcp`."
        ) from exc
    return dlp_v2.DlpServiceClient()


def _deidentify_with_cloud_dlp(text: str, project_id: str) -> str:
    """Call Google Cloud DLP (Sensitive Data Protection) when explicitly enabled."""
    dlp_client = _get_cloud_dlp_client()
    parent = f"projects/{project_id}/locations/global"
    inspect_config = {
        "info_types": [
            {"name": "EMAIL_ADDRESS"},
            {"name": "PHONE_NUMBER"},
            {"name": "STREET_ADDRESS"},
            {"name": "CREDIT_CARD_NUMBER"},
            {"name": "US_SOCIAL_SECURITY_NUMBER"},
        ]
    }
    deidentify_config = {
        "info_type_transformations": {
            "transformations": [
                {
                    "primitive_transformation": {
                        "replace_with_info_type_config": {}
                    }
                }
            ]
        }
    }
    response = dlp_client.deidentify_content(
        request={
            "parent": parent,
            "deidentify_config": deidentify_config,
            "inspect_config": inspect_config,
            "item": {"value": text},
        }
    )
    return str(response.item.value)


def redact_pii(
    text: str,
    *,
    use_cloud_dlp: bool = False,
    gcp_project_id: str | None = None,
) -> RedactionResult:
    """Scrub sensitive PII from text before logging, model calls, or storage."""
    if not text:
        return RedactionResult(redacted_text=text)

    working = text
    found_types: list[str] = []
    total_count = 0

    if use_cloud_dlp:
        if not gcp_project_id:
            raise ValueError("gcp_project_id is required when use_cloud_dlp=True.")
        dlp_out = _deidentify_with_cloud_dlp(working, gcp_project_id)
        if dlp_out != working:
            found_types.append("CLOUD_DLP")
            total_count += 1
        working = dlp_out

    for pii_type, pattern, replacement in _PII_PATTERNS:
        working, count = pattern.subn(replacement, working)
        if count > 0:
            found_types.append(pii_type)
            total_count += count

    return RedactionResult(
        redacted_text=working,
        redacted_types=found_types,
        redaction_count=total_count,
    )


def redact_payload(
    value: Any,
    *,
    use_cloud_dlp: bool = False,
    gcp_project_id: str | None = None,
) -> Any:
    """Recursively redact PII from strings inside dictionaries, lists, and tuples."""
    if isinstance(value, str):
        return redact_pii(
            value,
            use_cloud_dlp=use_cloud_dlp,
            gcp_project_id=gcp_project_id,
        ).redacted_text
    if isinstance(value, dict):
        return {
            str(k): redact_payload(
                v, use_cloud_dlp=use_cloud_dlp, gcp_project_id=gcp_project_id
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [
            redact_payload(v, use_cloud_dlp=use_cloud_dlp, gcp_project_id=gcp_project_id)
            for v in value
        ]
    if isinstance(value, tuple):
        return tuple(
            redact_payload(v, use_cloud_dlp=use_cloud_dlp, gcp_project_id=gcp_project_id)
            for v in value
        )
    return value
