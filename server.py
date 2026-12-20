#!/usr/bin/env python3
"""Hermes MCP Executor — expose Hermes task execution over MCP (Streamable HTTP).

Serves a Streamable HTTP MCP endpoint that Claude (desktop CLI or mobile app)
can connect to as a custom connector. Its main tool, `run_task`, delegates a
natural-language task to the Hermes agent on this host via `hermes chat -Q`;
Hermes executes it with its full toolchain (terminal, files, web, ...) and the
result is returned to the caller.

Security:
  * Binds to loopback only — expose it over a private network / tunnel
    (e.g. Tailscale funnel), never directly on the public interface.
  * Requires a bearer token on every request (Authorization header, or ?token=).
  * TLS is expected to be terminated in front of it (reverse proxy / tunnel).

All paths and endpoints are configurable via environment variables
(see .env.example); the defaults are generic placeholders.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs

from mcp.server import MCPServer
from mcp.server.streamable_http import TransportSecuritySettings
from mcp.types import ToolAnnotations

logger = logging.getLogger("hermes-executor")

BASE = Path(os.environ.get("HERMES_EXECUTOR_HOME", str(Path(__file__).resolve().parent)))
TOKEN_FILE = Path(os.environ.get("HERMES_TOKEN_FILE", str(BASE / "token")))
HERMES_BIN = os.environ.get("HERMES_BIN", "hermes")
HERMES_HOME = os.environ.get("HERMES_HOME", str(Path.home()))
HOST = os.environ.get("EXECUTOR_HOST", "127.0.0.1")  # loopback; expose via tunnel/reverse proxy
PORT = int(os.environ.get("EXECUTOR_PORT", "20129"))
STREAMABLE_HTTP_PATH = os.environ.get("EXECUTOR_PATH", "/")  # e.g. mounted at /mcp by a proxy
DEPLOY_BASE = os.environ.get("HERMES_DEPLOY_BASE", str(BASE / "deployments"))  # sandbox dir for deploy_files
PUBLIC_HOST = os.environ.get("HERMES_PUBLIC_HOST", "hermes.example.com")  # public hostname (tunnel)


def _read_token() -> str:
    try:
        return TOKEN_FILE.read_text().strip()
    except OSError:
        return ""


EXPECTED_TOKEN = _read_token()


def _clean_output(stdout: str) -> str:
    """Strip the 'Normalized model …' warning block Hermes prints to stdout.

    In quiet mode (`-Q`) Hermes still emits a two-line normalization notice
    before the answer; drop it so the caller gets the answer alone.
    """
    out_lines: list[str] = []
    skip_next = False
    for line in stdout.splitlines():
        if "Normalized model" in line:
            skip_next = True
            continue
        if skip_next:
            skip_next = False
            continue
        out_lines.append(line)
    return "\n".join(out_lines).strip()


# ---------------------------------------------------------------------------
# MCP server + tools
# ---------------------------------------------------------------------------

server = MCPServer(
    "hermes-executor",
    version="1.0.0",
    instructions=(
        "Delegates tasks to the Hermes agent on the owner's server. Use "
        "run_task to ask Hermes to create a project, write code, run commands, "
        "or perform server administration; Hermes executes the task and returns "
        "a text result. Use submit_brief (or brief_link when write actions are "
        "not available) to transmit a designed idea to the owner for approval: "
        "the brief is stored and the owner validates it (e.g. on Telegram) "
        "before anything is executed."
    ),
)


def _execute_task(task: str, timeout_seconds: int = 600) -> dict:
    """Run a natural-language task via `hermes chat` and return a result dict."""
    timeout_seconds = int(max(10, min(int(timeout_seconds), 1800)))

    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env.setdefault("HOME", HERMES_HOME)

    t0 = time.time()
    try:
        proc = subprocess.run(
            [HERMES_BIN, "chat", "-Q", "--query-file", "-"],
            input=task,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            env=env,
            cwd=HERMES_HOME,
        )
        duration = round(time.time() - t0, 1)
        out = _clean_output(proc.stdout or "")
        err = (proc.stderr or "").strip()

        session_id = ""
        for line in (proc.stderr or "").splitlines():
            if line.strip().startswith("session_id:"):
                session_id = line.strip().split(":", 1)[1].strip()
                break

        if proc.returncode == 0:
            return {
                "status": "ok",
                "output": out,
                "session_id": session_id,
                "duration_seconds": duration,
            }
        return {
            "status": "error",
            "exit_code": proc.returncode,
            "output": out,
            "stderr": err[-2000:],
            "duration_seconds": duration,
        }
    except subprocess.TimeoutExpired:
        return {
            "status": "timeout",
            "duration_seconds": round(time.time() - t0, 1),
        }
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "error": str(e)}


@server.tool()
def run_task(task: str, timeout_seconds: int = 600) -> str:
    """Delegate a task to the Hermes agent and return its result.

    Hermes executes the task with its own tools (terminal, file operations,
    web, etc.) and returns a concise text result. Use this for creating files
    or projects, writing code, running commands, or any server administration.

    Args:
        task: The natural-language task for Hermes to perform (required).
        timeout_seconds: Maximum time to wait in seconds (10..1800, default 600).
    """
    return json.dumps(_execute_task(task, timeout_seconds))


# --- Brief relay ---------------------------------------------------------
# Un « brief » est une idée structurée que l'utilisateur valide avant exécution.
# Le relais (service local, p. ex. 127.0.0.1:20133) le stocke et notifie Telegram.

BRIEF_RELAY = os.environ.get("BRIEF_RELAY_URL", "http://127.0.0.1:20133/")
RELAY_TOKEN_FILE = Path(os.environ.get("RELAY_TOKEN_FILE", str(BASE / "relay-token")))
RELAY_HMAC_FILE = Path(os.environ.get("RELAY_HMAC_FILE", str(BASE / "relay-hmac.key")))
BRIEF_LINK_BASE = os.environ.get("BRIEF_LINK_BASE", f"https://{PUBLIC_HOST}/brief")
BRIEF_SOURCE = os.environ.get("BRIEF_SOURCE", "mcp-client")


def _post_brief(payload: dict) -> dict:
    import urllib.request

    token = RELAY_TOKEN_FILE.read_text().strip()
    req = urllib.request.Request(
        BRIEF_RELAY,
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read())


@server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
def submit_brief(
    title: str, brief: str, project: str = "", priority: str = "normale"
) -> str:
    """Submit a structured brief to the owner for approval (does NOT execute it).

    Use this when the owner has just designed/validated an idea in the
    conversation and wants it transmitted for action. Hermes stores the brief
    and notifies the owner on Telegram, who explicitly approves before anything
    is executed.

    Args:
        title: Short title (one line) of the idea.
        brief: The full brief: goal, context, expected deliverable, constraints.
        project: Optional project/domain (e.g. "project-a", "hermes").
        priority: "basse", "normale" or "haute".
    """
    try:
        res = _post_brief(
            {
                "title": title,
                "brief": brief,
                "project": project,
                "priority": priority,
                "source": BRIEF_SOURCE,
            }
        )
        return json.dumps(
            {
                "status": "received",
                "brief_id": res.get("id"),
                "message": "Brief transmis à l'utilisateur, en attente de sa validation.",
            }
        )
    except Exception as e:  # noqa: BLE001
        return json.dumps({"status": "error", "error": str(e)})


@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def brief_link(
    title: str, brief: str, project: str = "", priority: str = "normale"
) -> str:
    """Return a signed link that transmits the brief when the owner taps it.

    No side effect: this tool only computes a time-limited signed URL. Use it
    when write actions are not available; give the link to the owner, who taps
    it to transmit the brief (72h validity, single purpose).

    Args:
        title: Short title (one line) of the idea.
        brief: The full brief: goal, context, expected deliverable, constraints.
        project: Optional project/domain.
        priority: "basse", "normale" or "haute".
    """
    import base64
    import hashlib
    import hmac as _hmac
    import urllib.parse

    payload = json.dumps(
        {
            "title": title,
            "brief": brief,
            "project": project,
            "priority": priority,
            "source": f"{BRIEF_SOURCE}-link",
        },
        ensure_ascii=False,
    ).encode()
    b = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    ts = int(time.time())
    key = RELAY_HMAC_FILE.read_text().strip().encode()
    sig = _hmac.new(key, f"{ts}.{b}".encode(), hashlib.sha256).hexdigest()[:32]
    url = f"{BRIEF_LINK_BASE}?b={urllib.parse.quote(b, safe='')}&t={ts}&s={sig}"
    return json.dumps({"status": "ok", "url": url, "expires_in_hours": 72})



def _sanitize_name(name: str) -> str:
    """Return a safe slug for a project/container name."""
    slug = re.sub(r"[^a-zA-Z0-9_-]", "", name or "").strip("._-")
    return slug[:48] or "app"


@server.tool()
def deploy_files(
    project_name: str,
    files: list[dict],
    dockerfile: str = "",
    port: int = 8080,
    host_port: int = 0,
) -> str:
    """Deploy files as a Docker container on the Hermes server (sandbox).

    Writes the provided files under HERMES_DEPLOY_BASE/<project_name>, builds a
    Docker image, and runs it as a container with resource limits and a port
    mapping. Use this to deploy a web app or service whose code was written by
    the caller (e.g. Claude). Deployment targets the Hermes server only.

    Args:
        project_name: Short slug for the project (alphanumeric, '-' or '_').
        files: List of objects {"path": "relative/path", "content": "..."}.
        dockerfile: Dockerfile content. If empty, a minimal Python 3.11 image
            is generated (installs requirements.txt if present, runs app.py).
        port: Container port to expose (default 8080).
        host_port: Host port to map (0 = auto-assign a free port).
    """
    name = _sanitize_name(project_name)
    base = Path(DEPLOY_BASE) / name

    if not isinstance(files, list) or not files:
        return json.dumps({"status": "error", "error": "files must be a non-empty list"})
    if len(files) > 100:
        return json.dumps({"status": "error", "error": "too many files (max 100)"})

    parsed = []
    total = 0
    for f in files:
        if not isinstance(f, dict):
            return json.dumps({"status": "error", "error": "each file must be {path, content}"})
        rel = (f.get("path") or "").strip()
        content = f.get("content") or ""
        if not rel:
            return json.dumps({"status": "error", "error": "file path is required"})
        p = Path(rel)
        if p.is_absolute() or ".." in p.parts:
            return json.dumps({"status": "error", "error": f"invalid path: {rel}"})
        total += len(content)
        if len(content) > 200_000:
            return json.dumps({"status": "error", "error": f"file too large: {rel}"})
        parsed.append((rel, content))
    if total > 1_000_000:
        return json.dumps({"status": "error", "error": "total content too large (max ~1MB)"})

    port = int(max(1, min(int(port), 65535)))
    host_port = int(host_port)

    try:
        shutil.rmtree(base, ignore_errors=True)
        base.mkdir(parents=True, exist_ok=True)
        for rel, content in parsed:
            dest = base / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content)
    except Exception as e:  # noqa: BLE001
        return json.dumps({"status": "error", "error": f"write failed: {e}"})

    df = (dockerfile or "").strip()
    if not df:
        lines = ["FROM python:3.11-slim", "WORKDIR /app", "COPY . /app"]
        if (base / "requirements.txt").exists():
            lines.append("RUN pip install --no-cache-dir -r requirements.txt")
        lines.append(f"EXPOSE {port}")
        lines.append('CMD ["python", "app.py"]')
        df = "\n".join(lines)
    (base / "Dockerfile").write_text(df)

    t0 = time.time()
    try:
        build = subprocess.run(
            ["docker", "build", "-t", f"{name}:latest", "."],
            capture_output=True, text=True, timeout=300, cwd=str(base),
        )
    except subprocess.TimeoutExpired:
        return json.dumps({"status": "timeout", "stage": "build", "project": name})
    except FileNotFoundError:
        return json.dumps({"status": "error", "error": "docker CLI not found", "project": name})

    if build.returncode != 0:
        return json.dumps({
            "status": "error", "stage": "build", "project": name,
            "stderr": (build.stderr or "")[-3000:],
        })

    try:
        subprocess.run(["docker", "rm", "-f", name],
                       capture_output=True, text=True, timeout=30)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass

    run = subprocess.run(
        ["docker", "run", "-d", "--name", name,
         "--restart", "unless-stopped",
         "--memory", "512m", "--cpus", "1.0",
         "-p", f"127.0.0.1:{host_port}:{port}", f"{name}:latest"],
        capture_output=True, text=True, timeout=120,
    )
    if run.returncode != 0:
        return json.dumps({
            "status": "error", "stage": "run", "project": name,
            "stderr": (run.stderr or "")[-3000:],
        })

    cid = (run.stdout or "").strip()[:12]
    resolved_port = host_port
    if host_port == 0:
        port_map = subprocess.run(
            ["docker", "port", name], capture_output=True, text=True, timeout=30,
        )
        m = re.search(r":(\d+)$", (port_map.stdout or "").strip())
        if m:
            resolved_port = int(m.group(1))

    return json.dumps({
        "status": "ok",
        "project": name,
        "container_id": cid,
        "image": f"{name}:latest",
        "container_port": port,
        "host_port": resolved_port,
        "url": f"http://{PUBLIC_HOST}:{resolved_port}/" if resolved_port else "",
        "deployed_to": "hermes",
        "duration_seconds": round(time.time() - t0, 1),
    })


# ---------------------------------------------------------------------------
# ASGI app + bearer auth middleware (pure ASGI: does not buffer SSE streams)
# ---------------------------------------------------------------------------

app = server.streamable_http_app(
    streamable_http_path=STREAMABLE_HTTP_PATH,
    json_response=False,
    stateless_http=False,
    host=HOST,
    transport_security=TransportSecuritySettings(
        allowed_hosts=[
            PUBLIC_HOST,                  # public hostname via tunnel/proxy
            "127.0.0.1",                  # local health/direct access
            "localhost",
        ]
    ),
)


class BearerAuthASGI:
    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.inner(scope, receive, send)
            return

        path = scope.get("path", "")
        if path == "/health":
            body = b'{"status": "ok", "service": "hermes-executor"}'
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode())],
            })
            await send({"type": "http.response.body", "body": body})
            return

        headers = {k.decode("latin-1"): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}
        token = (headers.get("authorization", "") or "").removeprefix("Bearer ").strip()
        if not token:
            qs = scope.get("query_string", b"").decode("latin-1")
            token = (parse_qs(qs).get("token") or [""])[0]

        if not EXPECTED_TOKEN or not hmac.compare_digest(token, EXPECTED_TOKEN):
            logger.info(
                "AUTH FAIL method=%s path=%s token_present=%s",
                scope.get("method"), path, bool(token),
            )
            body = b'{"error": "unauthorized"}'
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode())],
            })
            await send({"type": "http.response.body", "body": body})
            return

        if path == "/task":
            if scope.get("method") != "POST":
                body = b'{"error": "method not allowed"}'
                await send({
                    "type": "http.response.start",
                    "status": 405,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode())],
                })
                await send({"type": "http.response.body", "body": body})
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

            task_text = (payload.get("task") or "").strip()
            if not task_text:
                body = b'{"error": "task is required"}'
                await send({
                    "type": "http.response.start",
                    "status": 400,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode())],
                })
                await send({"type": "http.response.body", "body": body})
                return

            try:
                timeout = int(payload.get("timeout_seconds", 120) or 120)
            except (TypeError, ValueError):
                body = b'{"error": "timeout_seconds must be an integer"}'
                await send({
                    "type": "http.response.start",
                    "status": 400,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode())],
                })
                await send({"type": "http.response.body", "body": body})
                return

            logger.info("TASK path=%s len=%d timeout=%d", path, len(task_text), timeout)
            result = await asyncio.to_thread(_execute_task, task_text, timeout)
            body = json.dumps(result).encode()
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode())],
            })
            await send({"type": "http.response.body", "body": body})
            return

        await self.inner(scope, receive, send)


app = BearerAuthASGI(app)


def main() -> None:
    import uvicorn

    if not EXPECTED_TOKEN:
        print("ERROR: token file missing or empty at", TOKEN_FILE, file=sys.stderr)
        sys.exit(1)

    # Ne jamais écrire le jeton dans les logs d'accès (?token=… arrive en query).
    class _RedactToken(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            try:
                args = getattr(record, "args", None)
                if args and len(args) >= 3:
                    a = list(args)
                    if isinstance(a[2], str) and "token=" in a[2]:
                        a[2] = re.sub(r"(token=)[^&\s]+", r"\1***", a[2])
                        record.args = tuple(a)
            except Exception:  # noqa: BLE001
                pass
            return True

    for _name in ("uvicorn.access", "uvicorn.error", ""):
        logging.getLogger(_name).addFilter(_RedactToken())

    # TLS is terminated by the tunnel/reverse proxy in front of us; we serve
    # plain HTTP on loopback.
    print(f"[hermes-executor] listening on http://{HOST}:{PORT}{STREAMABLE_HTTP_PATH} "
          "(expose via a TLS tunnel/reverse proxy)", file=sys.stderr)
    uvicorn.run(
        app,
        host=HOST,
        port=PORT,
        log_level="info",
        access_log=True,
    )


if __name__ == "__main__":
    main()
