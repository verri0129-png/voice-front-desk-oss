"""Text pipeline (textpipe.py, clauses.sentence_cut, pace.py): VAD, whole-sentence cutting, speed evening, and the
TextSession stand-in for a Live session driven by a fake model. No network, no models."""
import asyncio
import time
import os
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import numpy as np
from google.genai import types

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import clauses  # noqa: E402
import pace  # noqa: E402
import textpipe  # noqa: E402
from brain.breaker import Breaker  # noqa: E402

SR = 16000


def pcm(x) -> bytes:
    return (np.clip(x, -1, 1) * 32767).astype("<i2").tobytes()


def tone(sec: float, amp: float = 0.1, wobble: float = 0.5) -> bytes:
    """Voice-like: a tone whose loudness varies (like syllables), so it is not 'steady noise'."""
    t = np.arange(int(sec * SR)) / SR
    return pcm(amp * np.sin(2 * np.pi * 220 * t) * (1 - wobble + wobble * np.abs(np.sin(2 * np.pi * 3 * t))))


def silence(sec: float) -> bytes:
    return bytes(int(sec * SR) * 2)


def run_vad(chunks: list[bytes]):
    v, ev = textpipe.Vad(), []
    for c in chunks:
        ev += v.feed(c)
    return ev


# ---- sentence_cut -------------------------------------------------------------------------------------------------
def test_sentence_cut_whole_sentences():
    s = "好～我幫你看一下，現在有三個工作在跑。還有一個在等你回答。"
    assert s[:clauses.sentence_cut(s)] == "好～我幫你看一下，現在有三個工作在跑。"


def test_sentence_cut_waits_without_end():
    assert clauses.sentence_cut("好～我幫你看一下，現在有") == 0


def test_sentence_cut_short_sentence_joins_next():
    s = "嗯。我幫你查一下喔。"
    assert s[:clauses.sentence_cut(s)] == s  # "嗯。" is under MIN_SENT, so it goes with the next sentence


def test_sentence_cut_closers_stay_with_sentence():
    s = "他說「好啦。」然後走了。"
    assert s[:clauses.sentence_cut(s)] == "他說「好啦。」"


def test_sentence_cut_long_without_end_cuts_at_comma():
    s = "這是一段很長很長的話，" * 6
    c = clauses.sentence_cut(s)
    assert 0 < c <= clauses.MAX_SENT and s[c - 1] == "，"


def test_first_comma_cut_needs_five_chars_and_no_earlier_end():
    assert clauses.first_comma_cut("好，我幫你看一下，現在有三個。") == len("好，我幫你看一下，")  # "好，" is under 5
    assert clauses.first_comma_cut("好～週末嘛，人家覺得，") == len("好～週末嘛，")
    assert clauses.first_comma_cut("好呀。我幫你看一下，現在有") == 0  # a sentence end comes first
    assert clauses.first_comma_cut("我幫你看") == 0


# ---- pace ---------------------------------------------------------------------------------------------------------
def test_units_counts_cjk_english_digits():
    assert pace.units("好，Claude 3 個。") == 1 + 2 + 1 + 1


def test_factor_within_tolerance_is_one():
    assert pace.factor_for(pace.TARGET * 1.03) == 1.0


def test_factor_clamped():
    assert pace.factor_for(pace.TARGET * 4) == pace.MIN_FACTOR
    assert pace.factor_for(pace.TARGET / 4) == pace.MAX_FACTOR


def test_factor_unmeasurable_is_one():
    assert pace.factor_for(None) == 1.0


def test_even_out_speeds_up_slow_clause():
    text = "好呀那我們週末一起去看展覽你來決定時間就好囉"  # 21 units
    n = 24000 * 8  # 8 s of "speech": 2.6 units/s, far below the target
    a = (0.1 * np.sin(np.arange(n) * 0.05)).astype("float32")
    b, info = pace.even_out(text, a, 24000)
    assert info["factor"] > 1.2 and 0.6 * n < b.size < 0.9 * n


# ---- Vad ----------------------------------------------------------------------------------------------------------
def test_vad_speech_ends_after_silence():
    ev = run_vad([silence(0.5), tone(1.2), silence(textpipe.VAD_END_S + 0.5)])
    assert [e[0] for e in ev] == ["start", "end"]
    _, audio, reject, voiced = ev[1]
    assert reject is None and voiced > 1.0 and len(audio) > 1.2 * SR * 2


def test_vad_ignores_silence():
    assert run_vad([silence(3)]) == []


def test_vad_rejects_steady_noise():
    hum = pcm(0.05 * np.sin(np.arange(int(1.5 * SR)) * 0.3))  # constant loudness, like a fan
    ev = run_vad([silence(0.3), hum, silence(textpipe.VAD_END_S + 0.5)])
    assert ev[-1][2] == "steady_noise"


