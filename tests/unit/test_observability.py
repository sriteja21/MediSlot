"""Correlation IDs and metric format (observability design doc sections 2 and 6)."""

import contextlib
import io
import json

from shared import observability as obs


class _Context:
    function_name = "MediSlot-Test-dev"
    memory_limit_in_mb = 128
    invoked_function_arn = "arn:aws:lambda:ap-south-1:123456789012:function:MediSlot-Test-dev"
    aws_request_id = "request-1"


def test_correlation_id_from_api_header_any_case():
    assert obs.extract_correlation_id({"headers": {"X-Correlation-Id": "req-abc12345"}}) == "req-abc12345"


def test_correlation_id_from_sqs_body():
    event = {"Records": [{"body": json.dumps({"user_id": "u", "correlation_id": "req-fromsqs1"})}]}
    assert obs.extract_correlation_id(event) == "req-fromsqs1"


def test_correlation_id_from_eventbridge_detail_via_sqs():
    event = {"Records": [{"body": json.dumps({"detail": {"correlation_id": "req-fromevent1"}})}]}
    assert obs.extract_correlation_id(event) == "req-fromevent1"


def test_correlation_id_ignores_non_object_eventbridge_detail():
    generated = obs.extract_correlation_id({"detail": "scheduled event"})
    assert generated.startswith("req-")


def test_correlation_id_ignores_non_object_detail_in_sqs_body():
    event = {"Records": [{"body": json.dumps({"detail": "scheduled event"})}]}
    generated = obs.extract_correlation_id(event)
    assert generated.startswith("req-")


def test_correlation_id_from_step_functions_input():
    assert obs.extract_correlation_id({"action": "validate", "input": {"correlation_id": "req-fromsfn01"}}) == "req-fromsfn01"


def test_malformed_correlation_id_is_replaced():
    generated = obs.extract_correlation_id({"headers": {"x-correlation-id": "bad id; drop table"}})
    assert generated.startswith("req-") and "drop" not in generated


def test_instrumented_handler_keeps_id_and_emits_medislot_metrics():
    @obs.instrument
    def handler(event, context):
        obs.record("LoginSuccesses")
        obs.record("CancellationsByTier", Tier="FULL_REFUND", Initiator="patient")
        return obs.current_correlation_id()

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = handler({"headers": {"x-correlation-id": "req-keepme123"}}, _Context())
    assert result == "req-keepme123"

    blobs = [json.loads(line) for line in out.getvalue().splitlines() if '"_aws"' in line]
    by_metric = {}
    for blob in blobs:
        directive = blob["_aws"]["CloudWatchMetrics"][0]
        for metric in directive["Metrics"]:
            by_metric[metric["Name"]] = (directive["Namespace"], directive["Dimensions"][0])
    assert by_metric["LoginSuccesses"] == ("medislot", ["Environment"])
    namespace, dims = by_metric["CancellationsByTier"]
    assert namespace == "medislot" and set(dims) == {"Environment", "Tier", "Initiator"}


def test_handler_without_lambda_context_still_correlates():
    @obs.instrument
    def handler(event, context):
        return obs.current_correlation_id()

    assert handler({"input": {"correlation_id": "req-local0001"}}, None) == "req-local0001"
