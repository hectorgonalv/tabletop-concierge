"""ADK Observability Plugin: Intent/Outcome JSON logs, OTel spans, PII scrubbing, async memory."""

from __future__ import annotations

import logging
import time
from typing import Any

from google.adk.agents.invocation_context import InvocationContext
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from ..memory.async_memory import AsyncPreferenceMemoryConsolidator
from ..observability.logging import get_structured_logger, log_structured_event
from ..observability.pii_redactor import redact_payload, redact_pii
from ..observability.tracing import (
    format_span_context,
    get_tracer,
    register_invocation_span,
    unregister_invocation_span,
)


class AgentOpsObservabilityPlugin(BasePlugin):
    """Captures end-to-end OTel traces, explicit tool intent vs. outcome logs, and PII scrubbing."""

    def __init__(
        self,
        *,
        memory_consolidator: AsyncPreferenceMemoryConsolidator | None = None,
        use_cloud_dlp: bool = False,
        gcp_project_id: str | None = None,
    ) -> None:
        super().__init__(name="agentops_observability_plugin")
        self._logger = get_structured_logger("plugins.observability")
        self._tracer = get_tracer("tabletop_concierge.observability")
        self._memory_consolidator = memory_consolidator
        self._use_cloud_dlp = use_cloud_dlp
        self._gcp_project_id = gcp_project_id
        self._run_spans: dict[str, Any] = {}
        self._tool_spans: dict[str, tuple[Any, float]] = {}
        self._recent_messages: dict[str, list[str]] = {}

    def _run_key(self, invocation_context: InvocationContext) -> str:
        return str(getattr(invocation_context, "invocation_id", id(invocation_context)))

    def _tool_key(self, tool: BaseTool, tool_context: ToolContext) -> str:
        inv_id = getattr(tool_context, "invocation_id", "unknown")
        call_id = getattr(tool_context, "function_call_id", None) or id(tool_context)
        return f"{inv_id}:{tool.name}:{call_id}"

    async def on_user_message_callback(
        self,
        *,
        invocation_context: InvocationContext,
        user_message: types.Content,
    ) -> types.Content | None:
        """Scrub sensitive PII from incoming user messages before LLM or DB persistence."""
        if not user_message.parts:
            return None

        modified = False
        cleaned_parts: list[types.Part] = []
        redacted_categories: list[str] = []
        collected_text: list[str] = []

        for part in user_message.parts:
            if getattr(part, "text", None):
                res = redact_pii(
                    part.text,
                    use_cloud_dlp=self._use_cloud_dlp,
                    gcp_project_id=self._gcp_project_id,
                )
                collected_text.append(res.redacted_text)
                if res.redaction_count > 0:
                    modified = True
                    redacted_categories.extend(res.redacted_types)
                    cleaned_parts.append(types.Part.from_text(text=res.redacted_text))
                else:
                    cleaned_parts.append(part)
            else:
                cleaned_parts.append(part)

        run_key = self._run_key(invocation_context)
        if collected_text:
            self._recent_messages.setdefault(run_key, []).append("\n".join(collected_text))

        if modified:
            log_structured_event(
                self._logger,
                "pii_redacted_inbound",
                "Redacted sensitive PII from user message prior to model invocation.",
                invocation_id=run_key,
                redacted_types=sorted(set(redacted_categories)),
            )
            return types.Content(role=user_message.role, parts=cleaned_parts)
        return None

    async def before_run_callback(
        self, *, invocation_context: InvocationContext
    ) -> types.Content | None:
        """Start a root OpenTelemetry span for the agent invocation."""
        run_key = self._run_key(invocation_context)
        session = getattr(invocation_context, "session", None)
        session_id = getattr(session, "id", "unknown")
        user_id = getattr(session, "user_id", "default_host")

        span = self._tracer.start_span(
            "agent.invocation",
            attributes={
                "agent.invocation_id": run_key,
                "agent.session_id": str(session_id),
                "agent.user_id": str(user_id),
            },
        )
        self._run_spans[run_key] = span
        register_invocation_span(run_key, span)
        trace_id, span_id = format_span_context(span)
        log_structured_event(
            self._logger,
            "invocation_started",
            "Started Tabletop Concierge invocation.",
            trace_id=trace_id,
            span_id=span_id,
            invocation_id=run_key,
            session_id=str(session_id),
        )
        return None

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> dict[str, Any] | None:
        """Log explicit tool INTENT before execution and open a child OTel tool span."""
        key = self._tool_key(tool, tool_context)
        safe_args = redact_payload(
            tool_args,
            use_cloud_dlp=self._use_cloud_dlp,
            gcp_project_id=self._gcp_project_id,
        )
        inv_id = str(getattr(tool_context, "invocation_id", ""))
        parent_span = self._run_spans.get(inv_id)
        parent_ctx = trace.set_span_in_context(parent_span) if parent_span is not None else None

        span = self._tracer.start_span(
            f"tool.{tool.name}",
            context=parent_ctx,
            attributes={
                "tool.name": tool.name,
                "agent.name": str(getattr(tool_context, "agent_name", "unknown")),
            },
        )
        self._tool_spans[key] = (span, time.perf_counter())
        trace_id, span_id = format_span_context(span)

        log_structured_event(
            self._logger,
            "tool_intent",
            f"Agent intends to execute tool '{tool.name}'.",
            trace_id=trace_id,
            span_id=span_id,
            tool_name=tool.name,
            agent_name=str(getattr(tool_context, "agent_name", "unknown")),
            intended_args=safe_args,
        )
        return None

    async def after_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Log actual tool OUTCOME after execution and close the linked OTel tool span."""
        key = self._tool_key(tool, tool_context)
        span_entry = self._tool_spans.pop(key, None)
        latency_ms: float | None = None
        trace_id: str | None = None
        span_id: str | None = None
        if span_entry is not None:
            span, started = span_entry
            trace_id, span_id = format_span_context(span)
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            outcome_status = (
                str(result.get("status", "unknown")) if isinstance(result, dict) else "ok"
            )
            span.set_attribute("tool.outcome_status", outcome_status)
            span.set_attribute("tool.latency_ms", latency_ms)
            if outcome_status == "error":
                err_code = str(result.get("error_code", "tool_error"))
                span.set_status(Status(StatusCode.ERROR, err_code))
            else:
                span.set_status(Status(StatusCode.OK))
            span.end()

        safe_result = redact_payload(
            result,
            use_cloud_dlp=self._use_cloud_dlp,
            gcp_project_id=self._gcp_project_id,
        )
        outcome_status = (
            str(safe_result.get("status", "unknown")) if isinstance(safe_result, dict) else "ok"
        )
        log_structured_event(
            self._logger,
            "tool_outcome",
            f"Tool '{tool.name}' completed with status '{outcome_status}'.",
            trace_id=trace_id,
            span_id=span_id,
            tool_name=tool.name,
            agent_name=str(getattr(tool_context, "agent_name", "unknown")),
            outcome_status=outcome_status,
            latency_ms=latency_ms,
            error_code=safe_result.get("error_code") if isinstance(safe_result, dict) else None,
        )
        return None

    async def on_tool_error_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> dict[str, Any] | None:
        """Close the OTel tool span with scrubbed error details and emit an error outcome log."""
        key = self._tool_key(tool, tool_context)
        span_entry = self._tool_spans.pop(key, None)
        latency_ms: float | None = None
        trace_id: str | None = None
        span_id: str | None = None
        safe_error_text = redact_pii(
            str(error),
            use_cloud_dlp=self._use_cloud_dlp,
            gcp_project_id=self._gcp_project_id,
        ).redacted_text
        if span_entry is not None:
            span, started = span_entry
            trace_id, span_id = format_span_context(span)
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            # Record scrubbed event instead of raw exception to prevent PII leakage into OTel.
            span.add_event(
                "exception",
                {
                    "exception.type": type(error).__name__,
                    "exception.message": safe_error_text,
                },
            )
            span.set_status(Status(StatusCode.ERROR, safe_error_text))
            span.end()

        log_structured_event(
            self._logger,
            "tool_outcome",
            f"Tool '{tool.name}' raised unhandled exception: {safe_error_text}",
            level=logging.ERROR,
            trace_id=trace_id,
            span_id=span_id,
            tool_name=tool.name,
            outcome_status="exception",
            latency_ms=latency_ms,
            exception_type=type(error).__name__,
        )
        return None

    async def on_run_error_callback(
        self, *, invocation_context: InvocationContext, error: Exception
    ) -> None:
        """Clean up active invocation span and buffered text when an unhandled run error escapes."""
        run_key = self._run_key(invocation_context)
        self._recent_messages.pop(run_key, None)
        span = self._run_spans.pop(run_key, None)
        unregister_invocation_span(run_key)
        trace_id, span_id = format_span_context(span)
        safe_error_text = redact_pii(
            str(error),
            use_cloud_dlp=self._use_cloud_dlp,
            gcp_project_id=self._gcp_project_id,
        ).redacted_text

        if span is not None:
            span.add_event(
                "exception",
                {
                    "exception.type": type(error).__name__,
                    "exception.message": safe_error_text,
                },
            )
            span.set_status(Status(StatusCode.ERROR, safe_error_text))
            span.end()

        log_structured_event(
            self._logger,
            "invocation_failed",
            f"Tabletop Concierge invocation failed: {safe_error_text}",
            level=logging.ERROR,
            trace_id=trace_id,
            span_id=span_id,
            invocation_id=run_key,
            exception_type=type(error).__name__,
        )

    async def after_run_callback(self, *, invocation_context: InvocationContext) -> None:
        """Close invocation OTel span and trigger non-blocking async memory consolidation."""
        run_key = self._run_key(invocation_context)
        span = self._run_spans.pop(run_key, None)
        unregister_invocation_span(run_key)
        trace_id, span_id = format_span_context(span)
        if span is not None:
            span.set_status(Status(StatusCode.OK))
            span.end()

        transcript = "\n".join(self._recent_messages.pop(run_key, []))
        session = getattr(invocation_context, "session", None)
        session_id = str(getattr(session, "id", "unknown"))
        user_id = str(getattr(session, "user_id", "default_host"))
        session_state = getattr(session, "state", None) or {}
        was_blocked = bool(session_state.get("temp:guardrail_blocked", False))

        if self._memory_consolidator is not None and transcript.strip() and not was_blocked:
            self._memory_consolidator.schedule_consolidation(
                user_id=user_id,
                session_id=session_id,
                transcript_text=transcript,
                trace_id=trace_id,
                span_id=span_id,
                memory_service=getattr(invocation_context, "memory_service", None),
                session_obj=session,
            )

        log_structured_event(
            self._logger,
            "invocation_completed",
            "Completed Tabletop Concierge invocation.",
            trace_id=trace_id,
            span_id=span_id,
            invocation_id=run_key,
            session_id=session_id,
            guardrail_blocked=was_blocked,
        )