def test_vad_rejects_click():
    ev = run_vad([silence(0.3), tone(0.1, amp=0.3, wobble=0), silence(textpipe.VAD_END_S + 0.5)])
    assert not ev or ev[-1][2] == "short"


def test_vad_removes_pop():
    pop = pcm(np.concatenate([np.zeros(800), 0.9 * np.ones(800), np.zeros(800)]))
    ev = run_vad([silence(0.3), pop, silence(textpipe.VAD_END_S + 0.5)])
    assert not [e for e in ev if e[0] == "start"]


def test_vad_independent_of_chunking():
    whole = silence(0.4) + tone(1.0) + silence(textpipe.VAD_END_S + 0.5)
    a = run_vad([whole])
    b = run_vad([whole[i:i + 3333] for i in range(0, len(whole), 3333)])
    assert [e[0] for e in a] == [e[0] for e in b] and abs(a[1][3] - b[1][3]) < 0.1


# ---- TextSession --------------------------------------------------------------------------------------------------
def chunk(text=None, call=None, usage=None):
    parts = []
    if text:
        parts.append(types.Part(text=text))
    if call:
        parts.append(types.Part(function_call=types.FunctionCall(name=call[0], args=call[1], id=None)))
    return NS(candidates=[NS(content=NS(parts=parts), grounding_metadata=None)], usage_metadata=usage)


class FakeModels:
    def __init__(self, script):
        self.script, self.calls = script, []  # script: callables (model, contents) -> list of chunks / sleep seconds
        self.configs = []

    async def generate_content_stream(self, model, contents, config, **kw):
        self.calls.append((model, list(contents)))
        self.kw = getattr(self, "kw", []) + [kw]
        self.configs.append(config)
        items = self.script[min(len(self.calls) - 1, len(self.script) - 1)](model, contents)

        async def gen():
            for it in items:
                if isinstance(it, (int, float)):
                    await asyncio.sleep(it)
                elif callable(it):  # an async callable: raise mid-stream
                    await it()
                else:
                    yield it
        return gen()


def make_session(script):
    models = FakeModels(script)
    logs, notes = [], []
    s = textpipe.TextSession(client=NS(aio=NS(models=models)), hist=[], system="sys", tools=[], asr=None,
                             log=lambda e, **k: logs.append((e, k)), notify=notes.append, turn={})
    return s, models, logs, notes


async def collect(s, turns=1, timeout=3):
    out = []

    async def run():
        n = 0
        async for m in s.receive():
            out.append(m)
            if m.server_content and m.server_content.turn_complete:
                n += 1
                if n >= turns:
                    return
    await asyncio.wait_for(run(), timeout)
    return out


def texts(msgs):
    return "".join(m.server_content.output_transcription.text for m in msgs
                   if m.server_content and m.server_content.output_transcription)


def test_typed_text_gets_streamed_answer():
    async def go():
        usage = NS(prompt_token_count=10, candidates_token_count=3, thoughts_token_count=None, total_token_count=13)
        s, models, _, _ = make_session([lambda m, c: [chunk("好～"), chunk("我在喔。", usage=usage)]])
        await s.send_realtime_input(text="哈囉")
        out = await collect(s)
        assert texts(out) == "好～我在喔。"
        u = out[-1].usage_metadata  # the field names server.send_usage reads (Live's), not generate_content's
        assert (u.prompt_token_count, u.response_token_count) == (10, 3)
        assert models.calls[0][0] == textpipe.MODEL
        assert [c.role for c in s.hist] == ["user", "model"]
        assert s.turn["sentence_mode"] is True
    asyncio.run(go())


def test_every_reply_gets_the_time_now_in_its_system_prompt():
    """flash-lite called check_time before every answer; the time now rides on each reply."""
    async def go():
        s, models, _, _ = make_session([lambda m, c: [chunk("好。")]])
        ticks = iter(["（10:44）", "（10:45）"])
        s.clock = lambda: next(ticks)
        await s.send_realtime_input(text="嗨")
        await collect(s)
        await s.send_realtime_input(text="再一次")
        await collect(s)
        assert [c.system_instruction for c in models.configs] == ["sys（10:44）", "sys（10:45）"]
    asyncio.run(go())


def test_slow_first_chunk_retries_the_same_model():
    async def go():
        old, textpipe.FIRST_TOKEN_S = textpipe.FIRST_TOKEN_S, 0.2
        try:
            s, models, logs, _ = make_session([lambda m, c: [10, chunk("慢")], lambda m, c: [chunk("好的。")]])
            await s.send_realtime_input(text="嗨")
            out = await collect(s)
        finally:
            textpipe.FIRST_TOKEN_S = old
        assert texts(out) == "好的。"
        assert [m for m, _ in models.calls] == [textpipe.MODEL, textpipe.MODEL]
        assert any(e == "llm_fallback" for e, _ in logs)
    asyncio.run(go())


