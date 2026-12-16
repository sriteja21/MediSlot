"""Structured logging, tracing, metrics and correlation IDs for every Lambda.

One contract for all functions (design doc sections 2-6):

- Logs are JSON (Powertools Logger). Existing ``logging.getLogger(...)`` calls
  are routed through the same formatter, so every line carries
  ``correlation_id``, ``service``, ``function_name`` and ``xray_trace_id``.
- Custom metrics go to the ``medislot`` namespace as CloudWatch Embedded
  Metric Format, with the bounded ``Environment`` dimension.
- A correlation ID is accepted at the edge (``X-Correlation-Id``) or created,
  and carried through SQS bodies, EventBridge details and Step Functions input.
  It is separate from the X-Ray trace ID.

Usage in a handler module::

    from shared.observability import instrument, record

    @instrument
    def lambda_handler(event, context): ...
"""

import functools
import logging
import os
import re
import uuid
from contextvars import ContextVar
from typing import Any, Callable

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.metrics import MetricUnit, single_metric

NAMESPACE = "medislot"
CORRELATION_HEADER = "x-correlation-id"
_VALID_ID = re.compile(r"^[A-Za-z0-9._:-]{8,64}$")

# MEDISLOT_SERVICE names the service on logs and traces. It is deliberately not
# POWERTOOLS_SERVICE_NAME: that would add a "service" dimension to every
# metric, and alarms/dashboards would then have to match it too.
SERVICE = os.environ.get("MEDISLOT_SERVICE", "medislot")
ENVIRONMENT = os.environ.get("ENVIRONMENT", "dev")

logger = Logger(service=SERVICE, utc=True)
tracer = Tracer(service=SERVICE)
metrics = Metrics(namespace=NAMESPACE)
metrics.set_default_dimensions(Environment=ENVIRONMENT)

_correlation_id: ContextVar[str] = ContextVar("correlation_id", default="")


def _valid(value: Any) -> str | None:
    text = str(value or "").strip()
    return text if _VALID_ID.fullmatch(text) else None


def new_correlation_id() -> str:
    return f"req-{uuid.uuid4()}"


def extract_correlation_id(event: Any) -> str:
    """Find the caller's correlation ID in any MediSlot trigger, or create one.

    Order: API header, SQS message body, EventBridge detail (direct or via SQS),
    Step Functions input. Anything malformed is ignored, never trusted.
    """
    import json

    if not isinstance(event, dict):
        return new_correlation_id()

    headers = event.get("headers")
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).lower() == CORRELATION_HEADER and _valid(value):
                return _valid(value)

    candidates: list[Any] = []
    records = event.get("Records")
    for record in records if isinstance(records, list) else []:
        if not isinstance(record, dict):
            continue
        try:
            body = json.loads(record.get("body") or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(body, dict):
            candidates.append(body.get("correlation_id"))
            detail = body.get("detail")
            if isinstance(detail, dict):
                candidates.append(detail.get("correlation_id"))
    detail = event.get("detail")
    if isinstance(detail, dict):
        candidates.append(detail.get("correlation_id"))
    candidates.append((event.get("input") or {}).get("correlation_id") if isinstance(event.get("input"), dict) else None)
    candidates.append(event.get("correlation_id"))

    for candidate in candidates:
        if _valid(candidate):
            return _valid(candidate)
    return new_correlation_id()


def current_correlation_id() -> str:
    """The active request's ID, to copy into outgoing messages and events."""
    value = _correlation_id.get()
    if not value:
        value = new_correlation_id()
        set_correlation_id(value)
    return value


def set_correlation_id(value: str) -> None:
    _correlation_id.set(value)
    logger.set_correlation_id(value)


def record(name: str, value: float = 1, unit: str = "Count", **dimensions: str) -> None:
    """Publish one business metric.

    Dimensions must be bounded (tier, initiator, source) - never user or
    appointment IDs.
    """
    metric_unit = getattr(MetricUnit, unit, MetricUnit.Count) if unit != "None" else MetricUnit.NoUnit
    if dimensions:
        with single_metric(name=name, unit=metric_unit, value=value, namespace=NAMESPACE) as metric:
            metric.add_dimension(name="Environment", value=ENVIRONMENT)
            for key, dimension_value in dimensions.items():
                metric.add_dimension(name=key, value=str(dimension_value))
        return
    metrics.add_metric(name=name, unit=metric_unit, value=value)


def instrument(handler: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a Lambda handler with logging context, tracing and metric flushing."""

    @functools.wraps(handler)
    def correlated(event: Any, context: Any) -> Any:
        set_correlation_id(extract_correlation_id(event))
        return handler(event, context)

    full = logger.inject_lambda_context(clear_state=True)(correlated)
    full = tracer.capture_lambda_handler(capture_response=False)(full)
    full = metrics.log_metrics(capture_cold_start_metric=True)(full)

    @functools.wraps(handler)
    def entry(event: Any, context: Any = None) -> Any:
        # Lambda always passes a context. Without one (unit tests, local
        # scripts) skip the Powertools wrappers but keep the correlation ID.
        if context is None:
            return correlated(event, context)
        return full(event, context)

    return entry


def _route_standard_logging() -> None:
    """Send every standard-library logger through the Powertools JSON handler.

    Handlers keep calling logging.getLogger(__name__); their records propagate
    to the root logger, which now formats them as JSON with the same keys
    (correlation_id, service, function_name, xray_trace_id). The Lambda
    runtime's own root handler is replaced so lines are not written twice.
    """
    root = logging.getLogger()
    root.handlers = [logger.registered_handler]
    root.setLevel(os.environ.get("POWERTOOLS_LOG_LEVEL", "INFO"))


_route_standard_logging()
