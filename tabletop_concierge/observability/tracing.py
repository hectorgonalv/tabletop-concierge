"""OpenTelemetry distributed tracing setup for agent invocations and tool spans."""

from __future__ import annotations

from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
)
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

_PROVIDER: TracerProvider | None = None
_IN_MEMORY_EXPORTER: InMemorySpanExporter | None = None
_ATTACHED_OTLP_ENDPOINTS: set[str] = set()
_ATTACHED_CLOUD_TRACE_PROJECTS: set[str] = set()
_ACTIVE_INVOCATION_SPANS: dict[str, Any] = {}


def configure_tracing(
    service_name: str = "tabletop-concierge",
    otlp_endpoint: str | None = None,
    *,
    enable_cloud_trace: bool = False,
    gcp_project_id: str | None = None,
    record_in_memory: bool = False,
    extra_exporter: SpanExporter | None = None,
) -> TracerProvider:
    """Configure OpenTelemetry TracerProvider safely across repeated calls and tests."""
    global _PROVIDER, _IN_MEMORY_EXPORTER

    if _PROVIDER is None:
        resource = Resource.create({"service.name": service_name})
        _PROVIDER = TracerProvider(resource=resource)
        trace.set_tracer_provider(_PROVIDER)

    if otlp_endpoint and otlp_endpoint not in _ATTACHED_OTLP_ENDPOINTS:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        _PROVIDER.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=otlp_endpoint))
        )
        _ATTACHED_OTLP_ENDPOINTS.add(otlp_endpoint)

    if enable_cloud_trace:
        if not gcp_project_id:
            raise ValueError("gcp_project_id is required when enable_cloud_trace=True.")
        if gcp_project_id not in _ATTACHED_CLOUD_TRACE_PROJECTS:
            try:
                from opentelemetry.exporter.cloud_trace import (  # type: ignore[import-untyped]
                    CloudTraceSpanExporter,
                )
            except ImportError as exc:
                raise RuntimeError(
                    "ENABLE_CLOUD_TRACE=true requires `opentelemetry-exporter-gcp-trace`. "
                    "Install with `uv sync --extra gcp`."
                ) from exc
            _PROVIDER.add_span_processor(
                BatchSpanProcessor(CloudTraceSpanExporter(project_id=gcp_project_id))
            )
            _ATTACHED_CLOUD_TRACE_PROJECTS.add(gcp_project_id)

    if record_in_memory and _IN_MEMORY_EXPORTER is None:
        _IN_MEMORY_EXPORTER = InMemorySpanExporter()
        _PROVIDER.add_span_processor(SimpleSpanProcessor(_IN_MEMORY_EXPORTER))

    if extra_exporter is not None:
        _PROVIDER.add_span_processor(SimpleSpanProcessor(extra_exporter))

    return _PROVIDER


def get_tracer(name: str = "tabletop_concierge") -> trace.Tracer:
    """Return an OpenTelemetry tracer backed by the configured TracerProvider."""
    provider = _PROVIDER or configure_tracing(record_in_memory=False)
    return provider.get_tracer(name)


def get_in_memory_exporter() -> InMemorySpanExporter | None:
    """Return the in-memory span exporter when enabled for diagnostics/tests."""
    return _IN_MEMORY_EXPORTER


def format_span_context(span: Any) -> tuple[str | None, str | None]:
    """Extract hex (trace_id, span_id) strings from a given OpenTelemetry span."""
    ctx: Any = span.get_span_context() if span is not None else None
    if ctx is None or not getattr(ctx, "is_valid", False):
        return None, None
    return f"{ctx.trace_id:032x}", f"{ctx.span_id:016x}"


def register_invocation_span(invocation_id: str, span: Any) -> None:
    """Track active root span per invocation_id so guardrail and memory logs correlate traces."""
    _ACTIVE_INVOCATION_SPANS[invocation_id] = span


def unregister_invocation_span(invocation_id: str) -> None:
    """Remove completed invocation span from the active lookup table."""
    _ACTIVE_INVOCATION_SPANS.pop(invocation_id, None)


def get_invocation_trace_context(invocation_id: str | None) -> tuple[str | None, str | None]:
    """Return (trace_id, span_id) for a given invocation_id, or active ambient span context."""
    if invocation_id and invocation_id in _ACTIVE_INVOCATION_SPANS:
        return format_span_context(_ACTIVE_INVOCATION_SPANS[invocation_id])
    return get_current_trace_context()


def get_current_trace_context() -> tuple[str | None, str | None]:
    """Return active hex (trace_id, span_id) strings if currently inside an OTel span."""
    return format_span_context(trace.get_current_span())