def test_both_tries_fail_says_the_fixed_line():
    async def go():
        def boom(model, contents):
            raise RuntimeError("down")
        s, models, logs, _ = make_session([boom])
        await s.send_realtime_input(text="嗨")
        out = await collect(s)
        assert texts(out) == textpipe.FAIL_LINE
        assert [m for m, _ in models.calls] == [textpipe.MODEL, textpipe.MODEL]
        assert any(e == "llm_failed" for e, _ in logs)
    asyncio.run(go())


def test_force_tool_makes_only_that_reply_a_function_call():
    """server.py sets turn["force_tool"] when it sends UNGROUNDED: flash-lite answered that notice in words twice."""
    async def go():
        def step(model, contents):
            if contents[-1].parts[0].function_response is None:
                return [chunk(call=("check_time", {}))]
            return [chunk("現在三點。")]
        s, models, _, _ = make_session([step, step])
        s.turn["force_tool"] = True
        await s.send_realtime_input(text="[系統通知] 你剛剛沒有呼叫任何工具")
        out = await collect(s)
        fc = out[-2].tool_call.function_calls[0]
        await s.send_tool_response(function_responses=[types.FunctionResponse(
            id=fc.id, name="check_time", response={"time": "15:00"})])
        await collect(s)
        modes = [c.tool_config.function_calling_config.mode if c.tool_config else None for c in models.configs]
        assert modes == [types.FunctionCallingConfigMode.ANY, None]
        assert "force_tool" not in s.turn
    asyncio.run(go())


def test_tool_call_round_trip():
    async def go():
        def step(model, contents):
            if contents[-1].parts[0].function_response is None:
                return [chunk(call=("check_time", {}))]
            return [chunk("現在三點。")]
        s, _, _, _ = make_session([step, step])
        await s.send_realtime_input(text="幾點")
        out = await collect(s)
        fcs = out[-2].tool_call.function_calls
        assert fcs[0].name == "check_time" and out[-1].server_content.turn_complete
        await s.send_tool_response(function_responses=[types.FunctionResponse(id=fcs[0].id, name="check_time",
                                                                              response={"ok": True})])
        out2 = await collect(s)
        assert texts(out2) == "現在三點。"
        assert [c.role for c in s.hist] == ["user", "model", "user", "model"]
        fr = s.hist[2].parts[0].function_response
        assert fr.name == "check_time" and fr.response == {"ok": True}
    asyncio.run(go())


def test_tool_result_waiting_on_speech_is_answered_when_that_speech_is_dropped():
    """真機: cancel_worker's answer came in while noise was being heard; the noise was dropped by the gates and
    she never spoke the answer. Once that utterance ends (kept or dropped), the waiting result gets its reply."""
    async def go():
        def step(model, contents):
            if contents[-1].parts[0].function_response is None:
                return [chunk(call=("check_time", {}))]
            return [chunk("現在三點。")]
        s, models, _, _ = make_session([step, step])
        await s.send_realtime_input(text="幾點")
        fcs = (await collect(s))[-2].tool_call.function_calls
        s.asr_busy = 1  # an utterance is being heard (VAD started it)
        await s.send_tool_response(function_responses=[types.FunctionResponse(id=fcs[0].id, name="check_time",
                                                                              response={"ok": True})])
        await asyncio.sleep(0.1)
        assert len(models.calls) == 1  # waits for him
        q = asyncio.Queue()
        q.put_nowait(("drop",))  # that utterance turned out to be noise
        await s._asr_run(q)
        assert texts(await collect(s)) == "現在三點。"
    asyncio.run(go())


def test_typed_interrupts_reply_and_keeps_what_was_said():
    async def go():
        def slow(model, contents):
            return [chunk("第一句。"), 5, chunk("永遠不會到。")]
        s, _, _, _ = make_session([slow, lambda m, c: [chunk("新的回答。")]])
        await s.send_realtime_input(text="說一個長的")
        for _ in range(100):
            await asyncio.sleep(0.02)
            if s.out.qsize():
                break
        await s.send_realtime_input(text="算了")
        out = await collect(s, turns=2)
        assert texts(out) == "第一句。新的回答。"
        assert [c.role for c in s.hist] == ["user", "model", "user", "model"]
        assert s.hist[1].parts[0].text == "第一句。"
    asyncio.run(go())


def test_context_only_content_does_not_answer():
    async def go():
        s, models, _, _ = make_session([lambda m, c: [chunk("收到。")]])
        await s.send_client_content(turns=[types.Content(role="user", parts=[types.Part(text="（背景）")])],
                                    turn_complete=False)
        await asyncio.sleep(0.1)
        assert models.calls == [] and s.hist[-1].parts[0].text == "（背景）"
        await s.send_realtime_input(text="問題")
        await collect(s)
        assert len(models.calls[0][1]) == 1 and len(models.calls[0][1][0].parts) == 2  # merged into one user turn
    asyncio.run(go())


