"""Protocol test against a RUNNING service (real Gemini Live + real voicebase). Marked `live`: skipped unless DUPLEX_LIVE=1.

A fake app streams the user's enroll recordings like a mic: several turns in one connection, then two
connections back to back. usage: DUPLEX_LIVE=1 duplex-venv/bin/python -m pytest duplex/tests/test_protocol.py -s
Override the target with DUPLEX_URL (default ws://127.0.0.1:7870/ws). Don't run while the user is talking to it.
"""
import asyncio
import json
import os
import re
import shlex
import time
from pathlib import Path

import aiohttp
import numpy as np
import pytest
import soundfile as sf

URL = os.environ.get("DUPLEX_URL", "ws://127.0.0.1:7870/ws")
HTTP = URL.replace("ws://", "http://").replace("wss://", "https://").removesuffix("/ws")  # same host: /history
HIST_DIR = os.environ.get("DUPLEX_HISTORY")  # the private test server's history dir (set by run_protocol.sh)
ENROLL = sorted((Path.home() / ".local/state/voice-front-desk/enroll").glob("enroll-*.wav"))
SILENCE = np.zeros(1600, np.int16).tobytes()
pytestmark = pytest.mark.skipif(os.environ.get("DUPLEX_LIVE") != "1", reason="set DUPLEX_LIVE=1 (uses Gemini + TTS)")


async def ready(ws) -> None:
    """Wait for `ready`; a `stop` (epoch announcement) or `models` (which brain runs, sent on its own task) may arrive first."""
    while (m := await ws.receive_json(timeout=30))["type"] != "ready":
        assert m["type"] in ("stop", "models"), m


async def one_turn(ws, wav: Path, wait_s: float = 25) -> dict:
    a, sr = sf.read(wav, dtype="int16")
    assert sr == 16000
    for i in range(0, len(a), 1600):
        await ws.send_bytes(a[i:i + 1600].tobytes())
        await asyncio.sleep(0.1)
    t_end = time.time()
    r = {"audio": [], "ai": "", "types": set(), "first_audio_s": None, "error": None}
    deadline = t_end + wait_s
    while time.time() < deadline:
        await ws.send_bytes(SILENCE)  # a live mic keeps streaming
        try:
            m = await ws.receive_json(timeout=0.1)
        except (asyncio.TimeoutError, TypeError):
            continue
        r["types"].add(m["type"])
        if m["type"] == "audio":
            r["audio"].append(m)
            r["first_audio_s"] = r["first_audio_s"] or time.time() - t_end
        elif m["type"] == "error":
            r["error"] = m["text"]
            break
        elif m["type"] == "turn_end":
            deadline = min(deadline, time.time() + 6)  # remaining clauses
    return r


def check(r: dict) -> None:
    assert r["error"] is None, r["error"]
    assert r["audio"], "no voicebase audio for this turn"
    for m in r["audio"]:
        assert m["sr"] == 24000 and m["wav"]
        assert not re.search(r"[^\x00-\x7f一-鿿　-〿＀-￯…]", m["text"]), f"foreign script spoken: {m['text']!r}"
        assert not re.search(r"[软这内为们]", m["text"]), f"simplified spoken: {m['text']!r}"
    assert "ai" not in r["types"], "caption sent before its sentence played (must ride on `audio`)"
    assert all(isinstance(m["turn"], int) for m in r["audio"]), "audio must carry its caption turn"
    assert sum(len(m["text"]) for m in r["audio"]) < 600, "runaway reply"


@pytest.mark.asyncio
async def test_many_turns_one_connection():
    async with aiohttp.ClientSession() as s, s.ws_connect(URL, max_msg_size=0) as ws:
        await ready(ws)
        for wav in ENROLL * 2:  # 8 turns: the receive loop must survive past the first turn_complete
            check(await one_turn(ws, wav))


