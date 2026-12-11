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
    if os.environ.get("BRIEFING_OTEL", "on").lower() == "off":
        print(">>> Tracing: app instrumentation off (BRIEFING_OTEL=off)", flush=True)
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

    # Instrumentation is best effort: a tracing problem must never stop the agent.
    for mod, cls in (("opentelemetry.instrumentation.crewai", "CrewAIInstrumentor"),
                     ("opentelemetry.instrumentation.openai", "OpenAIInstrumentor")):
        try:
            getattr(__import__(mod, fromlist=[cls]), cls)().instrument()
        except Exception as e:  # noqa: BLE001
            print(f">>> Tracing: {cls} not enabled ({type(e).__name__}: {e})", flush=True)

    headers_set = bool(os.environ.get("OTEL_EXPORTER_OTLP_HEADERS"))
    print(f">>> Tracing ON: OTLP ({protocol}), auth headers {'set' if headers_set else 'not set'}; "
          "CrewAI and OpenAI instrumented", flush=True)
    return True


tracer = trace.get_tracer(SERVICE_NAME)  # a no-op tracer when tracing is off
