"""Local, bounded tool diagnostics. They never change a decision metric's formula."""

from __future__ import annotations

import json
import re
from typing import Any

from app.core.evals.metrics.system_one.metric import canonical
from app.core.miner.privacy import hidden_key, operation, tool_name
from app.core.traces.entities import Span
from app.registry.constants import SpanStatusCode

# These labels become part of issue signatures. Map only known identifiers to
# fixed categories, never a provider's arbitrary code, message or request ID.
_ALIASES = {
    "access_denied": (
        "unauthorized",
        "unauthenticated",
        "forbidden",
        "permission_denied",
        "permission_error",
        "unauthorized_operation",
        "denied",
        "insufficient_permissions",
        "insufficient_scope",
        "not_authorized",
        "eacces",
        "eperm",
    ),
    "authentication_failed": (
        "invalid_api_key",
        "api_key_invalid",
        "api_key_expired",
        "missing_api_key",
        "api_key_missing",
        "invalid_credentials",
        "bad_credentials",
        "invalid_token",
        "expired_token",
        "token_expired",
        "invalid_client",
        "invalid_grant",
        "authentication_error",
        "authentication_required",
    ),
    "timeout": (
        "deadline_exceeded",
        "gateway_timeout",
        "timed_out",
        "request_timeout",
        "request_timed_out",
        "api_timeout",
        "connect_timeout",
        "connection_timeout",
        "connection_timed_out",
        "read_timeout",
        "write_timeout",
        "pool_timeout",
        "etimedout",
    ),
    "connection_error": (
        "api_connection_error",
        "connection_failed",
        "connection_refused",
        "connection_reset",
        "connection_aborted",
        "connect_error",
        "network_error",
        "network_unreachable",
        "host_unreachable",
        "broken_pipe",
        "socket_hang_up",
        "econnrefused",
        "econnreset",
        "econnaborted",
        "enetunreach",
        "ehostunreach",
        "epipe",
    ),
    "dns_error": ("enotfound", "eai_again", "eai_noname", "dns_lookup_failed", "name_resolution_error"),
    "tls_error": ("ssl_error", "certificate_verify_failed", "tls_handshake_failed", "cert_has_expired"),
    "rate_limited": (
        "too_many_requests",
        "resource_exhausted",
        "rate_limit",
        "rate_limit_exceeded",
        "rate_limit_error",
        "request_limit_exceeded",
        "throttled",
        "throttling",
        "provisioned_throughput_exceeded",
        "slow_down",
    ),
    "quota_exceeded": (
        "insufficient_quota",
        "quota_exhausted",
        "quota_limit_exceeded",
        "billing_hard_limit_reached",
        "credit_balance_exhausted",
        "organization_spend_limit_exceeded",
        "project_spend_limit_exceeded",
        "api_key_spend_limit_exceeded",
        "organization_usage_limit_exceeded",
    ),
    "invalid_request": ("bad_request", "malformed_request", "invalid_json", "parse_error", "invalid_request_error"),
    "invalid_argument": (
        "invalid",
        "validation_error",
        "validation_exception",
        "validation_failed",
        "invalid_params",
        "invalid_parameter",
        "invalid_parameter_value",
        "invalid_input",
        "missing_parameter",
        "missing_required_parameter",
        "unprocessable_entity",
        "unprocessable_content",
        "bad_user_input",
        "schema_validation_error",
    ),
    "request_too_large": (
        "payload_too_large",
        "content_too_large",
        "request_entity_too_large",
        "context_length_exceeded",
    ),
    "resource_locked": ("locked_resource",),
    "failed_dependency": ("dependency_failed",),
    "insufficient_storage": ("disk_full", "enospc"),
    "unsupported_format": ("unsupported_media_type", "not_acceptable"),
    "not_found": (
        "resource_not_found",
        "model_not_found",
        "entity_not_found",
        "no_such_key",
        "no_such_bucket",
        "file_not_found",
        "enoent",
    ),
    "conflict": ("already_exists", "resource_conflict", "version_conflict", "duplicate_key", "idempotency_error"),
    "failed_precondition": ("precondition_failed", "precondition_required", "conditional_check_failed"),
    "unsupported_operation": ("method_not_allowed", "method_not_found", "not_implemented", "unimplemented"),
    "internal_error": ("internal_server_error", "server_error", "internal_failure"),
    "service_unavailable": (
        "unavailable",
        "bad_gateway",
        "temporarily_unavailable",
        "overloaded_error",
        "server_is_overloaded",
    ),
    "inventory_rejected": ("out_of_stock", "sold_out", "no_inventory", "insufficient_inventory"),
    "declined": ("card_declined", "payment_declined", "payment_failed", "generic_decline", "do_not_honor"),
    "insufficient_funds": ("insufficient_balance", "balance_insufficient", "insufficient_funds_in_account"),
    "payment_required": ("payment_method_required", "billing_error"),
    "cancelled": ("canceled", "request_cancelled", "request_canceled"),
    "operation_error": ("failed", "failure", "error"),
    "rejected": (),
    "out_of_range": (),
    "data_loss": (),
    "aborted": (),
}
_CODES = {name: category for category, aliases in _ALIASES.items() for name in (category, *aliases)}

