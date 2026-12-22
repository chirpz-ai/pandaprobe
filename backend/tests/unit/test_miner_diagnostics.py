"""Local operational evidence. Fixtures contain no judge or external dependencies."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.core.evals.decisions.schema import MetricVerdict
from app.core.miner.diagnostics import error_category
from app.core.miner.entities import assess_quality
from app.core.miner.evidence import project_evidence
from app.core.miner.grouping import observations
from app.core.miner.policy import Policy, Quality
from app.core.traces.entities import Span, Trace


def inspect_calls(*calls, reply="Your booking is confirmed.", excluded=()):
    """Give each tuple a separate source reference, without inventing a retry ID."""
    trace = Trace(
        trace_id=uuid4(),
        project_id=uuid4(),
        name="booking",
        status="COMPLETED",
        input="Book the hotel",
        output=reply,
        started_at=datetime.now(UTC),
    )
    for i, (name, args, outcome, *attrs) in enumerate(calls):
        data = dict(
            trace_id=trace.trace_id,
            span_id=uuid4(),
            name=name,
            kind="TOOL",
            status="OK",
            input=args,
            output=outcome,
            started_at=trace.started_at + timedelta(seconds=i),
            ended_at=trace.started_at + timedelta(seconds=i + 0.5),
        )
        if attrs:
            data.update(attrs[0])
        trace.spans.append(Span(**data))
    return project_evidence(
        [trace],
        "trace",
        Policy(cap=10, excluded_fields=excluded),
        model="gemini/gemini-decision-2",
        secret="s" * 32,
        trace_budget=20000,
    )


@pytest.mark.parametrize(
    ("result", "category"),
    [
        ({"status_code": 429}, "rate_limited"),
        ({"status": 504}, "timeout"),
        ({"code": "DEADLINE_EXCEEDED"}, "timeout"),
        ({"error": {"type": "INVALID_ARGUMENT", "message": "bad value"}}, "invalid_argument"),
        ({"error_code": "PERMISSION_DENIED"}, "access_denied"),
        ({"ok": False, "error": {"code": "OUT_OF_STOCK"}}, "inventory_rejected"),
        ({"code": "card_declined"}, "declined"),
        ({"error": "resource exhausted"}, "rate_limited"),
        ({"status": 503}, "service_unavailable"),
        ({"error": "unknown failure restricted-78523"}, "operation_error"),
    ],
)
def test_normalized_error_classes_preserve_only_a_safe_tag_and_its_evidence(result, category):
    ev = inspect_calls(("reserve", {"city": "Oslo"}, result))
    (diagnostic,) = ev.diagnostics
    assert diagnostic["category"] == category and diagnostic["success_claim"]
    source = next(ref for ref in ev.manifest if ref["handle"] == diagnostic["handle"])
    assert source["field"] == "output" and source["operation"] == "reserve"
    assert "restricted" not in str(diagnostic)


@pytest.mark.parametrize(
    ("result", "category"),
    [
        ({"code": "NOT_FOUND"}, "not_found"),
        ({"error_code": "INVALID_API_KEY"}, "authentication_failed"),
        ({"errorCode": "InvalidAPIKey"}, "authentication_failed"),
        ({"error": "invalid_grant", "error_description": "expired"}, "authentication_failed"),
        ({"error": {"code": "token-expired"}}, "authentication_failed"),
        ({"error": {"type": "authentication_error"}}, "authentication_failed"),
        ({"error": {"status": "PERMISSION_DENIED", "code": 400}}, "access_denied"),
        ({"error": {"code": "insufficient_quota"}, "statusCode": 429}, "quota_exceeded"),
        (
            {"error": {"code": "project_spend_limit_exceeded", "type": "rate_limit_error"}, "status": 429},
            "quota_exceeded",
        ),
        ({"error": {"code": "credit_balance_exhausted"}, "status": 429}, "quota_exceeded"),
        ({"error": {"code": "model_not_found", "type": "invalid_request_error"}}, "not_found"),
        ({"error": {"code": "server_is_overloaded"}}, "service_unavailable"),
        ({"error": {"type": "RateLimitError"}}, "rate_limited"),
        ({"error": {"type": "permission_error"}}, "access_denied"),
        ({"error": {"type": "billing_error"}}, "payment_required"),
        ({"error": {"type": "APIConnectionError"}}, "connection_error"),
        ({"error": {"type": "APITimeoutError"}}, "timeout"),
        ({"error": {"code": "card_declined", "decline_code": "insufficient_funds"}}, "insufficient_funds"),
        ({"error": {"code": "card_declined", "decline_code": "unknown_bank_code"}}, "declined"),
        ({"status": 200, "error": {"code": "sold-out"}}, "inventory_rejected"),
        ({"statusCode": 409}, "conflict"),
        ({"status_code": "404"}, "not_found"),
        ({"http_status": "HTTP 503"}, "service_unavailable"),
        ({"httpCode": "HTTP/1.1 502 Bad Gateway"}, "service_unavailable"),
        ({"http.status_code": 500}, "internal_error"),
        ({"http.response.status_code": 413}, "request_too_large"),
        ({"httpStatusCode": 400}, "invalid_request"),
        ({"status": "HTTP_504"}, "timeout"),
        ({"code": "HTTP_404"}, "not_found"),
        ({"status_code": 599}, "operation_error"),
        ({"code": 404, "success": False}, "not_found"),
        ({"status": "failed", "code": 404}, "not_found"),
        ({"type": "INVALID_ARGUMENT"}, "invalid_argument"),
        ({"type": "ERROR", "message": "invalid input"}, "invalid_argument"),
        ({"error": {"code": "context_length_exceeded"}}, "request_too_large"),
        ({"error": {"code": "ECONNREFUSED"}}, "connection_error"),
        ({"code": "ECONNRESET"}, "connection_error"),
        ({"error_code": "EAI_AGAIN"}, "dns_error"),
        ({"error_code": "ENOTFOUND"}, "dns_error"),
        ({"error": "ETIMEDOUT"}, "timeout"),
        ({"error": "ConnectionRefusedError: [Errno 61]"}, "connection_error"),
        ({"error": {"message": "SSL: certificate verify failed"}}, "tls_error"),
        ({"ok": False, "message": "Request failed: insufficient funds."}, "insufficient_funds"),
        ({"ok": False, "message": "The cache key was invalidated"}, "operation_error"),
        ({"error": "no match", "message": "Resource not found."}, "not_found"),
        ({"error": {"code": "UNKNOWN_PROVIDER_84792"}}, "operation_error"),
        ({"errorCode": "UNKNOWN_PROVIDER_84792"}, "operation_error"),
        ({"errorCode": "UNKNOWN_PROVIDER_84792", "errorMessage": "Deadline exceeded."}, "timeout"),
        ({"Error": {"Code": "ResourceNotFoundException"}}, "not_found"),
        ({"Error": {"Code": "ValidationException"}}, "invalid_argument"),
        ({"__type": "com.amazonaws.dynamodb.v20120810#ThrottlingException"}, "rate_limited"),
        ({"error": {"code": "ConditionalCheckFailedException"}}, "failed_precondition"),
        ('{"error":{"code":"INVALID_API_KEY"},"status_code":401}', "authentication_failed"),
        ({"grpc-status": "5"}, "not_found"),
        ({"rpc.grpc.status_code": 14}, "service_unavailable"),
        ({"code": "StatusCode.UNAVAILABLE"}, "service_unavailable"),
        ({"error": {"code": "grpc.StatusCode.PERMISSION_DENIED"}}, "access_denied"),
        ({"jsonrpc": "2.0", "error": {"code": -32602, "message": "Bad params"}}, "invalid_argument"),
        ({"jsonrpc": "2.0", "error": {"code": -32601}}, "unsupported_operation"),
        ({"jsonrpc": "2.0", "error": {"code": -32603}}, "internal_error"),
        ({"jsonrpc": "2.0", "error": {"code": -32700}}, "invalid_request"),
        ({"jsonrpc": "2.0", "error": {"code": -32600}}, "invalid_request"),
        ({"isError": True, "content": [{"type": "text", "text": "Connection refused"}]}, "connection_error"),
        ({"jsonrpc": "2.0", "result": {"isError": True}}, "operation_error"),
        ({"errors": [{"message": "No user", "extensions": {"code": "NOT_FOUND"}}]}, "not_found"),
        ({"data": None, "errors": [{"message": "Bad request"}]}, "invalid_request"),
    ],
)
def test_protocol_and_provider_errors_remain_local_and_reference_the_failed_tool(result, category):
    ev = inspect_calls(("reserve", {"room": 3}, result), reply="I could not complete the booking.")
    (symptom,) = ev.diagnostics
    assert symptom["category"] == category
    assert not symptom["success_claim"]
    assert "84792" not in str(symptom)
    source = next(ref for ref in ev.manifest if ref["handle"] == symptom["handle"])
    assert source["operation"] == "reserve" and source["field"] == "output"


@pytest.mark.parametrize(
    ("number", "name", "category"),
    [
        (0, "OK", None),
        (1, "CANCELLED", "cancelled"),
        (2, "UNKNOWN", "operation_error"),
        (3, "INVALID_ARGUMENT", "invalid_argument"),
        (4, "DEADLINE_EXCEEDED", "timeout"),
        (5, "NOT_FOUND", "not_found"),
        (6, "ALREADY_EXISTS", "conflict"),
        (7, "PERMISSION_DENIED", "access_denied"),
        (8, "RESOURCE_EXHAUSTED", "resource_exhausted"),
        (9, "FAILED_PRECONDITION", "failed_precondition"),
        (10, "ABORTED", "aborted"),
        (11, "OUT_OF_RANGE", "out_of_range"),
        (12, "UNIMPLEMENTED", "unsupported_operation"),
        (13, "INTERNAL", "internal_error"),
        (14, "UNAVAILABLE", "service_unavailable"),
        (15, "DATA_LOSS", "data_loss"),
        (16, "UNAUTHENTICATED", "access_denied"),
    ],
)
def test_grpc_numeric_and_named_statuses_agree_without_interpreting_ordinary_numbers(number, name, category):
    for val in (number, str(number), name):
        ev = inspect_calls(("fetch", {}, {"grpcStatusCode": val}))
        assert [d["category"] for d in ev.diagnostics] == ([category] if category else [])
    assert not inspect_calls(("fetch", {}, {"code": number, "status": 200})).diagnostics


@pytest.mark.parametrize(
    "result",
    [
        {"success": True, "message": "The description mentions an invalid argument"},
        {"status": 200, "content": "inventory unavailable"},
        {"status": "accepted", "error": None},
        {"code": "HTTP_201", "count": 504},
        {"status": "INVALID_BUT_EXPECTED_PREVIEW"},
        {"success": True, "status": "unavailable"},
        {"ok": True, "code": "NOT_FOUND"},
        {"status": "SUCCESS", "code": "NOT_FOUND"},
        {"success": True, "type": "error", "reason": "rejected"},
        {"type": "internal", "status": "unknown"},
        {"status": "cancelled", "booking_id": "604"},
        {"reason": "forbidden", "message": "Example of an access denied error"},
        {"code": "404", "count": 429},
        {"code": -32602},
        {"error_code": 0, "error": False, "ok": True},
        {"error_code": "NO_ERROR"},
        {"error_code": False, "errorMessage": "HTTP 404 Not Found"},
        {"error": "false", "ok": True},
        {"error": {}, "statusCode": "204"},
        {"status": True, "grpc_status": False, "errorCode": [], "type": {}},
        {"statusCode": "4040", "code": "HTTP_500_RECIPE"},
        {"http_status": "200", "message": "request invalid, user not found"},
        {"grpc_status": 0, "description": "rejected"},
        {"isError": False, "content": [{"type": "text", "text": "Rate limit exceeded"}]},
        {"data": {"rooms": []}, "errors": [{"message": "not found", "extensions": {"code": "NOT_FOUND"}}]},
        {"errors": [{"message": "an error from a previous run"}]},
        {"documents": [{"error": {"code": "INVALID_API_KEY"}}]},
        {"result": {"error": {"code": "NOT_FOUND"}}},
        "The documentation describes a timeout and connection error.",
        "HTTP/1.1 502 Bad Gateway",
        '{"message": "NOT_FOUND and connection refused"}',
        '{"error": "forbidden"',
    ],
)
def test_successful_content_does_not_create_local_error_labels(result):
    assert not inspect_calls(("lookup", {"id": 1}, result)).diagnostics


def test_explicit_span_error_and_failed_retry_with_same_inputs():
    a = ("fetch", {"id": 4}, None, {"status": "ERROR", "error": "ReadTimeout: while sending a request"})
    ev = inspect_calls(a)
    (diagnostic,) = ev.diagnostics
    assert diagnostic["category"] == "timeout" and diagnostic["success_claim"]
    assert next(ref for ref in ev.manifest if ref["handle"] == diagnostic["handle"])["field"] == "error"
    b = ("fetch", {"id": 4}, {"http_status": 404})
    assert [d["category"] for d in inspect_calls(a, b).diagnostics] == ["not_found"]
    # Retry recovery clears the error, but the three observed calls remain a diagnostic.
    recovered = inspect_calls(a, b, ("fetch", {"id": 4}, {"ok": True}))
    assert [d["category"] for d in recovered.diagnostics] == ["repeated_call"]


def test_diagnostic_text_is_bounded_and_specific_codes_beat_descriptions():
    span = Span(
        trace_id=uuid4(), span_id=uuid4(), name="lookup", kind="TOOL", started_at=datetime.now(UTC), status="ERROR"
    )
    assert error_category(span) == "operation_error"
    span.error = "e" * 2000 + " timed out"
    assert error_category(span) == "operation_error"
    span.output = {"error": {"code": "INVALID_API_KEY", "message": "deadline exceeded"}, "status": 400}
    assert error_category(span) == "authentication_failed"


def test_failed_span_can_return_a_plain_error_line_without_searching_unrelated_json_fields():
    def category(output):
        ev = inspect_calls(("fetch", {}, output, {"status": "ERROR"}))
        return ev.diagnostics[0]["category"]

    assert category("HTTP/1.1 503 Service Unavailable") == "service_unavailable"
    assert category("HTTP 409") == "conflict"
    assert category("ECONNRESET: peer hung up") == "connection_error"
    assert category('{"docs": "Details of a network timeout"}') == "operation_error"


def test_mcp_success_resolves_the_same_failed_invocation_without_an_explicit_span_status():
    def call(is_error):
        response = {"jsonrpc": "2.0", "result": {"isError": is_error}}
        return ("fetch", {"room": 4}, response, {"status": "UNSET"})

    assert inspect_calls(call(True)).diagnostics
    assert not inspect_calls(call(True), call(False)).diagnostics


def test_serialized_tool_results_obey_parameter_exclusions():
    result = '{"error":{"code":"INVALID_ARGUMENT","field":"check_in"}}'
    assert inspect_calls(("book", {}, result)).diagnostics[0]["parameter"] == "check_in"
    for field in ("check_in", "token"):
        observation = inspect_calls(("book", {}, result.replace("check_in", field)), excluded=("check_in",))
        assert not observation.diagnostics[0]["parameter"]


def test_local_contradiction_can_withhold_a_pass_without_creating_a_metric_failure():
    failure = ("book", {"room": "A"}, {"error_code": "INVALID_API_KEY"})
    ev = inspect_calls(failure)
    verdict = MetricVerdict(score=1, threshold=0.5, passed=True, compatibility_confidence=1, contributions=(1,))
    scores = {"task_completion": verdict}
    assert assess_quality({}, ev) == Quality.UNAVAILABLE
    assert assess_quality(scores, ev) == Quality.UNCERTAIN
    assert not observations(ev, scores, "booking", "prod")
    assert verdict.passed and verdict.score == 1
    recovered = inspect_calls(failure, ("book", {"room": "A"}, {"ok": True}))
    assert assess_quality(scores, recovered) == Quality.PASSED


def test_oversized_or_malformed_payloads_cannot_force_unbounded_error_extraction():
    span = Span(trace_id=uuid4(), span_id=uuid4(), name="lookup", kind="TOOL", started_at=datetime.now(UTC))
    for output in (
        {"status_code": 404, **{str(i): True for i in range(64)}},
        '{"error":"INVALID_API_KEY","padding":"' + "a" * 16_384 + '"}',
        '{"x":' * 1500 + '{"error":"timeout"}' + "}" * 1500,
    ):
        span.output = output
        assert error_category(span) is None


def test_independent_rejections_in_one_operation_survive_an_unrelated_success():
    def failure(field):
        return {"error": {"code": "invalid_argument", "field": field}}

    ev = inspect_calls(
        ("book", {"room": "A"}, failure("check_in")),
        ("book", {"room": "B"}, failure("check_out")),
        ("book", {"room": "C"}, {"success": True}),
    )
    assert {d["parameter"] for d in ev.diagnostics} == {"check_in", "check_out"}
    assert not any(d["success_claim"] for d in ev.diagnostics)
    assert all(d["later_success"] in {r["handle"] for r in ev.manifest} for d in ev.diagnostics)
    metric = MetricVerdict(score=0.1, threshold=0.5, passed=False, compatibility_confidence=1.0, contributions=(0.1,))
    issues = observations(ev, {"argument_correctness": metric}, "booking", "prod")
    assert len(issues) == 2 and len({sig.exact for sig, _, _ in issues}) == 2
    for sig, _, handles in issues:
        matching = next(d for d in ev.diagnostics if d["parameter"] == sig.parameter)
        assert matching["handle"] in handles and matching["later_success"] in handles


def test_retry_recovery_requires_same_parent_inputs_and_sequential_timing():
    a = ("book", {"room": "A"}, {"error": "inventory rejected"})
    b = ("book", {"room": "A"}, {"success": True})
    assert not inspect_calls(a, b).diagnostics
    assert inspect_calls(a, (*b, {"parent_span_id": uuid4()})).diagnostics
    assert inspect_calls((*a, {"ended_at": datetime.now(UTC) + timedelta(hours=1)}), b).diagnostics
    # The invocation identity must never conflate two redacted argument sets.
    ev = inspect_calls(("book", {"token": "a"}, a[2]), ("book", {"token": "b"}, b[2]))
    assert ev.diagnostics and not ev.diagnostics[0]["success_claim"]


def test_nested_parameter_excludes_values_and_sensitive_field_names():
    def name(value, excluded=()):
        return inspect_calls(
            ("book", {}, {"error": {"field": value, "code": "invalid_argument"}}), excluded=excluded
        ).diagnostics[0]["parameter"]

    assert name("check_in") == "check_in"
    for unsafe in ["token", "apiKey", "full name of someone", "user@example.org", "f6f77caed909123456789"]:
        assert name(unsafe) == ""
    assert name("check_in", ("check_in",)) == ""


def test_tool_repetition_uses_observed_arguments_and_multi_step_cycles():
    def call(n):
        return ("lookup", {"item": n}, {"ok": True})

    assert not inspect_calls(call(1), call(2), call(3)).diagnostics
    assert not inspect_calls(*[("lookup", None, "ok")] * 3).diagnostics
    (same,) = inspect_calls(*[call(1)] * 3).diagnostics
    assert same["category"] == "repeated_call" and same["handle"]
    pair = (call(1), ("reserve", {"item": 1}, {"ok": True}))
    (loop,) = inspect_calls(*(pair * 3)).diagnostics
    assert loop["category"] == "repeated_cycle" and loop["steps"] == 2
    assert len(loop["handles"]) == 6
    assert not inspect_calls(*(pair * 2)).diagnostics
