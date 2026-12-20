"""Tests du contrôle d'authentification Bearer (server.py).

Vérifie que le middleware rejette toute requête si le jeton attendu est vide
ou différent (comparaison à temps constant via hmac.compare_digest), et que
/health reste accessible sans jeton.
"""

import asyncio
import json

import server


def _call_asgi(app, path="/", token="", headers=None):
    """Appelle une application ASGI http minimale et retourne (status, body)."""
    hdrs = []
    for k, v in (headers or {}).items():
        hdrs.append((k.encode(), v.encode()))
    if token:
        hdrs.append((b"authorization", f"Bearer {token}".encode()))
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "headers": hdrs,
        "query_string": b"",
    }
    status = {}
    body = b""

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        nonlocal body
        if message["type"] == "http.response.start":
            status["code"] = message["status"]
        elif message["type"] == "http.response.body":
            body += message.get("body", b"")

    asyncio.run(app(scope, receive, send))
    return status.get("code"), body


def _auth_app(monkeypatch, expected):
    monkeypatch.setattr(server, "EXPECTED_TOKEN", expected)
    return server.BearerAuthASGI(_ok_app)


async def _ok_app(scope, receive, send):
    body = b'{"ok": true}'
    await send({
        "type": "http.response.start",
        "status": 200,
        "headers": [(b"content-type", b"application/json")],
    })
    await send({"type": "http.response.body", "body": body})


def test_health_open_without_token(monkeypatch):
    app = _auth_app(monkeypatch, "")
    code, body = _call_asgi(app, path="/health")
    assert code == 200
    assert json.loads(body)["status"] == "ok"


def test_rejects_when_expected_token_empty(monkeypatch):
    """Jeton attendu vide -> tout rejet, même sans jeton fourni."""
    app = _auth_app(monkeypatch, "")
    assert _call_asgi(app)[0] == 401
    assert _call_asgi(app, token="anything")[0] == 401


def test_rejects_wrong_token(monkeypatch):
    app = _auth_app(monkeypatch, "s3cret")
    assert _call_asgi(app)[0] == 401
    assert _call_asgi(app, token="wrong")[0] == 401


def test_accepts_correct_token(monkeypatch):
    app = _auth_app(monkeypatch, "s3cret")
    code, body = _call_asgi(app, token="s3cret")
    assert code == 200
    assert json.loads(body)["ok"] is True
