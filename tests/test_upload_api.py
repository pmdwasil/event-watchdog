from app.config import get_settings

URL = "/api/v1/logs/upload"


def _upload(client, content: bytes, name="app.log"):
    return client.post(URL, files={"file": (name, content, "text/plain")})


def test_upload_jsonl(client):
    content = b"\n".join(
        [
            b'{"ts": "2026-12-13T19:00:01Z", "service": "api", "level": "INFO", "msg": "ok", "latency_ms": 20}',
            b'{"ts": "2026-12-13T19:00:02Z", "service": "api", "level": "ERROR", "msg": "boom", "latency_ms": 900}',
            b"",
        ]
    )
    resp = _upload(client, content, "events.jsonl")
    assert resp.status_code == 200, resp.text
    assert resp.json()["stored"] == 2


def test_upload_plain_text_mixed_formats_with_bad_line(client):
    content = (
        "2026-12-13T19:00:01Z INFO [web] GET / rt=12\n"
        "2026-12-13 19:00:02,500 - web - ERROR - upstream reset latency=1500ms\n"
        "this line is junk\n"
    ).encode()
    resp = _upload(client, content)
    assert resp.status_code == 200
    body = resp.json()
    assert (body["received"], body["stored"], body["failed"]) == (3, 2, 1)
    assert body["errors"][0]["line"] == 3  # 1-based file line number


def test_upload_handles_utf8_bom_and_crlf(client):
    content = "﻿2026-12-13T19:00:01Z INFO [web] ok\r\n2026-12-13T19:00:02Z INFO [web] ok\r\n".encode()
    assert _upload(client, content).json()["stored"] == 2


def test_upload_too_large(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "max_upload_bytes", 100)
    resp = _upload(client, b"2026-12-13T19:00:01Z INFO [web] ok\n" * 10)
    assert resp.status_code == 413
    err = resp.json()["error"]
    assert err["code"] == "file_too_large"
    assert "100 bytes" in err["message"]


def test_upload_empty_file(client):
    resp = _upload(client, b"   \n\n")
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "empty_file"


def test_upload_wrong_extension(client):
    resp = _upload(client, b"2026-12-13T19:00:01Z INFO [web] ok", "image.png")
    assert resp.status_code == 415
    assert resp.json()["error"]["code"] == "unsupported_file_type"


def test_upload_binary_content(client):
    resp = _upload(client, b"\xff\xfe\x00\x81binary")
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "invalid_encoding"


def test_upload_no_valid_lines(client):
    resp = _upload(client, b"junk\nmore junk\n")
    assert resp.status_code == 422
    err = resp.json()["error"]
    assert err["code"] == "no_valid_lines"
    assert [d["line"] for d in err["details"]] == [1, 2]


def test_upload_missing_file_field(client):
    resp = client.post(URL)
    assert resp.status_code == 422
    assert resp.json()["error"]["details"][0]["field"] == "body.file"
