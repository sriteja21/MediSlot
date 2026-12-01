"""Business metrics in the ``medislot`` namespace (kept for existing callers).

New code can call ``shared.observability.record`` directly.
"""

from shared.observability import record


def emit_metric(name: str, value: float = 1, unit: str = "Count", **dimensions: str) -> None:
    record(name, value, unit, **dimensions)
