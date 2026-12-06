"""Stand-in for genai.Client when the App's 大腦 menu says 「Claude 雲端」 (user: 「加個雲端 Claude 進去，
不要把原本的路徑刪掉，就多一個選項」).

Same surface as localllm.LocalClient: client.aio.models.generate_content_stream(model=, contents=, config=) → an async
iterator of Gemini-shaped chunks. Gemini contents/tools/config go in, Anthropic Messages go out; text streams as it
comes, tool calls arrive once the reply is complete. The key is read from ~/.config/counter/anthropic.env
(ANTHROPIC_API_KEY, the same line scripts/local-bin/claude-api reads) when the first turn needs it."""
import base64
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace as NS

from google.genai import types

# user: Haiku low — it only relays; the real thinking happens in the sessions it talks to
MODEL = os.environ.get("DUPLEX_CLAUDE_MODEL", "claude-haiku-5-5")
EFFORT = os.environ.get("DUPLEX_CLAUDE_EFFORT", "low")  # a spoken reply: low keeps the first word near Gemini's
ENV_FILE = Path(os.environ.get("DUPLEX_CLAUDE_ENV", str(Path.home() / ".config/counter/anthropic.env")))
# server.py's persona says who she is; on this brain the sentence has to say Claude
GEMINI_SELF = "你自己是 Google 的 Gemini 模型，不是 Claude。"
CLAUDE_SELF = "你自己是 Anthropic 的 Claude 模型。"
# the dynamic-filtering search runs on Opus/Sonnet/Fable only; Haiku takes the basic one
SEARCH = "web_search_20250305" if "haiku" in MODEL else "web_search_20260209"
FORCE_NOTE = "這一句一定要先呼叫一個工具查證，不要直接用話回答。"  # no tool_choice any: Opus/Sonnet 5.5 reject it (400)
STILL_RUNNING = {"status": "還在跑，結果之後會告訴你"}


def api_key() -> str:
    for line in ENV_FILE.read_text().splitlines():
        if line.startswith("ANTHROPIC_API_KEY="):
            return line.split("=", 1)[1].strip().strip("\"'")
    raise RuntimeError(f"{ENV_FILE} 沒有 ANTHROPIC_API_KEY")


def schema(s) -> dict:
    """genai types.Schema (type "OBJECT"/"STRING"…) → JSON Schema."""
    out: dict = {}
    if s.type:
        out["type"] = str(getattr(s.type, "value", s.type)).lower()
    if s.description:
        out["description"] = s.description
    if s.enum:
        out["enum"] = list(s.enum)
    if s.properties:
        out["properties"] = {k: schema(v) for k, v in s.properties.items()}
    if s.required:
        out["required"] = list(s.required)
    if s.items:
        out["items"] = schema(s.items)
    return out


def tools(gemini_tools) -> list:
    out = []
    for t in gemini_tools or []:
        for d in t.function_declarations or []:
            out.append({"name": d.name, "description": d.description or "",
                        "input_schema": schema(d.parameters) if d.parameters else {"type": "object", "properties": {}}})
        if t.google_search is not None:  # her Google search → Claude's web search (runs on Anthropic's side)
            out.append({"type": SEARCH, "name": "web_search", "max_uses": 3})
    return out


def _id(raw, n: int) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", raw) if raw else f"g{n}"