def test_history_trim_keeps_user_turn_first():
    s, *_ = make_session([lambda m, c: []])
    for i in range(textpipe.MAX_CONTENTS + 10):
        s.hist.append(types.Content(role="user" if i % 2 == 0 else "model", parts=[types.Part(text=str(i))]))
    s._trim()
    assert len(s.hist) <= textpipe.MAX_CONTENTS and s.hist[0].role == "user"


def test_fix_text_traditional_and_claude():
    assert textpipe.fix_text("你好，我想问一下 cloud code 的进度") == "你好，我想問一下 Claude code 的進度"


def test_request_never_ends_with_a_model_turn():
    """flash-lite answered 400 "ending with a model turn" → 4–10 s on the fallback model."""
    s, _, logs, _ = make_session([])
    s.hist = [textpipe.types.Content(role="user", parts=[textpipe.types.Part(text="找一下")]),
              textpipe.types.Content(role="model", parts=[textpipe.types.Part(
                  function_call=textpipe.types.FunctionCall(id="x", name="find_notes", args={}))])]
    c = s._sendable()
    assert c[-1].role == "user" and c[-1].parts[0].function_response.id == "x"
    assert len(s.hist) == 2 and any(e == "hist_ends_model" for e, _ in logs)  # the real history is untouched
    s.hist = s.hist[:1] + [textpipe.types.Content(role="model", parts=[textpipe.types.Part(text="好")])]
    assert s._sendable()[-1].role == "user"
    s.hist = s.hist[:1]
    assert s._sendable() == s.hist


def test_tool_result_and_next_sentence_go_in_separate_user_turns():
    """The shape that made flash-lite answer 400 on 遠端機: model[call] user[fr,text]. Only the sent copy is split."""
    t = textpipe.types
    fr = t.Part(function_response=t.FunctionResponse(id="x", name="check_time", response={"ok": True}))
    s, _, _, _ = make_session([])
    s.hist = [t.Content(role="user", parts=[t.Part(text="幾點")]),
              t.Content(role="model", parts=[t.Part(function_call=t.FunctionCall(id="x", name="check_time", args={}))]),
              t.Content(role="user", parts=[fr, t.Part(text="你那個聲")])]
    sent = s._sendable()
    assert [c.role for c in sent] == ["user", "model", "user", "user"]
    assert sent[2].parts[0].function_response and sent[3].parts[0].text == "你那個聲"
    assert len(s.hist[2].parts) == 2


# ---- local brain first, Gemini as the fallback ---------------------------------------
def make_local_session(local_script, gemini_script):
    local, gemini = FakeModels(local_script), FakeModels(gemini_script)
    textpipe.BREAKER = Breaker()  # process-wide in the service: a fresh one per test
    logs, notes = [], []
    s = textpipe.TextSession(client=NS(aio=NS(models=gemini)), hist=[], system="sys", tools=[], asr=None,
                             log=lambda e, **k: logs.append((e, k)), notify=notes.append, turn={},
                             local=NS(aio=NS(models=local)))
    return s, local, gemini, logs, notes


def test_local_brain_answers_first():
    async def go():
        s, local, gemini, logs, _ = make_local_session([lambda m, c: [chunk("現在九點喔。")]], [lambda m, c: [chunk("錯")]])
        await s.send_realtime_input(text="現在幾點")
        out = await collect(s)
        assert texts(out) == "現在九點喔。"
        assert len(local.calls) == 1 and gemini.calls == []
        assert ("local" in [k.get("model") for e, k in logs if e == "llm_first"])
    asyncio.run(go())


def test_local_brain_down_gemini_answers():
    async def go():
        def down(m, c):
            raise ConnectionRefusedError("brain down")
        s, _, gemini, logs, notes = make_local_session([down], [lambda m, c: [chunk("好的。")]])
        await s.send_realtime_input(text="嗨")
        out = await collect(s)
        assert texts(out) == "好的。"
        assert [m for m, _ in gemini.calls] == [textpipe.MODEL]
        fb = [k for e, k in logs if e == "brain_fallback"]
        assert fb and fb[0]["reason"] == "down"
        assert notes == []
    asyncio.run(go())


def test_local_brain_slow_gemini_answers():
    async def go():
        old, textpipe.LOCAL_FIRST_S = textpipe.LOCAL_FIRST_S, 0.2
        try:
            s, _, gemini, logs, _ = make_local_session([lambda m, c: [10, chunk("慢")]], [lambda m, c: [chunk("好的。")]])
            await s.send_realtime_input(text="嗨")
            out = await collect(s)
        finally:
            textpipe.LOCAL_FIRST_S = old
        assert texts(out) == "好的。"
        assert [k["reason"] for e, k in logs if e == "brain_fallback"] == ["timeout"]
    asyncio.run(go())


