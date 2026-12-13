"""Log-line parsing and error-signature fingerprinting.

Supported formats (auto-detected per line):

1. JSON lines   {"ts": "...", "service": "payments", "level": "ERROR", "msg": "...", "latency_ms": 12}
2. ISO text     2026-12-13T18:55:01Z ERROR [payments] Timeout after 3012ms latency=3012ms
3. Python style 2026-12-13 18:55:01,123 - payments - ERROR - Timeout after 3012ms

For text lines, response time is read from a ``key=value`` token such as
``response_time_ms=120``, ``latency=120ms``, ``duration=120ms`` or ``rt=120``.
"""

import hashlib
import json
import re
from collections.abc import Iterable

from pydantic import ValidationError

from app.schemas import LogEntryIn

MAX_RAW_LENGTH = 4000

ISO_TEXT = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\s+"
    r"(?P<level>[A-Za-z]+)\s+\[(?P<service>[^\]]+)\]\s+(?P<msg>.+)$"
)
PY_LOGGING = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:[.,]\d+)?)\s+-\s+(?P<service>\S+)\s+-\s+"
    r"(?P<level>[A-Za-z]+)\s+-\s+(?P<msg>.+)$"
)
LATENCY = re.compile(
    r"\b(?:response_time_ms|response_time|latency_ms|latency|duration_ms|duration|rt)\s*[=:]\s*"
    r"(?P<v>\d+(?:\.\d+)?)\s*(?:ms)?\b",
    re.IGNORECASE,
)

JSON_KEYS = {
    "timestamp": ("timestamp", "ts", "time", "@timestamp", "datetime"),
    "service": ("service", "app", "svc", "component", "logger"),
    "level": ("level", "severity", "lvl", "log_level"),
    "message": ("message", "msg", "text", "log"),
    "response_time_ms": ("response_time_ms", "latency_ms", "duration_ms", "rt_ms", "response_time", "latency"),
}

FORMAT_HINT = (
    "unrecognized format; expected a JSON object, "
    "'<ISO-timestamp> <LEVEL> [service] message' or "
    "'<YYYY-MM-DD HH:MM:SS,ms> - service - LEVEL - message'"
)

# Order matters: specific shapes are masked before the generic number rule.
_MASKS = [
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<UUID>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"), "<IP>"),
    (re.compile(r"\b0x[0-9a-fA-F]+\b"), "<HEX>"),
    (re.compile(r"\b(?=[0-9a-fA-F]*[a-fA-F])(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{12,}\b"), "<HEX>"),
    (re.compile(r"\d+(?:\.\d+)?"), "<NUM>"),
]
_SPACES = re.compile(r"\s+")


class ParseError(ValueError):
    """A line could not be turned into a valid log entry."""


def make_template(message: str) -> str:
    """Mask the variable parts of a message so similar errors share one template."""
    t = message
    for pattern, token in _MASKS:
        t = pattern.sub(token, t)
    return _SPACES.sub(" ", t).strip()[:512]


def fingerprint(template: str) -> str:
    return hashlib.sha1(template.encode("utf-8")).hexdigest()[:16]


def extract_latency(message: str) -> float | None:
    m = LATENCY.search(message)
    return float(m.group("v")) if m else None


def _format_validation_error(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors():
        field = ".".join(str(p) for p in err.get("loc", ())) or "entry"
        parts.append(f"{field}: {err.get('msg', '').removeprefix('Value error, ')}")
    return "; ".join(parts)


def _from_json(line: str) -> dict:
    try:
        obj = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ParseError(f"invalid JSON: {exc.msg} at column {exc.colno}") from None
    if not isinstance(obj, dict):
        raise ParseError("JSON line must be an object")
    data = {}
    for field, keys in JSON_KEYS.items():
        for key in keys:
            if key in obj and obj[key] is not None:
                data[field] = obj[key]
                break
    missing = [f for f in ("service", "level", "message") if f not in data]
    if missing:
        raise ParseError(f"missing required field(s): {', '.join(missing)}")
    if "response_time_ms" not in data and isinstance(data["message"], str):
        data["response_time_ms"] = extract_latency(data["message"])
    return data


def _from_text(line: str) -> dict:
    m = ISO_TEXT.match(line) or PY_LOGGING.match(line)
    if not m:
        raise ParseError(FORMAT_HINT)
    msg = m.group("msg").strip()
    return {
        "timestamp": m.group("ts").replace(",", "."),
        "service": m.group("service"),
        "level": m.group("level"),
        "message": msg,
        "response_time_ms": extract_latency(msg),
    }


def parse_line(line: str) -> LogEntryIn:
    """Parse one raw line. Raises ParseError with a human-readable reason."""
    stripped = line.strip()
    if not stripped:
        raise ParseError("empty line")
    data = _from_json(stripped) if stripped.startswith("{") else _from_text(stripped)
    try:
        return LogEntryIn.model_validate(data)
    except ValidationError as exc:
        raise ParseError(_format_validation_error(exc)) from None


def parse_lines(lines: Iterable[str], start: int = 1) -> tuple[list[tuple[LogEntryIn, str]], list[dict]]:
    """Parse many lines. Blank lines are skipped silently.

    Returns ``(parsed, errors)`` where ``parsed`` holds ``(entry, raw_line)`` pairs and
    ``errors`` holds ``{"line", "reason", "raw"}`` dicts.
    """
    parsed: list[tuple[LogEntryIn, str]] = []
    errors: list[dict] = []
    for i, line in enumerate(lines, start=start):
        if not line.strip():
            continue
        try:
            parsed.append((parse_line(line), line.strip()[:MAX_RAW_LENGTH]))
        except ParseError as exc:
            errors.append({"line": i, "reason": str(exc), "raw": line.strip()[:200]})
    return parsed, errors
