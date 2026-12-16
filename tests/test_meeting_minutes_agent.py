"""Banc meeting_minutes : le mode --agent lit bien la réponse d'un agent apowerb (faux serveur local)."""

from __future__ import annotations

import importlib.util
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PATH = Path(__file__).resolve().parents[1] / "bench" / "meeting_minutes" / "bench.py"
_SPEC = importlib.util.spec_from_file_location("meeting_minutes_bench_agent", _PATH)
assert _SPEC and _SPEC.loader
bench = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bench)

ANSWER = {
    "content": {
        "parts": [
            {"text": "", "thought": True},
            {"text": '```json\n{"items": [], "jalons": []}\n```'},
        ]
    },
    "usageMetadata": {
        "promptTokenCount": 8000,
        "candidatesTokenCount": 900,
        "thoughtsTokenCount": 500,
    },
}
FALLBACK = {
    "content": {
        "role": "model",
        "parts": [{"text": "Desole, je n'ai pas reussi a formuler une reponse."}],
    }
}


class _Fake(BaseHTTPRequestHandler):
    def log_message(self, *args: object) -> None:
        pass

    def _send(self, code: int, body: str) -> None:
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        if self.path == "/api/auth/token":
            ok = "password=pw" in raw
            self._send(200 if ok else 401, json.dumps({"access_token": "tok"}))
        elif self.headers.get("Authorization") != "Bearer tok":
            self._send(401, "{}")
        elif self.path == "/api/adk/sessions":
            self._send(200, "{}")
        elif self.path == "/api/adk/run_sse":
            event = FALLBACK if json.loads(raw)["agent_name"] == "vide" else ANSWER
            self._send(200, "data: " + json.dumps(event) + "\n\n")
        else:
            self._send(404, "{}")


@pytest.fixture
def base() -> Iterator[str]:
    server = HTTPServer(("127.0.0.1", 0), _Fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_agent_answer_is_read_without_the_thought(base: str) -> None:
    token = bench.agent_login(base, "a@b.c", "pw", 5)
    out = bench.ask_agent(base, token, "a@b.c", "agent2", "prompt", 5, "scripted")
    assert out["error"] is None
    assert bench.parse_json(out["text"]) == {"items": [], "jalons": []}
    assert (out["tokens_in"], out["tokens_out"], out["thought_tokens"]) == (
        8000,
        900,
        500,
    )


def test_apowerb_fallback_message_counts_as_an_empty_turn(base: str) -> None:
    token = bench.agent_login(base, "a@b.c", "pw", 5)
    out = bench.ask_agent(base, token, "a@b.c", "vide", "prompt", 5, "scripted")
    assert out["error"] == "tour_vide"
    assert out["text"] == ""


def test_unreachable_server_is_a_failed_call_not_a_crash() -> None:
    out = bench.ask_agent(
        "http://127.0.0.1:9", "tok", "a@b.c", "agent2", "prompt", 2, "scripted"
    )
    assert out["error"]
    assert out["text"] == ""