@pytest.mark.asyncio
@pytest.mark.parametrize("voice", ["sweetb", "lively", "anchor"])
async def test_voice_switch_changes_voice_and_still_speaks(voice):
    async with aiohttp.ClientSession() as s, s.ws_connect(URL, max_msg_size=0) as ws:
        await ready(ws)
        await ws.send_json({"type": "voice", "name": voice})
        check(await one_turn(ws, ENROLL[0]))
        await ws.send_json({"type": "voice", "name": "sweetb"})  # leave the default (sweet-b) for the next test


@pytest.mark.asyncio
async def test_two_connections_back_to_back():
    for wav in ENROLL[:2]:
        async with aiohttp.ClientSession() as s, s.ws_connect(URL, max_msg_size=0) as ws:
            await ready(ws)
            check(await one_turn(ws, wav))
        await asyncio.sleep(1)  # old connection's cleanup runs after this one is gone; next must be unaffected


@pytest.mark.asyncio
async def test_new_connection_takes_over_and_stale_audio_stays_out():
    async with aiohttp.ClientSession() as s:
        old = await s.ws_connect(URL, max_msg_size=0)
        await ready(old)
        new = await s.ws_connect(URL, max_msg_size=0)  # takes over; old must get nothing further
        await ready(new)
        check(await one_turn(new, ENROLL[0]))
        await old.close()
        # the old connection's cleanup must not have cleared the new one: still talking
        check(await one_turn(new, ENROLL[1]))


# --- history on 主機 ---------------------------------------------------------------------------------

async def get_history(s, **q):
    async with s.get(f"{HTTP}/history", params={k: str(v) for k, v in q.items()}) as r:
        assert r.status == 200, await r.text()
        return await r.json()


@pytest.mark.asyncio
async def test_history_expired_file_removed_at_startup_recent_kept():
    async with aiohttp.ClientSession() as s:
        texts = [e["text"] for e in (await get_history(s, limit=500))["entries"]]
    assert "兩天前的紀錄" in texts and "四十天前的紀錄" not in texts
    if HIST_DIR:
        assert len([f for f in os.listdir(HIST_DIR) if f.endswith(".jsonl")]) >= 1
        assert not any("四十天前" in open(os.path.join(HIST_DIR, f)).read() for f in os.listdir(HIST_DIR))


@pytest.mark.asyncio
async def test_history_records_a_voice_turn_and_pages_without_gaps():
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(URL, max_msg_size=0) as ws:
            await ready(ws)
            r = await one_turn(ws, ENROLL[2])
            check(r)
        await asyncio.sleep(1)
        newest = (await get_history(s, limit=500))["entries"]
        turn = r["audio"][0]["turn"]
        mine = [e for e in newest if e["turn"] == turn]
        assert [e["role"] for e in mine] == ["you", "her"], mine
        spoken = "".join(m["text"] for m in r["audio"])
        assert mine[1]["text"].startswith(spoken[:4]), (mine[1]["text"], spoken)
        ids, before = [], None
        while True:  # walk back one entry at a time: no repeats, no gaps
            page = await get_history(s, limit=1, **({"before": before} if before else {}))
            ids = [e["id"] for e in page["entries"]] + ids
            if not page["more"]:
                break
            before = page["entries"][0]["id"]
        assert ids == sorted(set(ids)) and ids == [e["id"] for e in newest]


@pytest.mark.asyncio
async def test_reading_history_does_not_take_over_the_active_connection():
    async with aiohttp.ClientSession() as s, s.ws_connect(URL, max_msg_size=0) as ws:
        await ready(ws)
        for _ in range(3):
            await get_history(s, limit=5)
        stray = []
        try:
            while True:
                stray.append(await ws.receive_json(timeout=1.5))
        except (asyncio.TimeoutError, TypeError):
            pass
        assert not [m for m in stray if m["type"] in ("stop", "error")], f"reading history disturbed the session: {stray}"
        check(await one_turn(ws, ENROLL[3]))  # the same connection still talks


