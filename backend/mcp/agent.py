"""Prompt in, tool calls out: lets Gemini drive the Spotify MCP server's tools,
in this process. It takes the music requests spotify_parse.py can't name a tool
for ("play something like Drake", "queue three songs then play X").

    python -m backend.mcp.agent "play something calm"
"""

import asyncio
import functools
import os
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from backend.config import get
from backend.mcp.custom import spotify_auth, spotify_server
from routing import progress

SYSTEM = ("You control the user's Spotify through tools. Act immediately, making every call the request needs at once, "
          "then reply in one short sentence.")
MAX_STEPS = 6
THINKING = "minimal"  # Gemini 3 thinkingLevel; the default level cost ~9 s per call
TIMEOUT_S = 15
HEDGE_S = 2.5  # no answer by now: ask a second time as well
BACKOFF_S = 1  # after a 429 or 503, asking again at once only fails again
ATTEMPTS = 3
_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="gemini")
_READS = {"now_playing", "list_devices"}  # their answer needs wording, or feeds a next call
_DROP = {"title", "default", "additionalProperties"}  # JSON-schema keys Gemini rejects


def _clean(schema):
    if isinstance(schema, dict):
        return {k: _clean(v) for k, v in schema.items() if k not in _DROP}
    return [_clean(v) for v in schema] if isinstance(schema, list) else schema


def _declaration(t) -> dict:
    d = {"name": t.name, "description": t.description or ""}
    if t.input_schema.get("properties"):  # Gemini rejects an empty parameters object
        d["parameters"] = _clean(t.input_schema)
    return d


@functools.cache
def _declarations() -> list[dict]:
    return [_declaration(t) for t in asyncio.run(spotify_server.mcp.list_tools())]


def _use(name: str, args: dict) -> tuple[bool, str]:
    """Run one tool through the MCP server, which validates the model's arguments."""
    try:
        out = asyncio.run(spotify_server.mcp.call_tool(name, args))
    except ToolError as exc:
        return False, str(exc).removeprefix(f"Error executing tool {name}: ")
    return not out.is_error, "".join(c.text for c in out.content if c.type == "text")


def _generate(model: str, key: str, contents: list) -> dict:
    """One Gemini answer. Usually 0.5 s, sometimes a stall or a slow "high demand"
    503. The call changes nothing, so ask again after HEDGE_S without giving up
    on the first (or after a failure), and take whichever answers."""
    body = {"system_instruction": {"parts": [{"text": SYSTEM}]}, "tools": [{"functionDeclarations": _declarations()}], "contents": contents,
            "generationConfig": {"thinkingConfig": {"thinkingLevel": THINKING}}}  # tool picking needs no deep thought

    def ask() -> httpx.Response:
        return spotify_auth.http().post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                                        headers={"x-goog-api-key": key}, json=body, timeout=TIMEOUT_S)

    pending, asked, failure = {_pool.submit(ask)}, 1, None
    while pending:
        done, pending = wait(pending, timeout=HEDGE_S if asked < ATTEMPTS else None, return_when=FIRST_COMPLETED)
        for future in done:
            try:
                resp = future.result()
            except httpx.TransportError as exc:
                failure = exc
                continue
            if resp.status_code not in (429, 500, 503):
                resp.raise_for_status()  # a bad key or model won't improve by asking again
                return resp.json()["candidates"][0]["content"]
            failure = httpx.HTTPStatusError(f"Gemini answered {resp.status_code}", request=resp.request, response=resp)
            if asked < ATTEMPTS and not pending:
                time.sleep(BACKOFF_S * asked)
        if asked < ATTEMPTS:
            pending.add(_pool.submit(ask))
            asked += 1
    raise failure


def run(prompt: str, multi: bool = False) -> dict:
    """{"reply", "calls"}. A single action needs one model call: the tool's own
    sentence is the reply. Questions and `multi` requests go round again."""
    model, key = get("llm").gemini_model, os.environ.get("GEMINI_API_KEY", "")
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not set")
    contents, calls = [{"role": "user", "parts": [{"text": prompt}]}], []
    for n in range(MAX_STEPS):
        with progress.track(f"agent.think.{n}", "Working out what to do" if n == 0 else "Checking the result"):
            content = _generate(model, key, contents)
        contents.append(content)  # sent back untouched: Gemini 3 needs its thought signatures
        parts = content.get("parts", [])
        uses = [p["functionCall"] for p in parts if "functionCall" in p]
        if not uses:
            return {"reply": "".join(p.get("text", "") for p in parts), "calls": calls}
        results = []
        for i, u in enumerate(uses):
            what, args = u["name"].replace("_", " "), u.get("args", {})
            query = args.get("query")
            with progress.track(f"agent.tool.{n}.{i}", f"Spotify: {what}" + (f" {query!r}" if query else "")) as s:
                ok, text = _use(u["name"], args)
                s.finish(ok, text[:80])
            calls.append({"tool": u["name"], "args": args, "result": text, "error": not ok})
            results.append({"functionResponse": {"name": u["name"], "response": {"result" if ok else "error": text}}})
        if not multi and not any(u["name"] in _READS for u in uses):
            return {"reply": " ".join(c["result"] for c in calls), "calls": calls}
        contents.append({"role": "user", "parts": results})
    return {"reply": "Gave up after too many steps.", "calls": calls}


if __name__ == "__main__":
    print(run(" ".join(sys.argv[1:]) or "what's playing?"))
