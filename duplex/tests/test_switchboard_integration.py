"""整合測試：App 經 connect 接通假主機，再連送 20 句。

用 replay.py 的私有伺服器與 FakeHost（不連 7870、不碰真的對話），但不跑真大腦：
接通後每一句都走總機原話直送，紀錄裡不該出現任何模型回答或工具呼叫。
"""
import asyncio
import json
import socket
import sys
import time
from pathlib import Path

import aiohttp
import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import replay  # noqa: E402


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def read_events(path: Path, since: float) -> list[dict]:
    out = []
    for line in path.read_text(errors="replace").splitlines() if path.exists() else []:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("t", 0) >= since:
            out.append(e)
    return out


def http_json(url: str) -> dict | None:
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            return json.loads(r.read())
    except Exception:  # noqa: BLE001
        return None


@pytest.mark.asyncio
async def test_connect_then_twenty_sentences_reach_the_fake_host_verbatim(tmp_path):
    port = free_port()
    script = {
        "_file": "switchboard-integration",
        "name": "switchboard integration",
        "sessions": [{"name": "host-one", "cwd": str(tmp_path / "host-one"), "host": True, "status": "idle",
                      "messages": [["user", "接通前的話"]]}],
        "turns": [],
    }
    srv = replay.Server(script, port, "gemini", tmp_path)
    # 讓這個主機對話出現在 /work（in_sidebar）：真實主機養的對話有 bridgeSessionId，假的補一份。
    (srv.tmp / "workers" / "sessions").mkdir(parents=True, exist_ok=True)
    (srv.tmp / "workers" / "sessions" / "1000.json").write_text(json.dumps({"bridgeSessionId": "cse_switchboard_test"}))
    srv.start()
    try:
        async with aiohttp.ClientSession() as cs, cs.ws_connect(f"ws://127.0.0.1:{port}/ws", max_msg_size=0) as ws:
            # 等服務 ready（模型連線就緒）
            end = time.time() + 30
            while time.time() < end:
                m = await ws.receive(timeout=end - time.time())
                if m.type == aiohttp.WSMsgType.TEXT and json.loads(m.data).get("type") == "ready":
                    break
            else:
                pytest.fail("服務沒有在 30 秒內 ready")

            row = None
            end = time.time() + 20
            while time.time() < end:
                work = http_json(f"http://127.0.0.1:{port}/work") or {}
                row = next((r for r in work.get("sessions") or [] if r.get("host") == "session_host"), None)
                if row:
                    break
                await asyncio.sleep(0.3)
            assert row is not None, "假主機對話沒有出現在 /work"
            assert row["can_send"] is True

            await ws.send_json({"type": "connect", "id": row["id"]})
            connected = False
            end = time.time() + 10
            while time.time() < end:
                m = await ws.receive(timeout=end - time.time())
                if m.type != aiohttp.WSMsgType.TEXT:
                    continue
                msg = json.loads(m.data)
                if msg.get("type") == "switchboard" and msg.get("state") == "connected":
                    assert msg["target"]["id"] == row["id"]
                    connected = True
                    break
            assert connected, "connect 後沒有收到 switchboard connected"
            t_connect = time.time()

            texts = [f"第 {i} 句：原話一字不改，標點與英文 abc {i} 都留著。" for i in range(1, 21)]
            for text in texts:
                await ws.send_json({"type": "text", "text": text})

            transcript = srv.tmp / "workers" / "projects" / "p" / "00000001-0000-0000-0000-000000000000.jsonl"
            end = time.time() + 30
            got: list[str] = []
            while time.time() < end:
                rows = [json.loads(line) for line in transcript.read_text().splitlines() if line.strip()] \
                    if transcript.exists() else []
                got = [r["message"]["content"] for r in rows if r.get("type") == "user"]
                if len(got) >= 21:
                    break
                await asyncio.sleep(0.2)
            assert got[1:] == texts, f"假主機收到的不是原話：{got[1:]}"

            events = read_events(srv.log, t_connect)
            brain = [e for e in events if e.get("event") in
                     ("llm_first", "llm_done", "llm_failed", "llm_fallback", "llm_silent", "tool_call")]
            assert brain == [], f"接通期間大腦被呼叫了：{brain}"
    finally:
        srv.stop()