@pytest.mark.asyncio
async def test_unwritable_history_keeps_talking_and_tells_the_app_once():
    if not HIST_DIR:
        pytest.skip("needs DUPLEX_HISTORY (run via tests/run_protocol.sh)")
    os.chmod(HIST_DIR, 0o500)
    try:
        for f in os.listdir(HIST_DIR):
            os.chmod(os.path.join(HIST_DIR, f), 0o400)
        async with aiohttp.ClientSession() as s, s.ws_connect(URL, max_msg_size=0) as ws:
            await ready(ws)
            r = await one_turn(ws, ENROLL[0])
            check(r)  # she still answers
            assert "notice" in r["types"], "the App must be told that history is paused"
    finally:
        for f in os.listdir(HIST_DIR):
            os.chmod(os.path.join(HIST_DIR, f), 0o600)
        os.chmod(HIST_DIR, 0o700)


@pytest.mark.asyncio
async def test_history_clear_then_empty():
    async with aiohttp.ClientSession() as s:
        async with s.post(f"{HTTP}/history/clear", headers={"X-Counter-Clear": "1"}) as r:
            assert r.status == 200
        page = await get_history(s, limit=500)
        assert page == {"entries": [], "more": False}
        if HIST_DIR:
            assert not [f for f in os.listdir(HIST_DIR) if f.endswith(".jsonl")]


# --- typed messages (text-only replies, typed barge-in) ------------------------------------------------

async def collect(ws, secs: float, stop_on_turn_end: bool = True) -> list[dict]:
    """Receive for up to `secs` while streaming mic silence like a live app; stop shortly after turn_end."""
    out, deadline = [], time.time() + secs
    while time.time() < deadline:
        await ws.send_bytes(SILENCE)
        try:
            m = await ws.receive_json(timeout=0.1)
        except (asyncio.TimeoutError, TypeError):
            continue
        out.append(m)
        if m["type"] == "turn_end" and stop_on_turn_end:
            deadline = min(deadline, time.time() + 2)
    return out


@pytest.mark.asyncio
async def test_typed_message_gets_text_reply_and_no_audio():
    async with aiohttp.ClientSession() as s, s.ws_connect(URL, max_msg_size=0) as ws:
        await ready(ws)
        await ws.send_json({"type": "text", "text": "請用一句話跟我打個招呼。"})
        msgs = await collect(ws, 30)
        types_ = [m["type"] for m in msgs]
        replies = [m for m in msgs if m["type"] == "reply"]
        assert replies and "turn_end" in types_, types_
        assert "audio" not in types_, "a typed turn must not produce any audio"
        assert all(isinstance(m["turn"], int) and m["text"] for m in replies)
        await asyncio.sleep(1)
        newest = (await get_history(s, limit=5))["entries"]
        assert [e["role"] for e in newest[-2:]] == ["typed", "her"], newest
        assert newest[-2]["text"] == "請用一句話跟我打個招呼。"


@pytest.mark.asyncio
async def test_typed_message_while_she_speaks_interrupts_her():
    async with aiohttp.ClientSession() as s, s.ws_connect(URL, max_msg_size=0) as ws:
        await ready(ws)
        a, sr = sf.read(ENROLL[1], dtype="int16")
        for i in range(0, len(a), 1600):
            await ws.send_bytes(a[i:i + 1600].tobytes())
            await asyncio.sleep(0.1)
        first_audio = None
        for _ in range(250):  # wait for her first sentence (she is speaking now)
            await ws.send_bytes(SILENCE)
            try:
                m = await ws.receive_json(timeout=0.1)
            except (asyncio.TimeoutError, TypeError):
                continue
            if m["type"] == "audio":
                first_audio = m
                break
        assert first_audio, "no spoken reply to interrupt"
        await ws.send_json({"type": "text", "text": "等一下，先停，用一句話說你好就好。"})
        msgs = await collect(ws, 35)
        stops = [i for i, m in enumerate(msgs) if m["type"] == "stop" and m["ep"] > first_audio["ep"]]
        assert stops, f"typed message must bump the epoch: {[m['type'] for m in msgs]}"
        after = msgs[stops[0] + 1:]
        assert not [m for m in after if m["type"] == "audio"], "no audio after the typed barge-in (old ep or new)"
        assert [m for m in after if m["type"] == "reply"], "the typed message must get a text reply"