# https://www.iana.org/assignments/http-status-codes
_HTTP = {
    400: "invalid_request",
    401: "access_denied",
    402: "payment_required",
    403: "access_denied",
    404: "not_found",
    405: "unsupported_operation",
    406: "unsupported_format",
    407: "access_denied",
    408: "timeout",
    409: "conflict",
    410: "not_found",
    411: "invalid_request",
    412: "failed_precondition",
    413: "request_too_large",
    414: "request_too_large",
    415: "unsupported_format",
    416: "out_of_range",
    422: "invalid_argument",
    423: "resource_locked",
    424: "failed_dependency",
    428: "failed_precondition",
    429: "rate_limited",
    431: "request_too_large",
    451: "access_denied",
    500: "internal_error",
    501: "unsupported_operation",
    502: "service_unavailable",
    503: "service_unavailable",
    504: "timeout",
    507: "insufficient_storage",
}
# https://grpc.io/docs/guides/status-codes/ — short numeric codes are
# meaningful only in a gRPC field. Explicit RESOURCE_EXHAUSTED can also
# indicate disk or memory pressure, so avoid inferring a rate limit.
_GRPC = {
    1: ("cancelled", "cancelled"),
    2: ("unknown", "operation_error"),
    3: ("invalid_argument", "invalid_argument"),
    4: ("deadline_exceeded", "timeout"),
    5: ("not_found", "not_found"),
    6: ("already_exists", "conflict"),
    7: ("permission_denied", "access_denied"),
    8: ("resource_exhausted", "resource_exhausted"),
    9: ("failed_precondition", "failed_precondition"),
    10: ("aborted", "aborted"),
    11: ("out_of_range", "out_of_range"),
    12: ("unimplemented", "unsupported_operation"),
    13: ("internal", "internal_error"),
    14: ("unavailable", "service_unavailable"),
    15: ("data_loss", "data_loss"),
    16: ("unauthenticated", "access_denied"),
}
_GRPC_TAGS = dict(_GRPC.values())

