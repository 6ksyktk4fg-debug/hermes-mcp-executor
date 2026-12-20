#!/usr/bin/env python3
"""Endpoint HTTP synchrone minimal pour exécuter une tâche Hermes.

Utilisé par un relais local (p. ex. un assistant vocal) pour exécuter une
tâche réelle et récupérer le résultat de façon SYNCHRONE.

  POST /   { "task": "...", "timeout_seconds": 120 }
  Header:  Authorization: Bearer <token>   (ou ?token=<token>)

Bind loopback uniquement ; exposé publiquement via un tunnel/reverse proxy
(p. ex. Tailscale funnel) sur https://hermes.example.com/task
(le proxy supprime le préfixe /task -> /).

Réutilise la logique d'exécution du MCP executor (server.py) : pas de
duplication, même token, même `hermes chat -Q`.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import sys
from pathlib import Path
from urllib.parse import parse_qs

sys.path.insert(0, os.environ.get("HERMES_EXECUTOR_HOME", str(Path(__file__).resolve().parent)))
# Optionnel : répertoire de scripts Hermes fournissant bot_registry (notifications Telegram)
if os.environ.get("HERMES_SCRIPTS_DIR"):
    sys.path.insert(0, os.environ["HERMES_SCRIPTS_DIR"])
from server import EXPECTED_TOKEN, _execute_task  # noqa: E402

try:
    from bot_registry import send_message as _tg_send  # noqa: E402
except Exception:  # noqa: BLE001
    _tg_send = None

HOST = os.environ.get("TASK_HOST", "127.0.0.1")
PORT = int(os.environ.get("TASK_PORT", "20130"))
DEFAULT_BOT = os.environ.get("TASK_DEFAULT_BOT", "default")


def _send_telegram(text: str, bot: str = DEFAULT_BOT) -> dict:
    """Envoie un message Telegram à l'utilisateur (via bot_registry), sans agent."""
    if _tg_send is None:
        return {"status": "error", "error": "bot_registry indisponible"}
    try:
        resp = _tg_send(bot, text)
        return {"status": "ok" if resp.get("ok") else "error",
                "sent": bool(resp.get("ok")), "telegram": resp}
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "error": str(e)}


async def _send_json(send, status: int, payload: dict) -> None:
    body = json.dumps(payload).encode()
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [(b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode())],
    })
    await send({"type": "http.response.body", "body": body})


async def app(scope, receive, send):
    if scope["type"] != "http":
        return

    path = scope.get("path", "")
    if path == "/health":
        await _send_json(send, 200, {"status": "ok", "service": "hermes-task-http"})
        return

    headers = {k.decode("latin-1"): v.decode("latin-1")
               for k, v in scope.get("headers", [])}
    token = (headers.get("authorization", "") or "").removeprefix("Bearer ").strip()
    if not token:
        qs = scope.get("query_string", b"").decode("latin-1")
        token = (parse_qs(qs).get("token") or [""])[0]
    if not EXPECTED_TOKEN or not hmac.compare_digest(token, EXPECTED_TOKEN):
        await _send_json(send, 401, {"error": "unauthorized"})
        return

    if scope.get("method", "") != "POST":
        await _send_json(send, 405, {"error": "method not allowed"})
        return

    raw = b""
    while True:
        message = await receive()
        if message["type"] == "http.request":
            raw += message.get("body", b"")
            if not message.get("more_body", False):
                break

    try:
        payload = json.loads(raw or b"{}")
    except (ValueError, TypeError):
        payload = {}

    notify_text = (payload.get("notify") or "").strip()
    if notify_text:
        bot = (payload.get("bot") or DEFAULT_BOT).strip() or DEFAULT_BOT
        result = await asyncio.to_thread(_send_telegram, notify_text, bot)
        await _send_json(send, 200, result)
        return

    task = (payload.get("task") or "").strip()
    if not task:
        await _send_json(send, 400, {"error": "task or notify is required"})
        return

    try:
        timeout = int(payload.get("timeout_seconds", 120) or 120)
    except (TypeError, ValueError):
        await _send_json(send, 400, {"error": "timeout_seconds must be an integer"})
        return
    result = await asyncio.to_thread(_execute_task, task, timeout)
    await _send_json(send, 200, result)


if __name__ == "__main__":
    import uvicorn

    if not EXPECTED_TOKEN:
        print(f"ERROR: token file missing/empty (expected in {os.environ.get('HERMES_TOKEN_FILE', str(Path(__file__).parent / 'token'))})",
              file=sys.stderr)
        sys.exit(1)

    print(f"[hermes-task-http] listening on http://{HOST}:{PORT} "
          "(public via tunnel/reverse proxy at /task)", file=sys.stderr)
    uvicorn.run(app, host=HOST, port=PORT, log_level="info", access_log=True)