@pytest.mark.asyncio
async def test_voice_turn_after_typed_turn_is_spoken_and_bad_text_is_ignored():
    async with aiohttp.ClientSession() as s, s.ws_connect(URL, max_msg_size=0) as ws:
        await ready(ws)
        await ws.send_json({"type": "text", "text": ""})          # ignored
        await ws.send_json({"type": "text", "text": 12345})       # ignored
        await ws.send_json({"type": "text", "text": "嗨，簡短回我就好。"})
        msgs = await collect(ws, 30)
        assert "reply" in [m["type"] for m in msgs] and "error" not in [m["type"] for m in msgs]
        check(await one_turn(ws, ENROLL[2]))  # speaking afterwards gets a normal spoken answer


@pytest.mark.asyncio
async def test_typed_right_after_speaking_before_she_answers_gets_a_text_reply():
    """You speak, and type before her answer starts: Gemini cuts its pending voice answer (interrupted, empty
    turn_complete) and answers the typed message in the next turn — which must arrive as text, with no audio."""
    async with aiohttp.ClientSession() as s, s.ws_connect(URL, max_msg_size=0) as ws:
        await ready(ws)
        a, sr = sf.read(ENROLL[1], dtype="int16")
        for i in range(0, len(a), 1600):
            await ws.send_bytes(a[i:i + 1600].tobytes())
            await asyncio.sleep(0.1)
        typed_at = None
        msgs = []
        deadline = time.time() + 45
        while time.time() < deadline:
            await ws.send_bytes(SILENCE)
            try:
                m = await ws.receive_json(timeout=0.1)
            except (asyncio.TimeoutError, TypeError):
                continue
            msgs.append(m)
            if m["type"] == "you" and typed_at is None:  # her transcription of you is in; she has not answered yet
                await ws.send_json({"type": "text", "text": "另外，用一句話告訴我幾點適合休息。"})
                typed_at = len(msgs)
            if m["type"] == "reply" or (m["type"] == "turn_end" and typed_at and any(x["type"] == "reply" for x in msgs[typed_at:])):
                deadline = min(deadline, time.time() + 6)
        assert typed_at is not None, "never got a transcription of the spoken question"
        after = msgs[typed_at:]
        assert [m for m in after if m["type"] == "reply"], f"typed answer missing: {[m['type'] for m in after]}"
        stop_i = next(i for i, m in enumerate(after) if m["type"] == "stop")
        assert not [m for m in after[stop_i + 1:] if m["type"] == "audio"], "no voice after typing"


# --- Host / Origin / cross-site guard ------------------------------------------------------------

PORT_ = URL.split(":")[2].split("/")[0]
EVIL = "https://evil.example"


async def status(s, method, path, headers=None):
    async with s.request(method, f"{HTTP}{path}", headers=headers or {}) as r:
        return r.status


@pytest.mark.asyncio
async def test_guard_rejects_cross_site_and_wrong_host_but_allows_native_and_same_origin():
    async with aiohttp.ClientSession() as s:
        # native App / Worker / curl: no Origin
        assert await status(s, "GET", "/history?limit=1") == 200
        assert await status(s, "GET", "/") == 200, "backup web page must still load"
        # same-origin backup page
        assert await status(s, "GET", "/history?limit=1", {"Origin": f"http://127.0.0.1:{PORT_}"}) == 200
        assert await status(s, "GET", "/voices", {"Origin": f"http://localhost:{PORT_}", "Host": f"localhost:{PORT_}"}) == 200
        # cross-site
        assert await status(s, "GET", "/history?limit=1", {"Origin": EVIL}) == 403
        assert await status(s, "GET", "/history?limit=1", {"Origin": "null"}) == 403
        assert await status(s, "GET", "/history?limit=1", {"Sec-Fetch-Site": "cross-site"}) == 403
        assert await status(s, "POST", "/history/clear", {"Origin": EVIL, "X-Counter-Clear": "1"}) == 403
        # DNS rebinding: attacker's host name pointing at 127.0.0.1
        assert await status(s, "GET", "/history?limit=1", {"Host": f"evil.example:{PORT_}"}) == 403
        assert await status(s, "GET", "/", {"Host": "evil.example"}) == 403
        # clear needs the custom header (a simple cross-site form POST cannot send it)
        assert await status(s, "POST", "/history/clear") == 403
        assert len((await get_history(s, limit=500))["entries"]) >= 0  # still readable