# https://www.jsonrpc.org/specification#error_object
_JSON_RPC = {
    -32700: "invalid_request",
    -32600: "invalid_request",
    -32601: "unsupported_operation",
    -32602: "invalid_argument",
    -32603: "internal_error",
}
# Only consult message text after establishing a failure. Prioritize specific
# symptoms over broad words such as "invalid" and "unavailable".
_PHRASES = (
    (
        "authentication_failed",
        (
            "invalid api key",
            "incorrect api key",
            "invalid credentials",
            "invalid token",
            "expired token",
            "token expired",
            "authentication failed",
        ),
    ),
    ("insufficient_funds", ("insufficient funds", "insufficient balance")),
    ("quota_exceeded", ("quota exceeded", "exceeded your current quota", "insufficient quota")),
    ("timeout", ("timeout", "timed out", "deadline exceeded", "etimedout")),
    ("dns_error", ("name resolution", "dns lookup failed", "enotfound", "eai again")),
    ("tls_error", ("certificate verify failed", "tls handshake failed", "ssl error")),
    (
        "connection_error",
        (
            "connection refused",
            "connection reset",
            "connection aborted",
            "network unreachable",
            "broken pipe",
            "econnrefused",
            "econnreset",
            "socket hang up",
        ),
    ),
    ("rate_limited", ("rate limit", "rate limited", "too many requests", "resource exhausted", "throttled")),
    ("access_denied", ("denied", "forbidden", "unauthorized", "unauthenticated")),
    ("inventory_rejected", ("out of stock", "sold out", "inventory rejected", "no inventory")),
    ("declined", ("declined",)),
    ("request_too_large", ("payload too large", "request too large", "context length exceeded")),
    ("invalid_request", ("bad request", "malformed request", "invalid json")),
    ("invalid_argument", ("invalid", "validation error", "missing required parameter")),
    ("not_found", ("not found", "does not exist")),
    ("conflict", ("already exists", "version conflict", "duplicate key")),
    ("internal_error", ("internal server error",)),
    ("rejected", ("rejected",)),
    ("service_unavailable", ("unavailable", "bad gateway")),
)
_SUCCESS = re.compile(r"\b(confirmed|booked|completed|succeeded|successfully|payment went through)\b", re.I)
_COUNTER = re.compile(
    r"\b(not|never|failed|unable|no|pending|if|cannot|unsuccessful|cancelled|canceled|rejected|declined)\b|n['’]t\b",
    re.I,
)
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_HTTP_CODE = re.compile(r"(?:http(?:/[0-9.]+)?[ _:-]+)?([45][0-9]{2})", re.I)
_HTTP_LINE = re.compile(r"http(?:/[0-9.]+)?[ :]+([45][0-9]{2})\b", re.I)
_GRPC_FIELDS = ("grpcstatus", "grpcstatuscode", "grpccode", "rpcgrpcstatuscode")
_STATUS_FIELDS = ("statuscode", "httpstatuscode", "httpstatus", "httpcode", "httpresponsestatuscode", "status")


def _fields(value: Any) -> dict:
    """Read just one protocol object, including tool results serialized as JSON."""
    if isinstance(value, str) and len(value) <= 16_384 and value.lstrip().startswith("{"):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return {}
    if not isinstance(value, dict) or len(value) > 64:
        return {}
    return {
        key.lower().replace("_", "").replace("-", "").replace(".", ""): field
        for key, field in value.items()
        if isinstance(key, str) and len(key) <= 64
    }


def _symbol(value: Any, *, grpc: bool = False) -> str | None:
    """Match complete machine codes, including SDK exceptions and gRPC enum strings."""
    if isinstance(value, str):
        if len(value) > 128:
            return None
        value = value.strip()
        if grpc and re.fullmatch(r"[0-9]{1,2}", value):
            value = int(value)
    if grpc and type(value) is int:
        status = _GRPC.get(value)
        return status[1] if status else None
    if not isinstance(value, str):
        return None
    # gRPC Python renders e.g. StatusCode.UNAVAILABLE. AWS may qualify
    # exception names as com.amazonaws.service#ResourceNotFoundException.
    if value.lower().startswith(("statuscode.", "grpc.statuscode.")):
        grpc = True
        value = value.rsplit(".", 1)[-1]
    if value.startswith("com.amazonaws."):
        value = value.rsplit("#", 1)[-1]
    key = re.sub(r"[ -]+", "_", _CAMEL.sub("_", value)).lower()
    if grpc:
        return _GRPC_TAGS.get(key)
    return _CODES.get(key) or _CODES.get(key.removesuffix("_exception").removesuffix("_error"))


