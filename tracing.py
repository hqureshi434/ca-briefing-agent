"""Optional OpenTelemetry tracing (for Nasiko or any OTLP backend).

Off unless OTEL_EXPORTER_OTLP_ENDPOINT is set. When on, spans go to an OTLP exporter that
reads its endpoint and headers from the standard OpenTelemetry environment variables
(OTEL_EXPORTER_OTLP_ENDPOINT, OTEL_EXPORTER_OTLP_HEADERS, OTEL_EXPORTER_OTLP_PROTOCOL), and
the CrewAI and OpenAI instrumentors are turned on. Header values (auth tokens) are never
printed or logged; neither is the endpoint, in case it embeds a token.
"""
from __future__ import annotations

import os

from opentelemetry import trace

SERVICE_NAME = "ca-briefing-agent"


def setup() -> bool:
    """Configure tracing if an OTLP endpoint is set. Returns True if tracing is on."""
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return False

    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    protocol = os.environ.get("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf").lower()
    if protocol == "grpc":
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
    else:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    resource = Resource.create({"service.name": os.environ.get("OTEL_SERVICE_NAME", SERVICE_NAME)})
    provider = TracerProvider(resource=resource)
    # No arguments: the exporter reads endpoint and headers from the environment itself.
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)

    from opentelemetry.instrumentation.crewai import CrewAIInstrumentor
    from opentelemetry.instrumentation.openai import OpenAIInstrumentor
    CrewAIInstrumentor().instrument()
    OpenAIInstrumentor().instrument()

    headers_set = bool(os.environ.get("OTEL_EXPORTER_OTLP_HEADERS"))
    print(f">>> Tracing ON: OTLP ({protocol}), auth headers {'set' if headers_set else 'not set'}; "
          "CrewAI and OpenAI instrumented", flush=True)
    return True


tracer = trace.get_tracer(SERVICE_NAME)  # a no-op tracer when tracing is off