@pytest.mark.asyncio
async def test_guard_rejects_cross_site_websocket_and_wrong_host_upgrade():
    async with aiohttp.ClientSession() as s:
        for headers in ({"Origin": EVIL}, {"Origin": "null"}, {"Host": f"evil.example:{PORT_}"}):
            with pytest.raises(aiohttp.WSServerHandshakeError) as e:
                await s.ws_connect(URL, max_msg_size=0, headers=headers)
            assert e.value.status == 403, headers
        # same-origin backup page and the native App still connect
        async with s.ws_connect(URL, max_msg_size=0, headers={"Origin": f"http://127.0.0.1:{PORT_}"}) as ws:
            await ready(ws)
        async with s.ws_connect(URL, max_msg_size=0) as ws:
            await ready(ws)


@pytest.mark.asyncio
async def test_guard_accepts_the_gateway_key_whatever_the_host():
    key = os.environ.get("DUPLEX_TEST_KEY")
    if not key:
        pytest.skip("run via tests/run_protocol.sh (sets a test key file)")
    async with aiohttp.ClientSession() as s:
        assert await status(s, "GET", "/history?limit=1", {"Host": "host.vpc", "X-Counter-Key": key}) == 200
        assert await status(s, "GET", "/history?limit=1", {"Host": "host.vpc", "X-Counter-Key": key + "x"}) == 403
        assert await status(s, "GET", "/history?limit=1", {"Host": "host.vpc"}) == 403
        assert await status(s, "GET", "/history?limit=1", {"Host": "host.vpc", "X-Counter-Key": key, "Origin": EVIL}) == 403


# --- worker tools (Gemini function calling) against the fake `orca` and the fake `claude` --------------------------
# run_protocol.sh points the private server at tests/fake_orca.py (DUPLEX_ORCA: Orca workers) and
# tests/fake_claude.py (DUPLEX_CLAUDE: subscription sessions), so no real terminal or session starts. Fake workers
# finish after FAKE_ORCA_WORK_S (set there).
FAKE_LOG = os.environ.get("DUPLEX_FAKE_LOG")
needs_fake = pytest.mark.skipif(not FAKE_LOG, reason="needs the fake claude (run via tests/run_protocol.sh)")
# both pipelines have the dispatch tools (text pipeline again since )
needs_dispatch = pytest.mark.skipif(not FAKE_LOG, reason="needs the fake claude (dispatch tools)")


def fake_calls(verb: str) -> list[list[str]]:
    """Command lines the fake Orca received for one verb (create / interrupt / close)."""
    p = Path(os.environ["DUPLEX_FAKE_ORCA_LOG"])
    calls = [json.loads(x)["argv"] for x in p.read_text().splitlines()] if p.exists() else []
    if verb == "interrupt":
        return [a for a in calls if a[:2] == ["terminal", "send"] and "--interrupt" in a]
    return [a for a in calls if a[:2] == ["terminal", verb]]


def run_record(create: list[str]) -> dict:
    """The run record (meta.json) of the worker one `orca terminal create` opened: name, argv (its command line)."""
    d = Path(shlex.split(create[create.index("--command") + 1])[-1]).parent
    return json.loads((d / "meta.json").read_text())


def tool_calls(name: str) -> int:
    return Path(os.environ["DUPLEX_TEST_LOG"]).read_text().count(f'"event": "tool_call", "name": "{name}"')


async def until(ws, pred, secs: float) -> list[dict]:
    """Receive (streaming mic silence) until pred(msgs) holds or time runs out; returns everything received."""
    out, deadline = [], time.time() + secs
    while time.time() < deadline and not pred(out):
        await ws.send_bytes(SILENCE)
        try:
            out.append(await ws.receive_json(timeout=0.1))
        except (asyncio.TimeoutError, TypeError):
            continue
    return out