def _http(value: Any) -> int | None:
    if type(value) is int and 400 <= value <= 599:
        return value
    if isinstance(value, str) and len(value) <= 64:
        value = value.strip()
        if match := _HTTP_CODE.fullmatch(value) or _HTTP_LINE.match(value):
            return int(match[1])
    return None


def _message_category(*messages: Any) -> str:
    """Only search bounded error fields. Do not match 'invalid' inside 'invalidated'."""
    for message in messages:
        if not isinstance(message, str) or not message:
            continue
        text = message[:1024].strip()
        if (match := _HTTP_LINE.match(text)) and (tag := _HTTP.get(int(match[1]))):
            return tag
        category = _symbol(text.split(":", 1)[0])
        if category and category != "operation_error":
            return category
        words = " " + re.sub("[^a-z0-9]+", " ", text.lower()) + " "
        for category, phrases in _PHRASES:
            if any(" " + phrase + " " in words for phrase in phrases):
                return category
    return "operation_error"


def _graphql_error(out: dict) -> dict:
    """Keep a partial data response and arbitrary lists of previous errors out of the failure path."""
    errors = out.get("errors")
    if not isinstance(errors, list) or not errors or out.get("data") is not None:
        return {}
    first = _fields(errors[0])
    extensions = _fields(first.get("extensions"))
    if first.get("message") and ("data" in out or "code" in extensions):
        return {**first, **extensions}
    return {}


def _tool_result(output: Any) -> dict:
    """An MCP execution error can be inside a successful JSON-RPC result."""
    out = _fields(output)
    if out.get("jsonrpc") == "2.0" and not out.get("error"):
        result = _fields(out.get("result"))
        if type(result.get("iserror")) is bool:
            return result
    return out


def _success(out: dict) -> bool:
    status = out.get("status")
    return (
        out.get("success") is True
        or out.get("ok") is True
        or out.get("iserror") is False
        or (isinstance(status, str) and status.strip().lower() in {"success", "succeeded", "ok"})
    )