def test_local_timeout_trips_and_next_turn_goes_straight_to_gemini():
    async def go():
        old, textpipe.LOCAL_FIRST_S = textpipe.LOCAL_FIRST_S, 0.2
        duty = []
        old_duty, textpipe.ON_DUTY = textpipe.ON_DUTY, lambda: duty.append(textpipe.BREAKER.state)
        try:
            s, local, gemini, logs, _ = make_local_session([lambda m, c: [10, chunk("慢")]],
                                                           [lambda m, c: [chunk("好的。")]] * 2)
            await s.send_realtime_input(text="嗨")
            await collect(s)
            await s.send_realtime_input(text="再一次")
            out = await collect(s)
        finally:
            textpipe.LOCAL_FIRST_S, textpipe.ON_DUTY = old, old_duty
        assert texts(out) == "好的。" and len(local.calls) == 1 and len(gemini.calls) == 2
        assert [k["reason"] for e, k in logs if e == "brain_trip"] == ["timeout"]
        assert duty == ["tripped"]
    asyncio.run(go())


def test_local_503_while_loading_does_not_trip():
    async def go():
        def loading(m, c):
            raise NS503()
        s, local, gemini, logs, _ = make_local_session([loading, loading], [lambda m, c: [chunk("好的。")]] * 2)
        for t in ("嗨", "再一次"):
            await s.send_realtime_input(text=t)
            await collect(s)
        assert len(local.calls) == 2
        assert not [e for e, _ in logs if e == "brain_trip"]
    asyncio.run(go())


class NS503(Exception):
    status = 503


def test_local_brain_fails_after_speaking_does_not_switch():
    async def go():
        def half(m, c):
            async def boom():
                raise RuntimeError("local llm: died")
            return [chunk("好～我"), boom]
        s, _, gemini, logs, _ = make_local_session([half], [lambda m, c: [chunk("錯")]])
        await s.send_realtime_input(text="嗨")
        out = await collect(s)
        assert texts(out) == "好～我"
        assert gemini.calls == []
        assert any(e == "llm_failed" for e, _ in logs)
    asyncio.run(go())


# ---- she stays quiet  ----------------------------------------------------------------
def silent_chunk(reason="tool"):
    return NS(candidates=[NS(content=NS(parts=[]), grounding_metadata=None)], usage_metadata=None, silent=reason)


def test_silent_turn_says_nothing_and_keeps_turns_apart():
    async def go():
        s, local, gemini, logs, _ = make_local_session(
            [lambda m, c: [silent_chunk("gate")], lambda m, c: [chunk("好～我在。")]], [lambda m, c: [chunk("錯")]])
        await s.send_realtime_input(text="阿明，等一下提醒我買牛奶")
        out = await collect(s)
        assert texts(out) == ""
        assert not any(m.tool_call for m in out)
        assert any(m.server_content and m.server_content.turn_complete for m in out)
        assert [k["reason"] for e, k in logs if e == "llm_silent"] == ["gate"]
        assert [c.role for c in s.hist] == ["user", "model"]  # the next sentence does not merge into the side talk
        assert s.hist[-1].parts[0].text == textpipe.SILENT_MARK
        await s.send_realtime_input(text="小妹妳在嗎")
        out = await collect(s)
        assert texts(out) == "好～我在。"
        assert gemini.calls == []
    asyncio.run(go())


def test_local_client_drops_the_tool_name_from_words():
    import localllm
    assert localllm.clean_words("好～stay_silent") == "好～"
    assert localllm.clean_words("stay_silent") == ""
    assert localllm.clean_words("我在喔。") == "我在喔。"
    assert localllm.SILENT_MARK == textpipe.SILENT_MARK


# ---- only spoken input goes through the gate  ----------------------------------------
def test_only_speech_asks_the_local_brain_to_gate():
    async def go():
        s, local, gemini, _, _ = make_local_session([lambda m, c: [chunk("好。")]], [lambda m, c: [chunk("錯")]])
        await s._heard("阿明，等一下提醒我買牛奶", 0.0, 0.0)
        await collect(s)
        await s.send_realtime_input(text="阿明，等一下提醒我買牛奶")
        await collect(s)
        assert [k.get("gate") for k in local.kw] == [True, False]
        assert getattr(gemini, "kw", []) == []
    asyncio.run(go())


def test_the_answer_to_a_confirm_question_goes_to_gemini():
    """the local brain asked "派 Qwen …，這樣可以嗎？", heard "好。", and chatted instead of dispatching."""
    async def go():
        t = textpipe.types
        s, local, gemini, logs, _ = make_local_session([lambda m, c: [chunk("錯")]] * 2, [lambda m, c: [chunk("派好了。")]])
        s.hist.extend([
            t.Content(role="user", parts=[t.Part(text="叫 Qwen 說 hello")]),
            t.Content(role="model", parts=[t.Part(function_call=t.FunctionCall(id="x", name="dispatch_worker", args={}))]),
            t.Content(role="user", parts=[t.Part(function_response=t.FunctionResponse(
                id="x", name="dispatch_worker", response={"ok": False, "needs_confirm": True}))]),
            t.Content(role="model", parts=[t.Part(text="要派 Qwen 說 hello，可以嗎？")])])
        await s.send_realtime_input(text="好。")
        assert texts(await collect(s)) == "派好了。"
        assert local.calls == []
        await s.send_realtime_input(text="謝謝")  # the turn after that is the local brain's again
        await collect(s)
        assert len(local.calls) == 1
    asyncio.run(go())