def lines(msgs, part: str) -> list[int]:
    """Indexes of window system lines (`notice`) containing `part`."""
    return [i for i, m in enumerate(msgs) if m["type"] == "notice" and part in m["text"]]


def answered_after(part: str):
    """Predicate: a notice containing `part` arrived and her reply turn after it has ended."""
    def pred(o):
        i = lines(o, part)
        return bool(i) and any(m["type"] == "reply" for m in o[i[0]:]) and o[-1]["type"] == "turn_end"
    return pred


def said_after(msgs, i: int) -> str:
    return "".join(m["text"] for m in msgs[i:] if m["type"] == "reply")


@needs_dispatch
@pytest.mark.asyncio
async def test_typed_dispatch_starts_worker_and_reports_done_as_text():
    async with aiohttp.ClientSession() as s, s.ws_connect(URL, max_msg_size=0) as ws:
        await ready(ws)
        before = len(fake_calls("create"))
        await ws.send_json({"type": "text", "text": "請派一個工人，名字叫 verify-hello，叫它說 hello。"})
        ask = await until(ws, answered_after("派工待你確認"), 60)  # step 1: she repeats it back and asks
        assert lines(ask, "派工待你確認"), [m["text"] for m in ask if m["type"] == "notice"]
        assert said_after(ask, lines(ask, "派工待你確認")[0]).strip(), "she must ask before dispatching"
        assert len(fake_calls("create")) == before, "nothing may start before the user says yes"
        await ws.send_json({"type": "text", "text": "好，派吧。"})  # step 2: the user's OK
        msgs = await until(ws, answered_after("做完了"), 100)
        allmsg = [m["text"] for m in msgs if m["type"] == "notice"]
        assert lines(msgs, "派工：verify-hello"), f"no dispatch line in the window: {allmsg}"
        bg = fake_calls("create")[before:]
        assert len(bg) == 1, bg
        run = run_record(bg[0])
        a = run["argv"]
        assert run["name"] == "verify-hello" and a[0].endswith("/claude-api-job")
        assert a[a.index("--permission-mode") + 1] == "bypassPermissions"
        assert a[a.index("--model") + 1] == "sonnet" and a[a.index("--effort") + 1] == "medium"
        assert "--max-budget-usd" not in a  # the user: no spending cap for now
        assert "hello" in a[-1].lower()
        assert said_after(msgs, lines(msgs, "派工")[0]).strip(), "she must confirm the dispatch"
        done = lines(msgs, "做完了")
        assert done, f"no 'done' line: {allmsg}"
        assert "hello" in said_after(msgs, done[0]).lower(), f"result not reported: {said_after(msgs, done[0])!r}"
        assert "audio" not in [m["type"] for m in msgs], "typed conversation: answers and reports are text only"


@needs_fake
@pytest.mark.asyncio
async def test_status_question_reads_the_real_list_and_names_it():
    async with aiohttp.ClientSession() as s, s.ws_connect(URL, max_msg_size=0) as ws:
        await ready(ws)
        n = tool_calls("check_status")
        await ws.send_json({"type": "text", "text": "我電腦上現在有什麼工作在做？"})
        msgs = await until(ws, answered_after("查狀態"), 60)
        assert tool_calls("check_status") > n, "she answered without checking"
        line = [msgs[i]["text"] for i in lines(msgs, "查狀態")]
        assert line and "在跑 1" in line[0], line  # the fake keyboard session 字幕校對 is the one busy session
        said = said_after(msgs, 0)
        assert "字幕校對" in said, f"she must name the running session from the list: {said!r}"


