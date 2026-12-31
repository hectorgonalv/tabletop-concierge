"""Structured JSON logging with trace correlation and automatic PII scrubbing."""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

from .pii_redactor import redact_payload, redact_pii
from .tracing import get_current_trace_context

LOGGER_NAMESPACE = "tabletop_concierge"


class JsonLogFormatter(logging.Formatter):
    """Formats every log record as single-line, PII-redacted structured JSON."""

    def __init__(
        self,
        *,
        use_cloud_dlp: bool = False,
        gcp_project_id: str | None = None,
    ) -> None:
        super().__init__()
        self._use_cloud_dlp = use_cloud_dlp
        self._gcp_project_id = gcp_project_id

    def format(self, record: logging.LogRecord) -> str:
        trace_id, span_id = get_current_trace_context()
        raw_message = record.getMessage()
        clean_message = redact_pii(
            raw_message,
            use_cloud_dlp=self._use_cloud_dlp,
            gcp_project_id=self._gcp_project_id,
        ).redacted_text

        envelope: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "event_type": getattr(record, "event_type", "log"),
            "message": clean_message,
            "trace_id": getattr(record, "trace_id", None) or trace_id,
            "span_id": getattr(record, "span_id", None) or span_id,
        }

        extra_fields = getattr(record, "structured_fields", None)
        if isinstance(extra_fields, dict) and extra_fields:
            envelope["metadata"] = redact_payload(
                extra_fields,
                use_cloud_dlp=self._use_cloud_dlp,
                gcp_project_id=self._gcp_project_id,
            )

        if record.exc_info:
            exc_text = self.formatException(record.exc_info)
            envelope["exception"] = redact_pii(
                exc_text,
                use_cloud_dlp=self._use_cloud_dlp,
                gcp_project_id=self._gcp_project_id,
            ).redacted_text

        return json.dumps(envelope, default=str, ensure_ascii=False)


def configure_json_logging(
    level: str = "INFO",
    *,
    use_cloud_dlp: bool = False,
    gcp_project_id: str | None = None,
) -> logging.Logger:
    """Configure the package logger to emit structured JSON to stderr."""
    logger = logging.getLogger(LOGGER_NAMESPACE)
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False

    formatter = JsonLogFormatter(
        use_cloud_dlp=use_cloud_dlp,
        gcp_project_id=gcp_project_id,
    )
    existing = [h for h in logger.handlers if isinstance(h.formatter, JsonLogFormatter)]
    if existing:
        for handler in existing:
            handler.setFormatter(formatter)
    else:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    return logger


def get_structured_logger(name: str = LOGGER_NAMESPACE) -> logging.Logger:
    """Return a child logger inheriting structured JSON formatting."""
    if not name.startswith(LOGGER_NAMESPACE):
        name = f"{LOGGER_NAMESPACE}.{name}"
    return logging.getLogger(name)


def log_structured_event(
    logger: logging.Logger,
    event_type: str,
    message: str,
    *,
    level: int = logging.INFO,
    trace_id: str | None = None,
    span_id: str | None = None,
    **metadata: Any,
) -> None:
    """Emit a structured JSON log record with explicit event_type and scrubbed metadata."""
    extra: dict[str, Any] = {
        "event_type": event_type,
        "structured_fields": metadata,
    }
    if trace_id is not None:
        extra["trace_id"] = trace_id
    if span_id is not None:
        extra["span_id"] = span_id
    logger.log(level, message, extra=extra)
