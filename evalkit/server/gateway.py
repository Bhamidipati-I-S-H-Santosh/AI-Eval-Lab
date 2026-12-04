"""Model gateway: agents reach their model through Zenspector, so each conversation is scored with no code change.

Gemini (google-genai SDK and anything built on it) reads two environment variables:

    GOOGLE_GEMINI_BASE_URL=https://<zenspector>/gemini/<connection name>
    GEMINI_API_KEY=<a Zenspector key with the ingest role>

The connection (type "gemini", Connections page) holds the real Gemini key. Every request is forwarded to
Google unchanged and the reply streamed straight back; generateContent / streamGenerateContent calls that end
in a text answer are also stored as an OpenTelemetry trace (the question, the answer, the tool results and
system instruction as sources), which live monitoring scores within seconds. Recording never fails a call.
"""
from __future__ import annotations

import json
import re
import secrets
import time

GENERATE = re.compile(r"(?:^|/)models/([^/:]+):(generateContent|streamGenerateContent)$")
# never forwarded upstream: our key, hop-by-hop headers, and encodings we would have to undo
DROP_REQUEST = {"host", "content-length", "x-goog-api-key", "x-api-key", "authorization", "connection", "cookie",
                "accept-encoding", "transfer-encoding", "keep-alive", "te", "upgrade", "proxy-authorization",
                "cf-connecting-ip", "cf-ray", "cf-ipcountry", "cf-visitor", "cdn-loop", "x-forwarded-for",
                "x-forwarded-proto", "x-forwarded-host", "x-real-ip"}
MAX_SOURCES, MAX_SOURCE_CHARS = 20, 8000


def upstream_headers(headers, real_key: str) -> dict:
    out = {k: v for k, v in headers.items() if k.lower() not in DROP_REQUEST}
    out["x-goog-api-key"] = real_key
    return out


def _texts(parts) -> str:
    return "".join(p.get("text", "") for p in parts or [] if isinstance(p, dict) and not p.get("thought"))


def conversation(request_body: dict) -> tuple[str, list[str]]:
    """(the user's latest question, sources: tool results and the system instruction)."""
    contents = request_body.get("contents") or []
    if isinstance(contents, dict):
        contents = [contents]
    question = ""
    for c in reversed(contents):
        if isinstance(c, dict) and c.get("role", "user") == "user" and _texts(c.get("parts")):
            question = _texts(c.get("parts"))
            break
    sources = []
    for c in contents:
        for p in (c.get("parts") or []) if isinstance(c, dict) else []:
            fr = p.get("functionResponse") if isinstance(p, dict) else None
            if fr:
                sources.append(json.dumps(fr.get("response", fr), ensure_ascii=False)[:MAX_SOURCE_CHARS])
    system = request_body.get("systemInstruction") or request_body.get("system_instruction")
    if isinstance(system, dict) and _texts(system.get("parts")):
        sources.append(_texts(system.get("parts"))[:MAX_SOURCE_CHARS])
    return question, sources[:MAX_SOURCES]


def reply(chunks: list[dict]) -> tuple[str, bool, dict]:
    """(answer text, whether the model asked for a tool instead, usage) from one response or stream chunks."""
    text, tool_call, usage = [], False, {}
    for ch in chunks:
        for cand in (ch.get("candidates") or [])[:1]:
            parts = (cand.get("content") or {}).get("parts") or []
            text.append(_texts(parts))
            tool_call = tool_call or any(isinstance(p, dict) and p.get("functionCall") for p in parts)
        usage = ch.get("usageMetadata") or usage
    return "".join(text), tool_call, usage


def parse_stream(raw: bytes) -> list[dict]:
    """Chunks of a streamGenerateContent response (SSE with alt=sse, else a JSON array)."""
    text = raw.decode("utf-8", "replace").strip()
    if text.startswith("["):
        try:
            return [c for c in json.loads(text) if isinstance(c, dict)]
        except ValueError:
            return []
    out = []
    for line in text.splitlines():
        if line.startswith("data:"):
            try:
                out.append(json.loads(line[5:].strip()))
            except ValueError:
                pass
    return out


def _attr(k, v):
    return {"key": k, "value": {"intValue": str(v)} if isinstance(v, int) else {"stringValue": str(v)}}


def trace(agent: str, model: str, question: str, answer: str, sources: list[str], start_ns: int, end_ns: int,
          usage: dict | None = None, error: str | None = None) -> dict:
    """One conversation as an OTLP/JSON export request (an AGENT span, plus a RETRIEVER span for sources)."""
    tid, root = secrets.token_hex(16), secrets.token_hex(8)
    attrs = [_attr("openinference.span.kind", "AGENT"), _attr("input.value", question),
             _attr("output.value", answer), _attr("gen_ai.request.model", model), _attr("gen_ai.system", "gemini")]
    usage = usage or {}
    if usage.get("promptTokenCount") is not None:
        attrs.append(_attr("gen_ai.usage.input_tokens", int(usage["promptTokenCount"])))
    if usage.get("candidatesTokenCount") is not None:
        attrs.append(_attr("gen_ai.usage.output_tokens", int(usage["candidatesTokenCount"])))
    spans = [{"traceId": tid, "spanId": root, "name": "agent", "kind": 2, "startTimeUnixNano": str(start_ns),
              "endTimeUnixNano": str(end_ns), "attributes": attrs,
              "status": {"code": 2, "message": error[:500]} if error else {"code": 1}}]
    if sources:
        spans.append({"traceId": tid, "spanId": secrets.token_hex(8), "parentSpanId": root, "name": "sources",
                      "startTimeUnixNano": str(start_ns), "endTimeUnixNano": str(start_ns),
                      "attributes": [_attr("openinference.span.kind", "RETRIEVER")] +
                                    [_attr(f"retrieval.documents.{i}.document.content", s) for i, s in enumerate(sources)],
                      "status": {"code": 1}})
    return {"resourceSpans": [{"resource": {"attributes": [_attr("service.name", agent), _attr("service.version", model)]},
                               "scopeSpans": [{"scope": {"name": "zenspector.gateway"}, "spans": spans}]}]}


def record(store, prefix: str, agent: str, model: str, body: bytes, chunks: list[dict], start_ns: int,
           status: int, error_text: str = "", log=None) -> bool:
    """Store the conversation if it ended in an answer (or an error). Never raises."""
    try:
        req = json.loads(body or b"{}")
        question, sources = conversation(req if isinstance(req, dict) else {})
        if not question:
            return False
        answer, tool_call, usage = reply(chunks)
        error = None
        if status >= 400:
            error = f"model returned HTTP {status}: {error_text[:300]}"
        elif tool_call and not answer:
            return False                      # an intermediate step: the model asked for a tool
        from ..monitor import ingest
        ingest(store, trace(agent, model, question, answer, sources, start_ns, time.time_ns(), usage, error), prefix)
        return True
    except Exception as e:  # noqa: BLE001 - recording must never break the agent's call
        if log:
            log(f"gateway: could not record a conversation: {type(e).__name__}: {e}")
        return False