@needs_dispatch
@pytest.mark.asyncio
async def test_progress_then_cancel_that_one():
    async with aiohttp.ClientSession() as s, s.ws_connect(URL, max_msg_size=0) as ws:
        await ready(ws)
        await ws.send_json({"type": "text", "text": "派一個工人叫 slow-job，請它整理 README 的錯字。"})
        await until(ws, answered_after("派工待你確認"), 60)
        await ws.send_json({"type": "text", "text": "好，派吧。"})
        msgs = await until(ws, answered_after("派工：slow-job"), 40)
        assert lines(msgs, "派工：slow-job"), msgs
        await ws.send_json({"type": "text", "text": "剛剛那件做到哪了？"})
        msgs = await until(ws, answered_after("進度："), 40)
        assert lines(msgs, "進度：slow-job"), msgs
        stops = len(fake_calls("interrupt"))
        await ws.send_json({"type": "text", "text": "那件不要了，停掉。"})
        ask = await until(ws, answered_after("停止工人待你確認"), 60)
        assert lines(ask, "停止工人待你確認：slow-job"), [m["text"] for m in ask if m["type"] == "notice"]
        assert len(fake_calls("interrupt")) == stops, "nothing may stop before the user says yes"
        await ws.send_json({"type": "text", "text": "好，停掉。"})
        msgs = await until(ws, answered_after("已停止"), 40)
        assert lines(msgs, "已停止：slow-job"), msgs
        assert len(fake_calls("interrupt")) == stops + 1, "orca terminal send --interrupt must run exactly once"


ROTATE_S = float(os.environ.get("DUPLEX_ROTATE_S", "0"))
needs_rotate = pytest.mark.skipif(not ROTATE_S, reason="needs DUPLEX_ROTATE_S on the test server (run_protocol.sh)")


def log_events(name: str) -> list[dict]:
    p = Path(os.environ.get("DUPLEX_TEST_LOG", "/nonexistent"))
    return [e for e in map(json.loads, p.read_text().splitlines()) if e["event"] == name] if p.exists() else []


def said(msgs) -> str:
    return "".join(m["text"] for m in msgs if m["type"] == "reply")


def recalls(text: str, digits: str, spoken: str) -> bool:
    t = re.sub(r"\s", "", text)
    return digits in t or spoken in t


@needs_rotate
@pytest.mark.asyncio
async def test_switch_inside_one_connection_keeps_what_she_was_told():
    async with aiohttp.ClientSession() as s, s.ws_connect(URL, max_msg_size=0) as ws:
        await ready(ws)
        n = len(log_events("session_resumed"))
        await ws.send_json({"type": "text", "text": "請幫我記住一個數字：5831。只要回答好就行。"})
        msgs = await collect(ws, 30)
        assert said(msgs), [m["type"] for m in msgs]
        # keep the App connection open (mic silence) until the service has switched Gemini connections
        msgs += await until(ws, lambda o: len(log_events("session_resumed")) > n, ROTATE_S + 60)
        assert len(log_events("session_resumed")) > n, "the service never switched connections"
        assert "error" not in [m["type"] for m in msgs], [m for m in msgs if m["type"] == "error"]
        assert not ws.closed
        await ws.send_json({"type": "text", "text": "我剛剛請你記的數字是多少？只講數字。"})
        after = await collect(ws, 30)
        assert "error" not in [m["type"] for m in after]
        assert recalls(said(after), "5831", "五八三一"), said(after)
        ev = log_events("session_resumed")[-1]
        assert ev["took_s"] < 10, ev


@pytest.mark.asyncio
async def test_usage_event_after_every_turn():
    async with aiohttp.ClientSession() as s, s.ws_connect(URL, max_msg_size=0) as ws:
        await ready(ws)
        got = []
        for q in ("用一句話跟我打招呼。", "再用兩句話介紹你自己。"):
            await ws.send_json({"type": "text", "text": q})
            msgs = await collect(ws, 30)
            msgs += await until(ws, lambda o: any(m["type"] == "usage" for m in o), 5)
            u = [m for m in msgs if m["type"] == "usage"]
            assert u, [m["type"] for m in msgs]
            got.append(u[-1])
        for u in got:
            assert set(u) == {"type", "context_tokens", "limit", "estimated", "session_s"}, u
            assert isinstance(u["context_tokens"], int) and u["limit"] == 131072 and u["estimated"] is False
            assert u["session_s"] > 0
        assert got[1]["context_tokens"] > got[0]["context_tokens"] > 500, got
        assert got[1]["session_s"] > got[0]["session_s"]


