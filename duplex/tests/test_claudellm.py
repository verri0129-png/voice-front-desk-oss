"""大腦「Claude 雲端」：Gemini 形狀的對話 ↔ Anthropic Messages，以及 Claude 先答、Gemini 後備。"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace as NS

from google.genai import types

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import claudellm as C  # noqa: E402
import server as S  # noqa: E402
import textpipe  # noqa: E402
from test_textpipe import FakeModels, chunk, collect, make_local_session, texts  # noqa: E402


def user(*parts):
    return types.Content(role="user", parts=list(parts))


def model(*parts):
    return types.Content(role="model", parts=list(parts))


def call(name, id_=None, **args):
    return types.Part(function_call=types.FunctionCall(id=id_, name=name, args=args))


def result(name, id_=None, **resp):
    return types.Part(function_response=types.FunctionResponse(id=id_, name=name, response=resp))


T = types.Part.from_text


def test_tool_round_trip_keeps_ids_and_results_come_first():
    m = C.messages([user(T(text="查一下")), model(T(text="我看一下。"), call("check_status", "c1")),
                    user(result("check_status", "c1", ok=1), T(text="快點"))])
    assert [x["role"] for x in m] == ["user", "assistant", "user"]
    assert m[1]["content"][1] == {"type": "tool_use", "id": "c1", "name": "check_status", "input": {}}
    assert m[2]["content"][0]["type"] == "tool_result" and m[2]["content"][0]["tool_use_id"] == "c1"
    assert m[2]["content"][1] == {"type": "text", "text": "快點"}


def test_call_without_result_gets_still_running_and_gemini_ids_are_filled():
    m = C.messages([user(T(text="派工")), model(call("dispatch_worker")), user(T(text="好了嗎")),
                    model(call("check_status")), user(result("check_status", None, ok=1))])
    first, second = m[1]["content"][0]["id"], m[3]["content"][0]["id"]
    assert m[2]["content"][0]["tool_use_id"] == first and "還在跑" in m[2]["content"][0]["content"]
    assert m[2]["content"][1]["text"] == "好了嗎"
    assert m[4]["content"][0]["tool_use_id"] == second  # Gemini's result had no id: the open call takes it


def test_history_starting_with_her_and_stray_result_and_image():
    img = types.Part(inline_data=types.Blob(mime_type="image/png", data=b"\x89PNG"))
    m = C.messages([model(T(text="嗨")), user(result("x", "zz", a=1), img)])
    assert m[0]["role"] == "user" and m[1]["role"] == "assistant"
    assert m[2]["content"][0]["type"] == "text" and "[工具 x 的結果]" in m[2]["content"][0]["text"]
    assert m[2]["content"][1]["type"] == "image" and m[2]["content"][1]["source"]["media_type"] == "image/png"


def test_tools_convert_schema_and_search():
    decl = types.FunctionDeclaration(name="dispatch_worker", description="派工", parameters=types.Schema(
        type="OBJECT", properties={"task": types.Schema(type="STRING", description="做什麼"),
                                   "tags": types.Schema(type="ARRAY", items=types.Schema(type="STRING"))},
        required=["task"]))
    out = C.tools([types.Tool(function_declarations=[decl]), types.Tool(google_search=types.GoogleSearch())])
    assert out[0]["input_schema"] == {"type": "object", "required": ["task"], "properties": {
        "task": {"type": "string", "description": "做什麼"}, "tags": {"type": "array", "items": {"type": "string"}}}}
    assert out[1]["type"].startswith("web_search")


def test_system_says_claude_and_keeps_the_clock_out_of_the_cache():
    cfg = NS(system_instruction=S.TEXT_SYSTEM + "（星期五 14:00，時區 Asia/Ho_Chi_Minh）")
    blocks = C.system(cfg, force_tool=True)
    assert C.GEMINI_SELF not in blocks[0]["text"] and C.CLAUDE_SELF in blocks[0]["text"]
    assert "cache_control" in blocks[0] and "時區" not in blocks[0]["text"]
    assert blocks[1]["text"].startswith("（") and C.FORCE_NOTE in blocks[1]["text"]
    assert C.GEMINI_SELF in S.TEXT_SYSTEM  # the sentence it replaces is still there


class FakeStream:
    def __init__(self, events, final):
        self.events, self.final = events, final

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def __aiter__(self):
        async def gen():
            for e in self.events:
                yield e
        return gen()

    async def get_final_message(self):
        return self.final


def test_client_streams_text_then_tool_call_then_usage():
    final = NS(stop_reason="tool_use", stop_details=None, usage=NS(
        input_tokens=5, cache_read_input_tokens=100, cache_creation_input_tokens=0, output_tokens=7),
        content=[NS(type="text"), NS(type="tool_use", id="toolu_1", name="check_status", input={"a": 1})])
    seen = {}

    def stream(**req):
        seen.update(req)
        return FakeStream([NS(type="message_start"), NS(type="text", text="我看一下。")], final)
    m = C._Models()
    m.client = NS(messages=NS(stream=stream))

    async def go():
        it = await m.generate_content_stream(model="claude-x", contents=[user(T(text="嗨"))],
                                             config=NS(system_instruction="sys", tools=[]))
        return [c async for c in it]
    out = asyncio.run(go())
    parts = [p for c in out for p in c.candidates[0].content.parts]
    assert parts[0].text == "我看一下。" and parts[1].function_call.name == "check_status"
    u = out[-1].usage_metadata
    assert (u.prompt_token_count, u.candidates_token_count, u.total_token_count) == (105, 7, 112)
    assert seen["model"] == "claude-x" and "tools" not in seen and "tool_choice" not in seen


def test_refusal_raises_so_gemini_takes_the_turn():
    final = NS(stop_reason="refusal", stop_details=NS(category="cyber"), usage=None, content=[])
    m = C._Models()
    m.client = NS(messages=NS(stream=lambda **r: FakeStream([], final)))

    async def go():
        it = await m.generate_content_stream(model="c", contents=[user(T(text="嗨"))], config=None)
        return [c async for c in it]
    try:
        asyncio.run(go())
        raise AssertionError("no error")
    except RuntimeError as e:
        assert "refusal" in str(e)


def claude_on(script):
    fake = FakeModels(script)
    textpipe._CLAUDE[:] = [NS(aio=NS(models=fake))]
    textpipe.CLAUDE_ON = True
    return fake


def test_claude_brain_answers_and_no_one_else_is_asked():
    async def go():
        s, local, gemini, logs, _ = make_local_session([lambda m, c: [chunk("錯")]], [lambda m, c: [chunk("錯")]])
        claude = claude_on([lambda m, c: [chunk("我是 Claude。")]])
        try:
            await s.send_realtime_input(text="你是誰")
            out = await collect(s)
        finally:
            textpipe.CLAUDE_ON, textpipe._CLAUDE[:] = False, []
        assert texts(out) == "我是 Claude。" and local.calls == [] and gemini.calls == []
        assert claude.calls[0][0] == textpipe.CLAUDE and claude.kw[0] == {"force_tool": False}
    asyncio.run(go())


def test_claude_down_gemini_answers():
    async def go():
        def down(m, c):
            raise ConnectionError("no network")
        s, local, gemini, logs, _ = make_local_session([lambda m, c: [chunk("錯")]], [lambda m, c: [chunk("好的。")]])
        claude_on([down])
        try:
            await s.send_realtime_input(text="嗨")
            out = await collect(s)
        finally:
            textpipe.CLAUDE_ON, textpipe._CLAUDE[:] = False, []
        assert texts(out) == "好的。" and local.calls == []
        assert [k["model"] for e, k in logs if e == "llm_fallback"] == [textpipe.CLAUDE]
    asyncio.run(go())


def test_menu_claude_unloads_the_local_brain_and_reports_claude(monkeypatch):
    pins, sent = [], []
    monkeypatch.setattr(S, "local_brain", lambda path="/health", body=None:
                        pins.append(body) or {"pinned": "gemini", "brain": None})

    async def send(m):
        sent.append(m)

    async def no_sleep(_):
        return None
    monkeypatch.setattr(S, "send", send)
    monkeypatch.setattr(S, "log", lambda e, **k: None)  # never the real service log
    monkeypatch.setattr(S.asyncio, "sleep", no_sleep)
    try:
        asyncio.run(S.set_preset("claude"))
        assert pins[0] == {"brain": "gemini"} and textpipe.CLAUDE_ON and textpipe.LOCAL_OFF
        assert {m["preset"] for m in sent if m["type"] == "models"} == {"claude"}
        assert not [m for m in sent if m["type"] == "notice"]
        asyncio.run(S.set_preset("gemini"))
        assert not textpipe.CLAUDE_ON and sent[-1]["preset"] == "gemini"
    finally:
        textpipe.CLAUDE_ON, textpipe.LOCAL_OFF = False, False


def test_late_result_of_a_closed_call_is_text_not_another_calls_result():
    m = C.messages([user(T(text="派工")), model(call("dispatch_worker", "c1")), user(T(text="  ")), user(T(text="好了嗎")),
                    model(T(text="\n"), call("check_status", "c2")), user(result("dispatch_worker", "c1", ok=1))])
    assert m[3]["content"] == [m[3]["content"][0]] and m[3]["content"][0]["id"] == "c2"  # the "\n" text is gone
    last = m[4]["content"]
    assert last[0]["tool_use_id"] == "c2" and "還在跑" in last[0]["content"]
    assert last[1]["type"] == "text" and "dispatch_worker" in last[1]["text"]
    assert all(b.get("text", "x").strip() for x in m for b in x["content"])
