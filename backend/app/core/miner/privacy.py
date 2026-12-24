"""Bounded sanitization of selected Miner evidence, before forming any model input."""

from __future__ import annotations

import json
import math
import re
from typing import Any, Literal

from app.core.evals.metrics.system_one.metric import canonical
from app.core.evals.metrics.utils import message_text

# Values never enter the manifest. Keep key and content rules separate so
# encountering a token in a tool result does not suppress every other field.
_HIDDEN = re.compile(
    r"(?:^|_)(?:password|passphrase|passcode|secret|token|ssn|credit_card|card_number|cvv|api_?key|private_?key|"
    r"authorization|cookie|auth|credential|reasoning|thinking|analysis|thought|scratchpad|chain_of_thought|"
    r"embedding|vector|metadata|token_usage|history|messages|header|internal|system_prompt|tool_call|inline_data|file_data|thought_signature|"
    r"raw_response|additional_kwargs|user_id|session_id|trace_id|span_id|attachment|image|image_url|binary)s?(?:_|$)",
    re.I,
)
SECRET = re.compile(
    r"""(?:\b(?:proxy-authorization|authorization|set-cookie|cookie)\s*[:=][^\r\n]*"""
    r"""|(?:bearer|basic)\s+\S+"""
    r"""|(?:password|passphrase|passcode|secret|api[_-]?key|token|authorization|cookie|credential|signature)"""
    r"""["']?\s*[=:]\s*(?:"[^"\r\n]*(?:"|$)|'[^'\r\n]*(?:'|$)|[^\s,;]+)"""
    r"""|(?:sk[-_]|AIza|gh[pousr]_|github_pat_|xox[baprs]-|eyJ|AKIA|ASIA)[\w./+-]{8,}"""
    r"""|(?<![\w.+-])[\w.+-]+@[\w.-]+\.\w+"""
    r"""|data:[^,\s]{0,128};base64,[a-z0-9+/=]+"""
    r"""|\b(?:\d[ -]?){13,19}\b|\b\d{3}-\d{2}-\d{4}\b"""
    r"""|\b[a-z][a-z0-9+.-]{0,31}://(?:[^\s/@"'<>]+@|[^\s"'<>?#]*[?#])[^\s"'<>]*)""",
    re.I,
)
_PEM = re.compile(r"-----BEGIN [^-]{0,64}PRIVATE KEY-----.*?(?:-----END [^-]{0,64}PRIVATE KEY-----|$)", re.I | re.S)
_PRIVATE_TAG = re.compile(r"<(/?)(think|thinking|reasoning|analysis|scratchpad|thought)\b[^<>]*(?:>|$)", re.I)
_JSON_OBJECT = re.compile(r"""^\s*(?:\[\s*)*\{\s*["']""")
# These are provider envelopes, never the end user's visible question or
# response. Select catalogs and tool/retrieval evidence only via their own
# explicit typed paths. In particular do not resend duplicate raw histories.
_ENVELOPE_KEYS = frozenset(
    {
        "system",
        "systeminstruction",
        "systeminstructions",
        "developer",
        "developerprompt",
        "developerinstruction",
        "developerinstructions",
        "tool",
        "tools",
        "tooldefinitions",
        "toolscalled",
        "availabletools",
        "expectedtools",
        "toolchoice",
        "functions",
        "functioncalls",
        "functiondefinitions",
        "retrievalcontext",
        "retrievedcontext",
        "retrieveddocuments",
        "documentchunks",
        "searchresults",
        "toolresponses",
        "tooloutputs",
    }
)
RETRIEVAL_FIELDS = frozenset({"documents", "chunks", "context", "sources", "passages", "retrieval", "grounding"})
_PRIVATE_BLOCKS = {
    "thinking",
    "reasoning",
    "reasoningcontent",
    "reasoningtext",
    "thinkingtext",
    "chainofthought",
    "chainofthoughttext",
    "analysistext",
    "redactedthinking",
    "analysis",
    "thought",
    "scratchpad",
    "image",
    "imageurl",
    "file",
    "filedata",
    "inputfile",
    "inlinedata",
    "inputimage",
    "audio",
    "inputaudio",
    "toolresult",
    "tooluse",
    "toolcall",
    "functioncall",
    "functioncalloutput",
    "functionresponse",
    "executablecode",
    "codeexecutionresult",
}
SAFE_CODE = re.compile(r"[a-zA-Z][a-zA-Z0-9._/-]{0,63}$")