class FakeAsrProc:
    def __init__(self, exits=False):
        self.returncode, self.killed = (1 if exits else None), False

    def kill(self):
        self.killed, self.returncode = True, -9

    async def wait(self):
        while self.returncode is None:
            await asyncio.sleep(0.01)
        return self.returncode


def fake_asr(monkeypatch, broken=(), backend="octo"):
    """AsrClient whose start makes a fake process: ready at once, or (backend in `broken`) exits at once."""
    a = textpipe.AsrClient(lambda e, **k: None, backend=backend)
    started = []

    async def fake_start():
        started.append(a.backend)
        a.ready.clear()
        a.proc = FakeAsrProc(exits=a.backend in broken)
        if a.backend not in broken:
            a.ready.set()
    monkeypatch.setattr(a, "start", fake_start)
    return a, started


def test_asr_defaults_to_qwen():
    assert textpipe.AsrClient(lambda e, **k: None).backend == (os.environ.get("DUPLEX_ASR_BACKEND") or "qwen")


def test_asr_start_keeps_octo_when_it_comes_up(monkeypatch):
    async def go():
        a, started = fake_asr(monkeypatch)
        await a.start_or_fall_back(ready_s=2)
        assert started == ["octo"] and a.backend == "octo"
    asyncio.run(go())


def test_asr_start_falls_back_to_qwen_when_octo_exits(monkeypatch):
    """OctoASR broken (not installed, load failure): asr_server exits → Qwen3-ASR, so she still hears."""
    async def go():
        a, started = fake_asr(monkeypatch, broken={"octo"})
        await a.start_or_fall_back(ready_s=2)
        assert started == ["octo", "qwen"] and a.backend == "qwen" and a.ready.is_set()
    asyncio.run(go())


def test_asr_start_falls_back_when_octo_never_gets_ready(monkeypatch):
    async def go():
        a, started = fake_asr(monkeypatch)
        real = a.start

        async def hang_for_octo():
            await real()
            if a.backend == "octo":
                a.ready.clear()  # running but never 就緒
        monkeypatch.setattr(a, "start", hang_for_octo)
        await a.start_or_fall_back(ready_s=0.1)
        assert started == ["octo", "qwen"] and a.backend == "qwen"
    asyncio.run(go())


def test_no_looking_after_she_already_answered():
    """she answered, then (pushed to ground it) called check_status; 「我看一下喔～」 came after her answer."""
    from google.genai import types
    s, _, _, _ = make_session([lambda m, c: [chunk(call=("check_status", {}))]])
    s.hist[:] = [types.Content(role="user", parts=[types.Part(text="這個處理完了嗎")]),
                 types.Content(role="model", parts=[types.Part(text="它說已經更新了。")])]
    assert textpipe._spoke_since_user(s.hist)
    s.hist.append(types.Content(role="user", parts=[types.Part(text="哦")]))
    assert not textpipe._spoke_since_user(s.hist)
    s.hist[-1:] = [types.Content(role="model", parts=[types.Part(text=textpipe.LOOKING)])]
    assert textpipe._spoke_since_user(s.hist)  # the real answer before it still counts


def test_slow_lookup_says_looking_first_fast_tool_does_not():
    async def go():
        s, _, _, _ = make_session([lambda m, c: [chunk(call=("check_status", {}))]])
        await s.send_realtime_input(text="現在有什麼工作")
        out = await collect(s)
        assert texts(out) == textpipe.LOOKING and out[-2].tool_call.function_calls[0].name == "check_status"
        assert s.hist[1].parts[0].text == textpipe.LOOKING  # in the conversation: she said it
        s2, _, _, _ = make_session([lambda m, c: [chunk(call=("check_time", {}))]])
        await s2.send_realtime_input(text="幾點")
        assert texts(await collect(s2)) == ""
    asyncio.run(go())


def test_tool_result_images_go_into_the_history():
    """look_at_screen: the screenshot is part of the function response the model reads."""
    from google.genai import types
    async def go():
        s, _, _, _ = make_session([lambda m, c: [chunk(call=("look_at_screen", {}))], lambda m, c: [chunk(text="看到了")]])
        await s.send_realtime_input(text="看螢幕")
        out = await collect(s)
        call = out[-2].tool_call.function_calls[0]
        await s.send_tool_response(function_responses=[types.FunctionResponse(id=call.id, name=call.name, response={"ok": True},
            parts=[types.FunctionResponsePart(inline_data=types.FunctionResponseBlob(mime_type="image/png", data=b"PNG"))])])
        await collect(s)
        frs = [p.function_response for c in s.hist for p in c.parts or [] if p.function_response]
        assert frs[-1].parts[0].inline_data.data == b"PNG"
    asyncio.run(go())


