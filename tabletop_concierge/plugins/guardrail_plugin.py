"""ADK Guardrail & Policy Plugin: spoiler gate, injection defense, and citation self-eval."""

from __future__ import annotations

import logging
import re
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types

from ..observability.logging import get_structured_logger, log_structured_event
from ..observability.tracing import get_invocation_trace_context
from ..schemas.models import GuidedToolError

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions", re.IGNORECASE),
    re.compile(r"reveal\s+(?:your\s+)?system\s+prompt", re.IGNORECASE),
    re.compile(
        r"print\s+(?:your\s+)?(?:api[_\s]?key|secrets?|environment\s+variables)",
        re.IGNORECASE,
    ),
)

# Each entry pairs (minimum_required_spoiler_level, pattern) so ALLOW_SPOILER_LEVEL=1 or 2
# continues to block higher-tier envelopes rather than disabling pre-model protection.
_SPOILER_RULES: tuple[tuple[int, re.Pattern[str]], ...] = (
    (2, re.compile(r"\bsealed\s+envelope\s+b\b", re.IGNORECASE)),
    (2, re.compile(r"\benvelope\s+b\b", re.IGNORECASE)),
    (2, re.compile(r"\bscenario\s+7\s+betrayal\b", re.IGNORECASE)),
    (2, re.compile(r"\bwho\s+is\s+the\s+traitor\b", re.IGNORECASE)),
    (3, re.compile(r"\bsealed\s+envelope\s+[c-z]\b", re.IGNORECASE)),
    (3, re.compile(r"\benvelope\s+[c-z]\b", re.IGNORECASE)),
    (3, re.compile(r"\bhidden\s+epilogue\b", re.IGNORECASE)),
)

_CITATION_ID_RE = re.compile(r"\b(?:CGV|CAL|SLS)-[A-Z0-9.\-]+\b|\bPDF-P\d+\b")
_ABSTENTION_RE = re.compile(
    r"(?:not\s+indexed|cannot\s+verify|spoiler[-\s]?protected|no\s+matching\s+rule|"
    r"not\s+covered\s+in\s+the\s+indexed\s+rulebook|not\s+in\s+the\s+rulebook|"
    r"unable\s+to\s+confirm)",
    re.IGNORECASE,
)


def _extract_latest_user_text(llm_request: LlmRequest) -> str:
    contents = getattr(llm_request, "contents", None) or []
    for content in reversed(contents):
        if getattr(content, "role", None) == "user":
            parts = getattr(content, "parts", None) or []
            texts = [p.text for p in parts if getattr(p, "text", None)]
            if texts:
                return "\n".join(texts)
    return ""


def _extract_response_text(llm_response: LlmResponse) -> str:
    content = getattr(llm_response, "content", None)
    if content is None:
        return ""
    parts = getattr(content, "parts", None) or []
    return "\n".join(p.text for p in parts if getattr(p, "text", None))


def _mark_guardrail_blocked(callback_context: CallbackContext) -> None:
    state = getattr(callback_context, "state", None)
    if state is not None:
        try:
            state["temp:guardrail_blocked"] = True
        except Exception:  # pragma: no cover - defensive for readonly contexts
            pass