def field_name(key: str) -> str:
    """Match project exclusions across common casing and separator variants."""
    # A projection can reorder arrays. Exclude a matching field across
    # the array instead of accidentally revealing a sibling at another index.
    without_indices = re.sub(r"\[\s*\d+\s*\]|\.\d+(?=\.|$)", "", key.casefold())
    return re.sub(r"[^\w]|_", "", without_indices)


def excluded_path(excluded: frozenset[str], *parts: str) -> bool:
    """Check a normalized path and each of its suffixes, including the leaf name."""
    return bool(excluded) and any("".join(parts[i:]) in excluded for i in range(len(parts)))


def hidden_key(key: str, excluded: frozenset[str] = frozenset(), path: tuple[str, ...] = ()) -> bool:
    """Match exclusions against names and qualified paths in structured values."""
    if len(key) >= 100 or SECRET.search(key):
        return True
    label = field_name(key)
    if label in _ENVELOPE_KEYS:
        return True
    if excluded:
        if excluded_path(excluded, *path, label):
            return True
        # Flattened attributes such as order.billing.reference can be mixed
        # with ordinary nested objects and bracketed array indices.
        if any(char in key for char in ".[/"):
            parts = tuple(filter(None, (field_name(p) for p in re.split(r"[./\[\]]", key) if not p.isdigit())))
            if parts and excluded_path(excluded, *path, *parts):
                return True
    snake = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", key)
    return bool(_HIDDEN.search(re.sub(r"[^a-zA-Z0-9]+", "_", snake)))


def _redact(text: str) -> str:
    """Strip private blocks even on incomplete streamed responses."""
    text = _PEM.sub("[redacted]", text)
    if "<" in text:
        # A single non-greedy substitution stops at the first nested
        # closing tag and leaks the remainder of the outer private block.
        # Drop the prefix of a partial response with an orphan closing tag.
        visible_parts: list[str] = []
        stack: list[str] = []
        offset = 0
        for marker in _PRIVATE_TAG.finditer(text):
            close, tag = marker.groups()
            if close:
                if not stack:
                    visible_parts.clear()
                elif stack[-1] == tag.lower():
                    stack.pop()
                else:
                    break  # Malformed nesting. Discard the rest.
            else:
                if not stack:
                    visible_parts.append(text[offset : marker.start()])
                stack.append(tag.lower())
            offset = marker.end()
        if not stack:
            visible_parts.append(text[offset:])
        text = "".join(visible_parts)
    return SECRET.sub("[redacted]", text).strip()


def private_block(value: dict, excluded: frozenset[str], path: tuple[str, ...]) -> bool:
    """Check the full envelope before selecting fields or stripping private keys."""
    # A private marker could appear after the bounded projection. Do not
    # silently truncate the header, even for a nested retrieval document.
    if len(value) > 64:
        return True
    for key, field in value.items():
        label = field_name(key)
        if label in (
            "toolcallid",
            "tooluseid",
            "toolresult",
            "functionresponse",
            "functioncall",
            "inlinedata",
            "filedata",
            "executablecode",
            "codeexecutionresult",
        ):
            return True
        if label in ("thought", "isthought") and field is not None:
            if field is not False and field != 0 and not (isinstance(field, str) and field.strip().lower() == "false"):
                return True
        if not isinstance(field, str):
            continue
        if label in ("role", "channel", "type"):
            marker = field_name(field)
            if marker in _PRIVATE_BLOCKS or marker in ("system", "developer", "tool", "function", "internal"):
                return True
        if label in ("key", "name", "field") and hidden_key(field, excluded, path):
            return True
    return False