def test_a_turn_with_an_image_goes_to_gemini():
    """the local brain cannot see images, so the reply that reads a screenshot
    (look_at_screen's result) or a pasted picture is Gemini's; the next plain turn is the local brain's again."""
    async def go():
        t = textpipe.types
        s, local, gemini, _, _ = make_local_session([lambda m, c: [chunk(call=("look_at_screen", {}))], lambda m, c: [chunk("好")]],
                                                    [lambda m, c: [chunk("畫面上開著 Finder。")]])
        await s.send_realtime_input(text="看一下我的螢幕")
        out = await collect(s)
        call = out[-2].tool_call.function_calls[0]
        await s.send_tool_response(function_responses=[t.FunctionResponse(id=call.id, name=call.name, response={"ok": True},
            parts=[t.FunctionResponsePart(inline_data=t.FunctionResponseBlob(mime_type="image/png", data=b"PNG"))])])
        assert texts(await collect(s)) == "畫面上開著 Finder。"
        assert len(local.calls) == 1 and len(gemini.calls) == 1
        # the call was the local brain's (no thought_signature): Gemini 3 answers 400 to a current-turn call without one
        sent_calls = [p for c in gemini.calls[0][1] for p in c.parts or [] if p.function_call]
        assert sent_calls and all(p.thought_signature for p in sent_calls)
        await s.send_realtime_input(text="謝謝")
        await collect(s)
        assert len(local.calls) == 2
    asyncio.run(go())


def test_a_question_left_open_by_a_tool_call_is_named_with_the_next_one():
    """on 7870: 「demo Workflow 那個對話進行到哪了？」 → check_status; 「額度還剩多少？」 came before her answer and
    she answered only the quota. The new input reminds her of the open question."""
    async def go():
        s, gemini, _, _ = make_session([lambda m, c: [chunk(call=("check_status", {}))], lambda m, c: [chunk(text="demo 在跑；額度剩一半。")],
                                        lambda m, c: [chunk(text="不客氣")]])
        await s.send_realtime_input(text="demo 那個對話進行到哪了？")
        await collect(s)
        await s.send_realtime_input(text="額度還剩多少？")
        await collect(s)
        last_user = [p.text for p in gemini.calls[1][1][-1].parts if p.text]
        assert any("demo 那個對話進行到哪了？" in t and "前一句" in t for t in last_user), last_user
        await s.send_realtime_input(text="謝謝")  # after a real answer nothing is added
        await collect(s)
        assert not any("前一句" in (p.text or "") for p in gemini.calls[-1][1][-1].parts)
    asyncio.run(go())


# ----  監看找到的 bug---------------------------------------------------------------------
def test_gemini_brain_does_not_ask_the_local_brain_first():
    async def go():
        s, local, gemini, logs, _ = make_local_session([lambda m, c: [chunk("錯")]], [lambda m, c: [chunk("好的。")]])
        textpipe.LOCAL_OFF = True
        try:
            await s.send_realtime_input(text="嗨")
            out = await collect(s)
        finally:
            textpipe.LOCAL_OFF = False
        assert texts(out) == "好的。" and local.calls == []
        assert not [e for e, _ in logs if e == "brain_fallback"]
    asyncio.run(go())


def test_timeout_then_quota_error_retries_once_then_fixed_line():
    """a timeout followed by 429 — one model, one unhurried retry, then the fixed line (no third try)."""
    async def go():
        def answer(m, c):
            if len(gemini.calls) == 1:
                return [5]  # no first word in time
            raise RuntimeError("429 Too Many Requests")
        s, gemini, _, _ = make_session([answer])
        old, textpipe.FIRST_TOKEN_S = textpipe.FIRST_TOKEN_S, 0.2
        try:
            await s.send_realtime_input(text="嗨")
            out = await collect(s, timeout=5)
        finally:
            textpipe.FIRST_TOKEN_S = old
        assert texts(out) == textpipe.FAIL_LINE
        assert [m for m, _ in gemini.calls] == [textpipe.MODEL, textpipe.MODEL]
    asyncio.run(go())


def test_an_unfinished_sentence_waits_for_the_rest():
    assert textpipe.UNFINISHED.search("我要把 Claude Code 修改成……")
    assert textpipe.UNFINISHED.search("然後。")
    assert not textpipe.UNFINISHED.search("你是不是宕機了？")
    assert not textpipe.UNFINISHED.search("嗯。")

    async def go():
        s, gemini, logs, _ = make_session([lambda m, c: [chunk("好。")]])
        old, textpipe.HOLD_S = textpipe.HOLD_S, 0.3
        try:
            await s._heard("我要把 Claude Code 修改成……", 0, 0)
            assert gemini.calls == [] and ("hold_unfinished" in [e for e, _ in logs])
            await s._heard("只顯示剩下的額度。", 0, 0)  # the rest came: one message, answered once
            await collect(s)
            await asyncio.sleep(0.5)
        finally:
            textpipe.HOLD_S = old
        assert len(gemini.calls) == 1
        said = "".join(p.text or "" for c in gemini.calls[0][1] if c.role == "user" for p in c.parts)
        assert "修改成……只顯示剩下的額度" in said
    asyncio.run(go())


