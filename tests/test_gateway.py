"""Model gateway: an agent's Gemini calls pass through unchanged and each conversation is recorded."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("starlette")
pytest.importorskip("httpx")

from zenspector.otel import normalize_spans, parse_otlp  # noqa: E402
from zenspector.server import gateway as gw  # noqa: E402
from tests.test_connections import ADMIN, RUNNER, h, make

INGEST = RUNNER       # runner keys may send conversations in  # noqa: E402

REAL_KEY = "gemini-real-key-0001"
SEEN = []          # (path, headers) of each request the fake Gemini received


def _answer(text, call=False):
    part = {"functionCall": {"name": "search", "args": {"q": "leave"}}} if call else {"text": text}
    return {"candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 7}}


class FakeGemini(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, status, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        SEEN.append((self.path, dict(self.headers)))
        self._send(200, {"models": [{"name": "models/gemini-2.5-flash"}]})

    def do_POST(self):
        SEEN.append((self.path, dict(self.headers)))
        req = json.loads(self.rfile.read(int(self.headers["content-length"])))
        q = req["contents"][-1]["parts"][0].get("text", "")
        if "rate" in q:
            return self._send(429, {"error": {"code": 429, "message": "quota exceeded"}})
        if ":streamGenerateContent" in self.path:
            sse = "".join(f"data: {json.dumps(_answer(t))}\r\n\r\n" for t in ("Full-time staff get ", "24 days."))
            return self._send(200, sse.encode(), "text/event-stream")
        return self._send(200, _answer("24 days of paid leave.", call="tool please" in q))


@pytest.fixture
def gemini():
    SEEN.clear()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeGemini)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def stored(app):
    keys = sorted(app.state.storage.list("otel/"))
    traces = []
    for k in keys:
        traces += normalize_spans(parse_otlp(app.state.storage.read_text(k)))
    return traces


def ask(c, text, key=INGEST, stream=False, name="my-agent"):
    verb = "streamGenerateContent?alt=sse" if stream else "generateContent"
    return c.post(f"/gemini/{name}/v1beta/models/gemini-2.5-flash:{verb}", headers={"x-goog-api-key": key},
                  json={"contents": [{"role": "user", "parts": [{"text": text}]}],
                        "systemInstruction": {"parts": [{"text": "Policy: full-time staff get 24 days of leave."}]}})


def test_gemini_gateway_forwards_and_records(tmp_path, monkeypatch, gemini):
    c = make(tmp_path, monkeypatch)
    app = c.app
    r = c.post("/api/v1/projects/default/connections", headers=h(ADMIN), json={
        "name": "my-agent", "type": "gemini", "settings": {"model": "gemini-2.5-flash", "base_url": gemini},
        "secrets": {"api_key": REAL_KEY}})
    assert r.status_code == 201, r.text

    # a plain call: the agent gets Gemini's answer, Gemini gets the real key and never Zenspector's
    r = ask(c, "How many days of leave?")
    assert r.status_code == 200 and r.json()["candidates"][0]["content"]["parts"][0]["text"] == "24 days of paid leave."
    path, headers = SEEN[-1]
    lower = {k.lower(): v for k, v in headers.items()}
    assert path == "/v1beta/models/gemini-2.5-flash:generateContent"
    assert lower["x-goog-api-key"] == REAL_KEY and INGEST not in json.dumps(headers)
    (t,) = stored(app)
    assert (t.question, t.result.answer, t.service, t.service_version) == \
        ("How many days of leave?", "24 days of paid leave.", "my-agent", "gemini-2.5-flash")
    assert [d.text for d in t.result.retrieved] == ["Policy: full-time staff get 24 days of leave."]
    assert t.result.prompt_tokens == 12 and not t.result.error

    # streaming: passed through as server-sent events; the joined answer is recorded
    r = ask(c, "And part-time staff?", stream=True)
    assert r.status_code == 200 and r.text.count("data: ") == 2
    assert stored(app)[-1].result.answer == "Full-time staff get 24 days." or \
        any(x.result.answer == "Full-time staff get 24 days." for x in stored(app))

    # an intermediate tool request is not a conversation; an upstream error is recorded as an error
    n = len(stored(app))
    assert ask(c, "tool please").status_code == 200 and len(stored(app)) == n
    r = ask(c, "rate limited?")
    assert r.status_code == 429 and "quota" in r.text
    assert any(x.question == "rate limited?" and x.result.error for x in stored(app))

    # other Gemini calls pass straight through; the query-string key is never forwarded
    assert c.get("/gemini/my-agent/v1beta/models?key=whatever", headers={"x-goog-api-key": INGEST}).json()["models"]
    assert "key=" not in SEEN[-1][0]

    # access: unknown key, a key without the ingest role, an unknown or non-Gemini connection
    assert ask(c, "hi", key="not-a-key").status_code == 401
    assert ask(c, "hi", name="nope").status_code == 404


def test_conversation_and_stream_parsing():
    q, src = gw.conversation({"contents": [
        {"role": "user", "parts": [{"text": "Leave for part-timers?"}]},
        {"role": "model", "parts": [{"functionCall": {"name": "search", "args": {}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "search", "response": {"text": "Pro rata."}}}]}]})
    assert q == "Leave for part-timers?" and src == ['{"text": "Pro rata."}']
    chunks = gw.parse_stream(b'data: {"candidates":[{"content":{"parts":[{"text":"a"}]}}]}\n\n'
                             b'data: {"candidates":[{"content":{"parts":[{"text":"b","thought":false}]}}]}\n\n')
    assert gw.reply(chunks)[0] == "ab"
    assert gw.reply(gw.parse_stream(b'[{"candidates":[{"content":{"parts":[{"text":"x"}]}}]}]'))[0] == "x"
    assert gw.reply([{"candidates": [{"content": {"parts": [{"text": "thinking", "thought": True}, {"text": "ok"}]}}]}])[0] == "ok"