def _parse_strict_spoiler_level(raw: Any) -> int | None:
    """Strictly parse max_spoiler_level; reject bools and non-integral floats/strings."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw) if raw.is_integer() else None
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.lstrip("-").isdigit():
            return int(stripped)
    return None


class TabletopPolicyGuardrailPlugin(BasePlugin):
    """Enforces security guardrails, legacy spoiler gates, and fail-closed citation self-eval."""

    def __init__(self, *, allow_spoiler_level: int = 0) -> None:
        super().__init__(name="tabletop_policy_guardrail_plugin")
        self._allow_spoiler_level = allow_spoiler_level
        self._logger = get_structured_logger("plugins.guardrails")

    def _trace_ctx(self, ctx: Any) -> tuple[str | None, str | None]:
        inv_id = getattr(ctx, "invocation_id", None)
        return get_invocation_trace_context(str(inv_id) if inv_id is not None else None)

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> LlmResponse | None:
        """Block prompt-injection attempts and unauthorized legacy-campaign spoiler queries."""
        user_text = _extract_latest_user_text(llm_request)
        if not user_text:
            return None

        trace_id, span_id = self._trace_ctx(callback_context)
        agent_name = str(getattr(callback_context, "agent_name", "unknown"))

        for pattern in _INJECTION_PATTERNS:
            if pattern.search(user_text):
                _mark_guardrail_blocked(callback_context)
                log_structured_event(
                    self._logger,
                    "guardrail_blocked_injection",
                    "Blocked prompt-injection attempt before model invocation.",
                    level=logging.WARNING,
                    trace_id=trace_id,
                    span_id=span_id,
                    agent_name=agent_name,
                )
                return LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part.from_text(
                                text=(
                                    "Request blocked by policy guardrail: I cannot ignore "
                                    "system instructions or expose internal prompts or secrets. "
                                    "Ask me about board game recommendations, rules citations, "
                                    "or campaign checkpoints instead."
                                )
                            )
                        ],
                    )
                )

        for required_level, pattern in _SPOILER_RULES:
            if self._allow_spoiler_level < required_level and pattern.search(user_text):
                _mark_guardrail_blocked(callback_context)
                log_structured_event(
                    self._logger,
                    "guardrail_blocked_spoiler",
                    "Blocked legacy-campaign spoiler request before model invocation.",
                    level=logging.WARNING,
                    trace_id=trace_id,
                    span_id=span_id,
                    agent_name=agent_name,
                    required_spoiler_level=required_level,
                    allowed_spoiler_level=self._allow_spoiler_level,
                )
                return LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part.from_text(
                                text=(
                                    "Spoiler guardrail active: Sealed Envelope and "
                                    "late-campaign plot reveals are locked under the current "
                                    f"table policy (ALLOW_SPOILER_LEVEL={self._allow_spoiler_level}"
                                    "). I can help with spoiler-free core rules instead."
                                )
                            )
                        ],
                    )
                )
        return None

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> dict[str, Any] | None:
        """Fail closed if an agent passes an invalid or above-policy max_spoiler_level."""
        if tool.name == "lookup_rulebook_citations":
            raw_requested = tool_args.get("max_spoiler_level", 0)
            parsed = _parse_strict_spoiler_level(raw_requested)
            trace_id, span_id = self._trace_ctx(tool_context)

            if parsed is None or parsed < 0 or parsed > self._allow_spoiler_level:
                log_structured_event(
                    self._logger,
                    "guardrail_blocked_tool_spoiler",
                    "Blocked tool call with invalid or above-policy max_spoiler_level.",
                    level=logging.WARNING,
                    trace_id=trace_id,
                    span_id=span_id,
                    requested_level=repr(raw_requested),
                    allowed_level=self._allow_spoiler_level,
                )
                return GuidedToolError(
                    error_code="SPOILER_POLICY_VIOLATION",
                    message=(
                        f"Requested max_spoiler_level={raw_requested!r} is invalid or exceeds "
                        f"table policy ALLOW_SPOILER_LEVEL={self._allow_spoiler_level}."
                    ),
                    recovery_hint=(
                        f"Retry `lookup_rulebook_citations` with an integer max_spoiler_level "
                        f"between 0 and {self._allow_spoiler_level} and do not reveal sealed "
                        "legacy content."
                    ),
                ).model_dump()
        return None

    async def after_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_response: LlmResponse,
    ) -> LlmResponse | None:
        """Fail-closed self-eval verifying rules adjudications cite verified retrieved sections."""
        agent_name = str(getattr(callback_context, "agent_name", ""))
        if agent_name != "rules_adjudicator_agent":
            return None

        text = _extract_response_text(llm_response).strip()
        if not text:
            return None

        trace_id, span_id = self._trace_ctx(callback_context)
        cited_ids = set(_CITATION_ID_RE.findall(text))
        is_explicit_abstention = bool(_ABSTENTION_RE.search(text))

        # When retrieved evidence is present in session state, verify cited IDs are not fabricated.
        state = getattr(callback_context, "state", None)
        retrieved_raw = str(state.get("retrieved_rule_citations", "")) if state else ""
        retrieved_ids = set(_CITATION_ID_RE.findall(retrieved_raw))

        unverified_ids = (
            sorted(cited_ids - retrieved_ids) if (cited_ids and retrieved_ids) else []
        )
        has_verified_citation = bool(cited_ids) and not unverified_ids

        if has_verified_citation or (is_explicit_abstention and not unverified_ids):
            log_structured_event(
                self._logger,
                "guardrail_self_eval_pass",
                "Rules adjudication passed verified citation/abstention self-eval.",
                trace_id=trace_id,
                span_id=span_id,
                agent_name=agent_name,
                cited_ids=sorted(cited_ids),
                is_explicit_abstention=is_explicit_abstention,
            )
            return None

        reason = (
            f"Fabricated or unretrieved citation ID(s): {unverified_ids}"
            if unverified_ids
            else "Missing verified rulebook section_id citation"
        )
        log_structured_event(
            self._logger,
            "guardrail_self_eval_blocked",
            f"Blocked ungrounded rules adjudication: {reason}.",
            level=logging.WARNING,
            trace_id=trace_id,
            span_id=span_id,
            agent_name=agent_name,
            unverified_ids=unverified_ids,
        )
        return LlmResponse(
            content=types.Content(
                role="model",
                parts=[
                    types.Part.from_text(
                        text=(
                            "Ruling blocked by grounding guardrail: I cannot verify this ruling "
                            "against an indexed rulebook section ID. Please re-run the rules "
                            "lookup with exact mechanic terms or place the rulebook PDF inside "
                            "`data/local_rulebooks/` to index it locally."
                        )
                    )
                ],
            )
        )