@pytest.mark.asyncio
async def test_resume_param_continues_the_last_conversation_only_when_asked():
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(URL, max_msg_size=0) as ws:
            await ready(ws)
            await ws.send_json({"type": "text", "text": "請幫我記住一個數字：2468。只要回答好就行。"})
            assert said(await collect(ws, 30))
            await collect(ws, 2, stop_on_turn_end=False)  # let the resumption handle for this state arrive
        await asyncio.sleep(1)
        async with s.ws_connect(URL + "?resume=1", max_msg_size=0) as ws:  # the App reconnecting by itself
            await ready(ws)
            await ws.send_json({"type": "text", "text": "我剛剛請你記的數字是多少？只講數字。"})
            after = await collect(ws, 30)
            assert recalls(said(after), "2468", "二四六八"), said(after)
        assert log_events("session_open")[-1]["continued"] is True
        await asyncio.sleep(1)
        async with s.ws_connect(URL, max_msg_size=0) as ws:  # pressing 啟用 again: starts empty
            await ready(ws)
        assert log_events("session_open")[-1]["continued"] is False


@needs_fake
@pytest.mark.asyncio
async def test_work_endpoint_lists_sessions_and_github_fast_and_guarded():
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{HTTP}/work") as r:
            assert r.status == 200
            w = await r.json()
        assert set(w) >= {"t", "sessions", "github"}
        groups = {x["name"]: x["group"] for x in w["sessions"]}
        assert groups.get("字幕校對") == "running" and "股票程式修正" not in groups, w["sessions"]  # idle, no cleanup tag
        for x in w["sessions"]:
            assert set(x) == {"id", "name", "folder", "group", "detail", "mine", "cleanup", "url"}, x  # nothing private
        if w["github"] is None:  # the very first call may answer before gh does
            await asyncio.sleep(3)
            async with s.get(f"{HTTP}/work") as r:
                w = await r.json()
        g = w["github"]
        assert g["ok"] and g["prs"][0]["number"] == 12 and g["prs"][0]["checks"] == "fail", g
        assert g["issues"][0]["number"] == 7
        gh_calls = len(Path(os.environ["FAKE_GH_LOG"]).read_text().splitlines()) if os.environ.get("FAKE_GH_LOG") else None
        t0 = time.time()
        for _ in range(5):
            async with s.get(f"{HTTP}/work") as r:
                assert r.status == 200
                assert (await r.json())["github"]["t"] == g["t"], "GitHub part must be cached"
        assert (time.time() - t0) / 5 < 1.0, "polling /work must be quick"
        if gh_calls is not None:
            assert len(Path(os.environ["FAKE_GH_LOG"]).read_text().splitlines()) == gh_calls, "gh ran again within 5 min"
        assert await status(s, "GET", "/work", {"Origin": EVIL}) == 403
        assert await status(s, "GET", "/work", {"Host": f"evil.example:{PORT_}"}) == 403
        key = os.environ.get("DUPLEX_TEST_KEY")
        if key:
            assert await status(s, "GET", "/work", {"Host": "host.vpc", "X-Counter-Key": key}) == 200


@needs_dispatch
@pytest.mark.asyncio
async def test_no_dispatch_when_the_user_says_no():
    async with aiohttp.ClientSession() as s, s.ws_connect(URL, max_msg_size=0) as ws:
        await ready(ws)
        before = len(fake_calls("create"))
        await ws.send_json({"type": "text", "text": "請派一個工人，名字叫 verify-no，叫它說 hello。"})
        ask = await until(ws, answered_after("派工待你確認"), 60)
        assert lines(ask, "派工待你確認"), [m["text"] for m in ask if m["type"] == "notice"]
        await ws.send_json({"type": "text", "text": "不要，先不要派。"})
        after = await until(ws, lambda o: False, 20)
        assert len(fake_calls("create")) == before, "the user said no: nothing may start"
        assert not lines(after, "派工："), [m["text"] for m in after if m["type"] == "notice"]