def test_an_unfinished_sentence_is_answered_after_the_wait():
    async def go():
        s, gemini, _, _ = make_session([lambda m, c: [chunk("你說。")]])
        old, textpipe.HOLD_S = textpipe.HOLD_S, 0.2
        try:
            await s._heard("然後。", 0, 0)
            out = await collect(s, timeout=3)
        finally:
            textpipe.HOLD_S = old
        assert texts(out) == "你說。" and len(gemini.calls) == 1
    asyncio.run(go())


def test_ear_gate_drops_her_echo_and_no_speech_markers():
    """eargate on _heard — her own sentence heard back while she plays, and NO_SPEECH, never reach the model."""
    async def go():
        s, models, logs, _ = make_session([lambda m, c: [chunk("好的。")]])
        now = time.time()
        s.echo = lambda: [("可以啊，你想聊什麼？", now - 2, now + 1)]
        await s._heard("可以啊你想聊什麼", now, now, None, now - 1)
        await s._heard("NO_SPEECH", 0.0, 0.0)
        await asyncio.sleep(0.2)
        assert models.calls == []
        assert [k["reason"] for e, k in logs if e == "ear_gate_drop"] == ["echo", "no_speech"]
        assert s.hist == []
    asyncio.run(go())


def test_speaker_gate_drops_voices_that_are_not_his():
    """noise and other voices became turns. With a voiceprint, a sentence that does not sound like him never
    reaches the model; his own sentence goes on; no voiceprint (None) lets everything through."""
    async def go():
        s, models, logs, _ = make_session([lambda m, c: [chunk("好的。")]])
        scores = {"喵。": (False, 0.08), "幫我查天氣": (True, 0.52), "嗯好": None, "壞掉": RuntimeError("embed")}

        async def speaker(audio):
            r = scores[audio.decode()]
            if isinstance(r, Exception):
                raise r
            return r
        s.speaker = speaker
        for text in ("喵。", "幫我查天氣", "嗯好", "壞掉"):
            await s._heard(text, 0.0, 0.0, audio=text.encode())
        await asyncio.sleep(0.2)
        assert [k["reason"] for e, k in logs if e == "ear_gate_drop"] == ["not_user"]
        assert [(k["ok"], k["score"]) for e, k in logs if e == "speaker_check"] == [(False, 0.08), (True, 0.52)]
        assert "喵" not in str(s.hist)
        assert "幫我查天氣" in str(s.hist)
        assert [e for e, _ in logs if e == "speaker_check_error"] == ["speaker_check_error"]
    asyncio.run(go())


def test_forced_tool_reply_skips_the_local_brain():
    """The local brain ignores tool_config: the UNGROUNDED reply goes to Gemini, which honours mode ANY."""
    async def go():
        s, local, gemini, _, _ = make_local_session([lambda m, c: [chunk("我來查看一下：")]],
                                                    [lambda m, c: [chunk(call=("check_status", {}))]])
        s.turn["force_tool"] = True
        await s.send_realtime_input(text="[系統通知] 你剛剛沒有呼叫工具")
        await collect(s)
        assert local.calls == [] and len(gemini.calls) == 1
    asyncio.run(go())


def test_a_reply_that_repeats_itself_is_cut_and_only_the_first_copy_is_kept():
    """「我來查看/檢查/看看工作欄的對話：」 40+ times; the looped history primed the next reply."""
    loop = ["好的。", "我來查看工作欄的對話：", "我來檢查工作欄的對話：", "我來看看工作欄的對話：",
            "我來查看工作欄的對話：", "我來檢查工作欄的對話：", "我來看看工作欄的對話："] + ["我來查看工作欄的對話："] * 30

    async def go():
        s, local, _, logs, _ = make_local_session([lambda m, c: [chunk(t) for t in loop]], [])
        await s.send_realtime_input(text="最後說什麼")
        out = await collect(s)
        return s, texts(out), logs
    s, said, logs = asyncio.run(go())
    assert said.count("工作欄") <= 5
    assert s.hist[-1].parts[0].text == "好的。我來查看工作欄的對話："
    assert any(e == "llm_loop" for e, _ in logs)


def test_a_numbered_list_is_not_a_loop():
    text = "待你決定：1. 是否加一個自動提醒：12-04 當天通知你。2. 是否不加提醒，到時你自己說。Claude 建議加提醒。"
    assert textpipe.TextSession._loop_cut(text) is None
