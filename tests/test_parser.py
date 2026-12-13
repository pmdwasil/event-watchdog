from datetime import datetime

import pytest

from app.services.parser import ParseError, extract_latency, fingerprint, make_template, parse_line, parse_lines


def test_parse_json_line_with_aliases():
    e = parse_line('{"ts": "2026-12-13T19:00:05Z", "app": "Payments", "severity": "warning", "msg": "slow", "latency_ms": 840}')
    assert e.service == "payments"
    assert e.level == "WARN"
    assert e.message == "slow"
    assert e.response_time_ms == 840
    assert e.timestamp == datetime(2026, 12, 13, 19, 0, 5)  # stored as naive UTC


def test_parse_json_converts_timezone_to_utc():
    e = parse_line('{"timestamp": "2026-12-13T19:00:00+05:30", "service": "auth", "level": "INFO", "message": "ok"}')
    assert e.timestamp == datetime(2026, 12, 13, 13, 30, 0)


def test_parse_iso_text_line_with_latency():
    e = parse_line("2026-12-13T18:55:01Z ERROR [payments] Timeout calling ledger latency=3012ms")
    assert (e.service, e.level, e.response_time_ms) == ("payments", "ERROR", 3012.0)
    assert e.timestamp == datetime(2026, 12, 13, 18, 55, 1)


def test_parse_python_logging_line():
    e = parse_line("2026-12-13 18:55:01,123 - checkout - FATAL - DB pool exhausted rt=55")
    assert (e.service, e.level, e.response_time_ms) == ("checkout", "CRITICAL", 55.0)
    assert e.timestamp.microsecond == 123000


def test_missing_timestamp_defaults_to_now():
    e = parse_line('{"service": "auth", "level": "INFO", "message": "hello"}')
    assert e.timestamp is not None


@pytest.mark.parametrize(
    "line, reason",
    [
        ("just some words", "unrecognized format"),
        ("{not json", "invalid JSON"),
        ('["a", "b"]', "unrecognized format"),
        ('{"service": "auth", "message": "x"}', "missing required field(s): level"),
        ('{"service": "auth", "level": "LOUD", "message": "x"}', "unknown level 'LOUD'"),
        ('{"service": "bad service!", "level": "INFO", "message": "x"}', "service"),
        ('{"service": "auth", "level": "INFO", "message": "x", "response_time_ms": -5}', "response_time_ms"),
        ('{"service": "auth", "level": "INFO", "message": "x", "ts": "yesterday"}', "timestamp"),
    ],
)
def test_bad_lines_raise_clear_errors(line, reason):
    with pytest.raises(ParseError) as exc:
        parse_line(line)
    assert reason in str(exc.value)


def test_parse_lines_skips_blanks_and_reports_line_numbers():
    parsed, errors = parse_lines(
        [
            "2026-12-13T18:55:01Z INFO [auth] ok",
            "",
            "garbage",
            '{"service": "auth", "level": "ERROR", "message": "boom"}',
        ]
    )
    assert len(parsed) == 2
    assert errors == [{"line": 3, "reason": errors[0]["reason"], "raw": "garbage"}]


def test_template_masks_variable_parts():
    a = make_template("Timeout after 3012ms for user 8812 from 10.0.0.12:443")
    b = make_template("Timeout after 95ms for user 12 from 192.168.1.1:80")
    assert a == b == "Timeout after <NUM>ms for user <NUM> from <IP>"
    assert fingerprint(a) == fingerprint(b)


def test_template_masks_uuid_and_hex():
    t = make_template("Order 3f2b8c1e-9a7d-4c3b-8e2f-1a2b3c4d5e6f failed, trace deadbeef12345678")
    assert t == "Order <UUID> failed, trace <HEX>"


def test_extract_latency_variants():
    assert extract_latency("done response_time_ms=120") == 120
    assert extract_latency("done duration: 45.5ms") == 45.5
    assert extract_latency("rt=12 msg follows") == 12
    assert extract_latency("no timing here") is None