def _media(p) -> dict:
    mime, data = p.inline_data.mime_type or "", base64.b64encode(p.inline_data.data or b"").decode()
    if mime.startswith("image/"):
        return {"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}}
    if mime == "application/pdf":
        return {"type": "document", "source": {"type": "base64", "media_type": mime, "data": data}}
    return {"type": "text", "text": f"[附件 {mime}：看不到內容]"}


def messages(contents: list) -> list:
    """Gemini history → Messages. Every tool_use gets its tool_result right after it (a result still missing → 「還在跑」;
    a result with no call just before it → plain text); same-role turns merge; the first turn is the user's."""
    out: list = []
    open_ids: list = []  # tool_use ids the last assistant turn left unanswered
    n = 0

    def add(role: str, blocks: list) -> None:
        if out and out[-1]["role"] == role:
            out[-1]["content"] += blocks
        else:
            out.append({"role": role, "content": blocks})

    for c in contents:
        parts = c.parts or []
        if c.role == "model":
            if open_ids:  # the history went on without their results
                add("user", [{"type": "tool_result", "tool_use_id": i, "content": json.dumps(STILL_RUNNING, ensure_ascii=False)}
                             for i in open_ids])
                open_ids = []
            blocks = []
            for p in parts:
                if p.thought:
                    continue
                if p.function_call:
                    n += 1
                    i = _id(p.function_call.id, n)
                    open_ids.append(i)
                    blocks.append({"type": "tool_use", "id": i, "name": p.function_call.name,
                                   "input": dict(p.function_call.args or {})})
                elif p.text and p.text.strip():  # the API rejects whitespace-only text (400)
                    blocks.append({"type": "text", "text": p.text})
            if blocks:
                add("assistant", blocks)
            continue
        results, rest = [], []
        for p in parts:
            if p.function_response:
                fr = p.function_response
                body = json.dumps(fr.response, ensure_ascii=False)
                if fr.id:  # its call may already be closed with 「還在跑」: then it is plain text
                    i = _id(fr.id, 0) if _id(fr.id, 0) in open_ids else None
                else:  # Gemini left the id out: answer the oldest open call
                    i = open_ids[0] if open_ids else None
                if i is None:
                    rest.append({"type": "text", "text": f"[工具 {fr.name} 的結果] {body}"})
                    continue
                open_ids.remove(i)
                results.append({"type": "tool_result", "tool_use_id": i, "content": body})
            elif p.inline_data:
                rest.append(_media(p))
            elif p.text and p.text.strip():
                rest.append({"type": "text", "text": p.text})
        if open_ids and (rest or not results):  # the user spoke while a call is still out
            results += [{"type": "tool_result", "tool_use_id": i, "content": json.dumps(STILL_RUNNING, ensure_ascii=False)}
                        for i in open_ids]
            open_ids = []
        if results or rest:
            add("user", results + rest)
    if open_ids:
        add("user", [{"type": "tool_result", "tool_use_id": i, "content": json.dumps(STILL_RUNNING, ensure_ascii=False)}
                     for i in open_ids])
    if not out or out[0]["role"] != "user":
        out.insert(0, {"role": "user", "content": [{"type": "text", "text": "（對話接續）"}]})
    return out


def system(config, force_tool: bool) -> list:
    """The persona (cached with the tools) and, after it, the per-turn clock that server.py appends."""
    text = (config.system_instruction or "") if config else ""
    text = text if isinstance(text, str) else str(text)
    m = re.search(r"（[^（）]*時區[^（）]*）$", text)  # server.py's clock line「（…，時區 …）」 changes every turn
    static, clock = (text[:m.start()], m.group()) if m else (text, "")
    blocks = [{"type": "text", "text": static.replace(GEMINI_SELF, CLAUDE_SELF), "cache_control": {"type": "ephemeral"}}]
    tail = clock + (("\n" if clock else "") + FORCE_NOTE if force_tool else "")
    if tail:
        blocks.append({"type": "text", "text": tail})
    return blocks


def _chunk(part=None, usage=None):
    return NS(usage_metadata=usage, candidates=[NS(content=NS(parts=[part] if part else []), grounding_metadata=None)])


def _usage(u) -> NS:
    prompt = (u.input_tokens or 0) + (u.cache_read_input_tokens or 0) + (u.cache_creation_input_tokens or 0)
    # the fields textpipe reads off Gemini's usage_metadata (live: response_token_count → llm_failed every turn)
    return NS(prompt_token_count=prompt, candidates_token_count=u.output_tokens, thoughts_token_count=None,
              total_token_count=prompt + (u.output_tokens or 0))


class _Models:
    def __init__(self) -> None:
        self.client = None

    async def generate_content_stream(self, *, model, contents, config=None, force_tool: bool = False):
        import anthropic
        if self.client is None:
            self.client = anthropic.AsyncAnthropic(api_key=api_key())
        req = dict(model=model, max_tokens=8000, system=system(config, force_tool), messages=messages(contents),
                   output_config={"effort": EFFORT})
        if ts := tools(getattr(config, "tools", None)):
            req["tools"] = ts
        client = self.client

        async def chunks():
            async with client.messages.stream(**req) as stream:
                async for ev in stream:  # every other event (thinking, a web search) is an empty chunk: textpipe's
                    # first-chunk and stall clocks see Claude is working, not stuck
                    yield _chunk(types.Part(text=ev.text) if ev.type == "text" and ev.text else None)
                final = await stream.get_final_message()
            if final.stop_reason == "refusal":
                raise RuntimeError(f"claude refusal: {getattr(final.stop_details, 'category', None)}")
            if final.stop_reason in ("pause_turn", "max_tokens") and any(b.type != "text" for b in final.content[-1:]):
                raise RuntimeError(f"claude stopped mid-turn: {final.stop_reason}")  # nothing complete to say or run
            for b in final.content:
                if b.type == "tool_use":
                    yield _chunk(types.Part(function_call=types.FunctionCall(id=b.id, name=b.name, args=dict(b.input or {}))))
            yield _chunk(usage=_usage(final.usage))
        return chunks()


class ClaudeClient:
    def __init__(self) -> None:
        self.aio = NS(models=_Models())
