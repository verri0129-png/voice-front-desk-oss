"""Stand-in for genai.Client when a TEST counter thinks with a local model (localllm_server.py).

Only what textpipe.TextSession uses: client.aio.models.generate_content_stream(model=, contents=, config=) → an async
iterator of chunks with .usage_metadata and .candidates[0].content.parts (text or function_call parts).
Turned on with DUPLEX_TEXT_BACKEND=local and DUPLEX_LOCAL_LLM_URL (default http://127.0.0.1:7891)."""
import json
import re
import os
import uuid
from types import SimpleNamespace as NS

import aiohttp
from google.genai import types

URL = os.environ.get("DUPLEX_LOCAL_LLM_URL", "http://127.0.0.1:7891")
# What the history keeps for a turn she stayed quiet in (gate or stay_silent). The same string in localllm_server.py
# (it compares histories) and textpipe.SILENT_MARK; Gemini, answering a later turn, reads it as "she said nothing".
SILENT_MARK = "（沒出聲）"


def clean_words(text: str) -> str:
    """The tool name never reaches the caption or the speaker, even when the model writes it out as words."""
    return text.replace("stay_silent", "")


def normalise(contents: list) -> list:
    """Gemini contents → the plain list the server compares turn by turn (same shape for what it already said)."""
    out = []
    for c in contents:
        parts = c.parts or []
        if c.role == "model":
            text = "".join(p.text for p in parts if p.text and not p.thought)
            calls = [p.function_call for p in parts if p.function_call]
            fc = calls[0] if calls else None
            out.append({"role": "assistant", "content": text,
                        "call": [fc.name, dict(fc.args or {})] if fc else None})
            continue
        for p in parts:
            if p.function_response:
                out.append({"role": "tool", "content": json.dumps(p.function_response.response, ensure_ascii=False)})
            else:
                text = p.text if p.text else "[附件：本機模型看不到圖片或檔案]" if p.inline_data else None
                if text is None:
                    continue
                if out and out[-1]["role"] == "user":
                    out[-1] = {"role": "user", "content": out[-1]["content"] + "\n" + text}
                else:
                    out.append({"role": "user", "content": text})
    return out


def _chunk(part: types.Part | None, silent: str | None = None):
    """silent: she stays quiet this turn (gate | tool); textpipe says nothing and keeps SILENT_MARK in the history."""
    return NS(usage_metadata=None, candidates=[NS(content=NS(parts=[part] if part else []), grounding_metadata=None)],
              silent=silent)


class _Models:
    async def generate_content_stream(self, *, model, contents, config=None, gate: bool = False):
        """gate: the new input is speech, so the brain may judge it not meant for her and answer {"silent": "gate"}."""
        msgs = normalise(contents)
        if (getattr(config, "max_output_tokens", None) or 0) == 1:  # textpipe.warm: nothing to warm locally
            async def nothing():
                return
                yield
            return nothing()
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_read=60))
        try:
            resp = await session.post(URL + "/turn", json={"messages": msgs, "gate": gate})
            resp.raise_for_status()
        except BaseException:
            await session.close()
            raise

        async def chunks():
            markup = MarkupCall()
            try:
                async for line in resp.content:
                    if not line.strip():
                        continue
                    ev = json.loads(line)
                    if ev.get("error"):
                        raise RuntimeError(f"local llm: {ev['error']}")
                    if ev.get("silent"):
                        yield _chunk(None, silent=ev["silent"])
                    elif t := clean_words(ev.get("text") or ""):
                        if said := markup.feed(t):
                            yield _chunk(types.Part(text=said))
                    elif ev.get("call"):
                        name, args = ev["call"]
                        yield _chunk(types.Part(function_call=types.FunctionCall(
                            id=f"l{uuid.uuid4().hex[:10]}", name=name, args=args or {})))
                said, call = markup.end()
                if said:
                    yield _chunk(types.Part(text=said))
                if call:
                    yield _chunk(types.Part(function_call=types.FunctionCall(
                        id=f"l{uuid.uuid4().hex[:10]}", name=call[0], args=call[1])))
            finally:  # a cancelled reply closes the connection; the server stops at its next word
                resp.close()
                await session.close()
        return chunks()


class MarkupCall:
    """QwenPaw wrote its tool call as text — 「我看一下喔～<tool_content type="tool_call"><tool_name>check_github
    </tool_name><tool_args></tool_args></tool_content>」 — which went to the mouth and the history. feed returns the
    text that is safe to say now (it holds back from a "<" until the tag is known); from a <tool_content>/<tool_call>
    tag on, nothing more is said, and end turns it into the call."""
    TAGS = ("<tool_content", "<tool_call")

    def __init__(self) -> None:
        self.buf, self.in_call = "", False

    def feed(self, t: str) -> str:
        self.buf += t
        if self.in_call:
            return ""
        out = ""
        while self.buf:
            i = self.buf.find("<")
            if i < 0:
                out, self.buf = out + self.buf, ""
                break
            out, self.buf = out + self.buf[:i], self.buf[i:]
            if len(self.buf) > 1 and not re.match(r"</?[A-Za-z_]", self.buf):  # 「1 < 2」: not a tag
                out, self.buf = out + "<", self.buf[1:]
                continue
            j = self.buf.find(">")
            if j < 0:
                break  # the tag is not complete yet
            if self.buf.startswith(self.TAGS):
                self.in_call = True
                break
            self.buf = self.buf[j + 1:]  # some other tag: never spoken
        return out

    def end(self) -> tuple[str, tuple | None]:
        """(text still to say, (name, args) or None)."""
        if not self.in_call:
            said = re.sub(r"<[^>]*>?", "", self.buf)
            self.buf = ""
            return said, None
        m = re.search(r"<tool_name>\s*([\w-]+)", self.buf)
        a = re.search(r"<tool_args>(.*?)</tool_args>", self.buf, re.S)
        try:
            args = json.loads(a.group(1)) if a and a.group(1).strip() else {}
        except ValueError:
            args = {}
        return "", ((m.group(1), args if isinstance(args, dict) else {}) if m else None)


class LocalClient:
    def __init__(self) -> None:
        self.aio = NS(models=_Models())