def _declared_error(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower().replace("_", " ") not in {
            "",
            "0",
            "false",
            "none",
            "null",
            "ok",
            "no error",
            "success",
        }
    return bool(value)


def error_category(span: Span) -> str | None:
    """Classify declared failures without searching arbitrary tool or assistant content."""
    out = _tool_result(span.output)
    succeeded = _success(out)
    error = out.get("error")
    detail = _fields(error)
    if not error and not succeeded:
        detail = _graphql_error(out)
    error_code = out.get("errorcode")
    failed = (
        span.status == SpanStatusCode.ERROR
        or bool(span.error)
        or _declared_error(error)
        or bool(detail)
        or out.get("success") is False
        or out.get("ok") is False
        or out.get("iserror") is True
        or (not succeeded and type(error_code) in (str, int) and _declared_error(error_code))
    )

    # A named rejection is more specific than its HTTP transport. A bare
    # number in 'code' is ambiguous until another field establishes failure.
    http = None
    numeric_code = None
    for obj in (detail, out):
        if not obj:
            continue
        if obj is detail and out.get("jsonrpc") == "2.0" and type(obj.get("code")) is int:
            if obj["code"] in _JSON_RPC:
                return _JSON_RPC[obj["code"]]
        for field in _GRPC_FIELDS:
            if field in obj and (tag := _symbol(obj[field], grpc=True)):
                return tag
        for field in (*_STATUS_FIELDS, "errorcode", "code"):
            if field not in obj or not (status := _http(obj[field])):
                continue
            if field == "code" and not str(obj[field]).strip().lower().startswith("http"):
                numeric_code = numeric_code or status
            else:
                http = http or status
                failed = True
        if obj is out and succeeded and not failed:
            continue
        for field in ("declinecode", "errorcode", "code", *_STATUS_FIELDS, "type", "reason"):
            if field not in obj or (field == "reason" and not failed):
                continue
            tag = _symbol(obj[field])
            if tag == "operation_error":
                failed = True
            elif tag:
                # A lookup can successfully return an already cancelled order.
                if field == "status" and tag in {"cancelled", "aborted"} and not failed:
                    continue
                return tag

    if not failed:
        return None
    if isinstance(error, str) and (tag := _symbol(error)) and tag != "operation_error":
        return tag
    if (status := http or numeric_code) in _HTTP:
        return _HTTP[status]
    content = out.get("content")
    tool_error = None
    if out.get("iserror") is True and isinstance(content, list) and content:
        block = _fields(content[0])
        if block.get("type") == "text":
            tool_error = block.get("text")
    elif span.status == SpanStatusCode.ERROR and isinstance(span.output, str):
        # A failed tool may return a single error line. Never search serialized
        # payloads for incidental mentions of an error in another field.
        if not span.output.lstrip().startswith(("{", "[")):
            tool_error = span.output
    return _message_category(
        span.error,
        detail.get("message"),
        error if not detail else None,
        out.get("errordescription"),
        out.get("errormessage"),
        out.get("message"),
        tool_error,
    )


def _parameter(result: Any, excluded: frozenset[str]) -> str:
    """Use only a sanitized field identifier from a structured rejection."""
    out = _tool_result(result)
    for obj in (_fields(out.get("error")), out):
        for key in ("parameter", "param", "field"):
            name = obj.get(key)
            if isinstance(name, str) and tool_name(name) and not hidden_key(name, excluded):
                return operation(name)
    return ""


class ToolHistory:
    """Transient per-trace evidence, bounded by the extractor's span limit.

    Invocation identity stays in memory. Only safe operation labels, categories
    and references to the original spans leave this collector.
    """

    def __init__(self) -> None:
        self._actions: list[tuple | None] = []
        self._handles: list[str] = []
        self._names: list[str] = []
        self._failures: dict[tuple, tuple[Span, dict]] = {}
        self._successes: dict[str, str] = {}

    def add(self, span: Span, op: str, result: Any, handle: str, excluded: frozenset[str]) -> None:
        """Resolve a retry only with evidence for the same call under the same parent."""
        # Two redacted inputs that look identical might represent different
        # orders. This comparison never serializes the original arguments to
        # storage, a log, or a provider. Missing input cannot prove a retry.
        key = (span.parent_span_id, span.name, canonical(span.input) if span.input is not None else span.span_id)
        self._actions.append(key if span.input is not None else None)
        self._handles.append(handle)
        self._names.append(op)
        category = error_category(span)
        if category:
            self._failures[key] = (
                span,
                {
                    "category": category,
                    "operation": op,
                    "handle": handle,
                    "parameter": _parameter(result, excluded),
                },
            )
            self._successes.pop(span.name, None)
            return
        if not ((span.status == SpanStatusCode.OK and result is not None) or _success(_tool_result(result))):
            return
        self._successes[span.name] = handle
        if key in self._failures:
            prior, _ = self._failures[key]
            if prior.started_at < span.started_at and (not prior.ended_at or prior.ended_at <= span.started_at):
                self._failures.pop(key)

    def diagnostics(self, reply: str) -> list[dict]:
        """Expose unresolved rejections and one short observed repetition, without inferring intent."""
        positive = bool(_SUCCESS.search(reply) and not _COUNTER.search(reply) and not reply.endswith("?"))
        issues = []
        for span, failure in self._failures.values():
            later = self._successes.get(span.name)
            issue = {**failure, "success_claim": positive and not later}
            if later:
                # Do not attach a final confirmation to a different booking.
                issue["later_success"] = later
            issues.append(issue)
        for steps in range(1, 5):
            for start in range(len(self._actions) - steps * 3 + 1):
                seq = self._actions[start : start + steps]
                end = start + steps * 3
                if None not in seq and self._actions[start:end] == seq * 3:
                    issues.append(
                        {
                            "category": "repeated_call" if steps == 1 else "repeated_cycle",
                            "operation": self._names[start],
                            "handle": self._handles[start],
                            "handles": self._handles[start:end],
                            "steps": steps,
                        }
                    )
                    return issues
        return issues
