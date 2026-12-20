#!/usr/bin/env python3
"""Service voix local (STT whisper local + TTS edge-tts), sur l'hôte.

Expose :
  POST /transcribe   — corps WAV (PCM16 mono 16 kHz) -> {"text": "..."}
  POST /synthesize   — corps JSON {"text": "...", "voice": "fr-FR-DeniseNeural"}
                       -> audio/wav (WAV PCM16 24 kHz)
  GET  /healthz      — {"ok": true, "model": "...", "loaded": bool}

/transcribe et /synthesize exigent un jeton Bearer (Authorization: Bearer <t>
ou ?token=<t>) lu depuis HERMES_TOKEN_FILE ; /healthz est ouvert. Le corps des
requêtes est plafonné à VOICE_MAX_BODY octets (défaut 20 Mo).

Le modèle faster-whisper est chargé une seule fois (paresseux). edge-tts
(gratuit) synthétise la voix Denise par défaut. Tourne dans le venv Hermes.
"""
from __future__ import annotations

import asyncio
import hmac
import io
import json
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HOST = os.environ.get("VOICE_HOST", "127.0.0.1")
PORT = int(os.environ.get("VOICE_PORT", "20132"))
STT_MODEL = os.environ.get("STT_MODEL", "medium")
STT_LANG = os.environ.get("STT_LANG", "fr")
DEFAULT_VOICE = os.environ.get("TTS_VOICE", "fr-FR-DeniseNeural")
MAX_BODY = int(os.environ.get("VOICE_MAX_BODY", str(20 * 1024 * 1024)))

TOKEN_FILE = Path(os.environ.get(
    "HERMES_TOKEN_FILE",
    str(Path(os.environ.get("HERMES_EXECUTOR_HOME",
                            str(Path(__file__).resolve().parent))) / "token"),
))


def _read_token() -> str:
    try:
        return TOKEN_FILE.read_text().strip()
    except OSError:
        return ""


EXPECTED_TOKEN = _read_token()

_model = None
_model_lock = threading.Lock()


def get_model():
    global _model
    if _model is None:
        with _model_lock:
            if _model is None:
                from faster_whisper import WhisperModel

                _model = WhisperModel(STT_MODEL, device="cpu", compute_type="int8")
    return _model


def transcribe_wav(wav_bytes: bytes) -> str:
    model = get_model()
    fd, path = tempfile.mkstemp(suffix=".wav")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(wav_bytes)
        with _model_lock:
            segments, _info = model.transcribe(path, language=STT_LANG, beam_size=1)
        return " ".join(s.text.strip() for s in segments).strip()
    finally:
        os.unlink(path)


def synthesize_wav(text: str, voice: str) -> bytes:
    """edge-tts -> mp3, puis conversion en WAV PCM16 24 kHz via ffmpeg.

    Le WAV est décodable par tous les navigateurs (le mp3 MPEG-2 Layer 3
    24 kHz d'edge-tts est parfois mal décodé par Safari/WebKit).
    """
    import edge_tts
    import subprocess

    async def _run():
        communicate = edge_tts.Communicate(text, voice)
        chunks = []
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                chunks.append(chunk["data"])
        return b"".join(chunks)

    mp3 = asyncio.run(_run())
    p = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", "pipe:0",
         "-f", "wav", "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", "pipe:1"],
        input=mp3, capture_output=True,
    )
    if p.returncode != 0:
        raise RuntimeError(f"ffmpeg: {p.stderr.decode(errors='replace')[:200]}")
    return p.stdout


class Handler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, code: int, ctype: str, data: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/healthz":
            self._send_json(200, {"ok": True, "model": STT_MODEL, "loaded": _model is not None})
        else:
            self._send_json(404, {"error": "not found"})

    def _check_auth(self) -> bool:
        """Vérifie le jeton Bearer (header ou ?token=). Envoie 401 si refusé."""
        token = (self.headers.get("Authorization", "") or "") \
            .removeprefix("Bearer ").strip()
        if not token:
            token = (parse_qs(urlsplit(self.path).query).get("token") or [""])[0]
        if not EXPECTED_TOKEN or not hmac.compare_digest(token, EXPECTED_TOKEN):
            self._send_json(401, {"error": "unauthorized"})
            return False
        return True

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            self._send_json(400, {"error": "invalid Content-Length"})
            return
        if length > MAX_BODY:
            self._send_json(413, {"error": "body too large"})
            return
        body = self.rfile.read(length)

        route = urlsplit(self.path).path

        if route in ("/transcribe", "/synthesize") and not self._check_auth():
            return

        if route == "/transcribe":
            if len(body) < 1000:
                self._send_json(400, {"error": "audio trop court"})
                return
            try:
                text = transcribe_wav(body)
                self._send_json(200, {"text": text})
            except Exception as e:  # noqa: BLE001
                self._send_json(500, {"error": str(e)})
            return

        if route == "/synthesize":
            try:
                req = json.loads(body.decode("utf-8") or "{}")
                text = (req.get("text") or "").strip()
                voice = req.get("voice") or DEFAULT_VOICE
                if not text:
                    self._send_json(400, {"error": "texte vide"})
                    return
                wav = synthesize_wav(text, voice)
                self._send_bytes(200, "audio/wav", wav)
            except Exception as e:  # noqa: BLE001
                self._send_json(500, {"error": str(e)})
            return

        self._send_json(404, {"error": "not found"})

    def log_message(self, *args):  # silencieux
        pass


if __name__ == "__main__":
    if not EXPECTED_TOKEN:
        print(f"[voice] AVERTISSEMENT : jeton absent/vide ({TOKEN_FILE}) — "
              "/transcribe et /synthesize rejetteront toute requête")
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"[voice] écoute sur {HOST}:{PORT} (STT modèle {STT_MODEL}, voix {DEFAULT_VOICE})")
    srv.serve_forever()