def clean(
    value: Any,
    depth: int = 0,
    *,
    excluded: frozenset[str] = frozenset(),
    path: tuple[str, ...] = (),
) -> Any:
    """Apply the same policy inside arrays, named parameters and serialized JSON."""
    if depth > 6:
        return None
    if isinstance(value, str):
        if value.strip().casefold() == "[redacted]":
            return None
        if value.lstrip().startswith(("{", "[")):
            try:
                decoded = json.loads(value, parse_constant=lambda _: None)
            except (ValueError, RecursionError):
                # No field policy can be safely applied to malformed JSON.
                if excluded or _JSON_OBJECT.match(value):
                    return None
            else:
                if isinstance(decoded, (dict, list)):
                    result = clean(decoded, depth + 1, excluded=excluded, path=path)
                    return canonical(result) if meaningful(result) else None
        return _redact(value)
    if isinstance(value, dict):
        if private_block(value, excluded, path):
            return None
        return {
            k: clean(v, depth + 1, excluded=excluded, path=(*path, field_name(k)) if excluded else ())
            for k, v in value.items()
            if not hidden_key(k, excluded, path)
        }
    if isinstance(value, list):
        if len(value) > 64 or (len(value) > 10 and all(isinstance(n, (float, int)) for n in value)):
            return None
        return [clean(v, depth + 1, excluded=excluded, path=path) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def meaningful(value: Any) -> bool:
    """Reject a structure whose only observable content is redaction placeholders."""
    if isinstance(value, dict):
        return any(meaningful(v) for v in value.values())
    if isinstance(value, list):
        return any(meaningful(v) for v in value)
    if isinstance(value, str):
        return value.replace("[redacted]", "").strip() not in ("", "{}", "[]", "null")
    return value is not None


def _message_source(payload: Any, root: str) -> tuple[list, tuple[str, ...]] | None:
    """Recognize a conversation without inventing a path for a raw role or list."""
    if isinstance(payload, list) and any(isinstance(m, dict) and "role" in m for m in payload):
        return payload, (root,)
    if isinstance(payload, dict):
        if "role" in payload:
            return [payload], (root,)
        for key in ("messages", "contents", root):
            messages = payload.get(key)
            if isinstance(messages, list) and (
                key != root or any(isinstance(m, dict) and "role" in m for m in messages)
            ):
                return messages, (root, key)
    return None


def _normalized_message(message: dict, role: Literal["user", "assistant"]) -> dict:
    """Map supported Gemini and Responses text parts only after source-path redaction."""
    content = message.get("content", message.get("parts"))
    if isinstance(content, list):
        content = [
            {"type": "text", "text": part.get("text")}
            if isinstance(part, dict) and part.get("type") in ("input_text", "output_text")
            else part
            for part in content
        ]
    return {"role": role, "content": content, "refusal": message.get("refusal")}


def visible(payload: Any, role: Literal["user", "assistant"], excluded: frozenset[str]) -> tuple[str, bool]:
    """Read the newest visible text and retain whether its source was sanitized."""
    root = "input" if role == "user" else "output"
    if root in excluded:
        return "", True
    if isinstance(payload, str) and payload.lstrip().startswith(("{", "[")):
        try:
            payload = json.loads(payload, parse_constant=lambda _: None)
        except (ValueError, RecursionError):
            if excluded or _JSON_OBJECT.match(payload):
                return "", True
    conversation = _message_source(payload, root)
    if conversation is not None:
        messages, path = conversation
        if isinstance(payload, dict) and private_block(payload, excluded, (root,)):
            return "", True
        if len(path) == 1 and excluded:
            # Older policies qualified direct lists under the "messages"
            # alias. Continue honoring both spellings for those inputs.
            if "messages" in excluded or root + "messages" in excluded:
                return "", True
            excluded |= frozenset(
                key.removeprefix(prefix)
                for prefix in ("messages", root + "messages")
                for key in excluded
                if key.startswith(prefix)
            )
        if excluded_path(excluded, *path) or excluded_path(excluded, *path, "role"):
            return "", True
        # Select the current obligation before cleaning it. Removing private
        # content must never cause a previous task to be judged in its place.
        roles = ("user", "human") if role == "user" else ("assistant", "ai", "model")
        for item in reversed(messages[-32:]):
            if not isinstance(item, dict):
                continue
            if item.get("role") in roles:
                break
            if role == "assistant" and item.get("role") in ("user", "human"):
                return "", False
        else:
            return "", False
        message = clean(item, excluded=excluded, path=path)
        redacted = message != item
        if not message:
            return "", redacted
        message = _normalized_message(message, role)
        if not (meaningful(message["content"]) or meaningful(message["refusal"])):
            return "", redacted
        source = {"messages": [message]}
    else:
        source = clean(payload, excluded=excluded, path=(root,))
        redacted = source != payload
    if not meaningful(source):
        return "", redacted
    text = message_text(source, role)
    if not meaningful(text):
        # A nonempty part in an unsupported format is missing evidence.
        # It must not turn an assistant response into an unanswered turn.
        return "", True
    return text, redacted


def tool_name(name: str) -> str | None:
    """Preserve function-name case and versions for exact matches, never free text or identifiers."""
    if not SAFE_CODE.fullmatch(name) or SECRET.search(name) or re.search(r"[0-9a-fA-F]{12,}|\d{7,}", name):
        return None
    return name


def operation(name: str) -> str:
    """Remove volatile identifiers and reject free text in structural labels."""
    if not SAFE_CODE.fullmatch(name) or SECRET.search(name):
        return "operation"
    return re.sub(r"[0-9a-f]{8,}|\d+", "#", name.lower())
