from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import structlog

from comex_worker.core.config import TracingConfig
from comex_worker.core.constants import VERSION

logger = structlog.get_logger(__name__)


class TracingHandle:
    """Optional OpenTelemetry tracing with OTLP/HTTP export.

    Attributes carry only bounded metadata (task/worker identifiers and status);
    never SQL text, parameters, secrets or raw rows.
    """

    def __init__(self, config: TracingConfig) -> None:
        self._config = config
        self._provider: Any = None
        self._tracer: Any = None
        self._enabled = config.enabled

    def setup(self) -> None:
        if not self._enabled:
            return
        try:
            from opentelemetry import trace
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                OTLPSpanExporter,
            )
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
            from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
        except Exception as exc:
            logger.warning("tracing.sdk_unavailable", error_type=type(exc).__name__)
            self._enabled = False
            return
        try:
            provider = TracerProvider(
                resource=Resource.create({"service.name": self._config.service_name}),
                sampler=ParentBased(TraceIdRatioBased(self._config.sample_ratio)),
            )
            if self._config.endpoint:
                provider.add_span_processor(
                    BatchSpanProcessor(
                        OTLPSpanExporter(endpoint=self._config.endpoint),
                    )
                )
            trace.set_tracer_provider(provider)
            self._provider = provider
            self._tracer = trace.get_tracer("comex_worker", VERSION)
        except Exception as exc:
            logger.warning("tracing.setup_failed", error_type=type(exc).__name__)
            self._enabled = False
            self._provider = None
            self._tracer = None

    @contextmanager
    def span(self, name: str, attributes: dict[str, Any] | None = None) -> Iterator[None]:
        if not self._enabled or self._tracer is None:
            yield
            return
        safe_attributes = {
            str(key): value
            for key, value in (attributes or {}).items()
            if value is not None and isinstance(value, (str, int, float, bool))
        }
        try:
            span_context = self._tracer.start_as_current_span(name, attributes=safe_attributes)
        except Exception as exc:
            logger.debug("tracing.span_start_failed", error_type=type(exc).__name__)
            yield
            return
        with span_context:
            yield

    def shutdown(self) -> None:
        if self._provider is not None:
            try:
                self._provider.shutdown()
            except Exception as exc:
                logger.debug("tracing.shutdown_failed", error_type=type(exc).__name__)
        self._provider = None
        self._tracer = None
