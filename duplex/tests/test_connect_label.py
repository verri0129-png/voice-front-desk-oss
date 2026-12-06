"""connect_label：parse 與 ask_local 對假 /complete（200／503／504／亂碼／逾時）。"""
import asyncio
import sys
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import connect_label  # noqa: E402


async def with_server(handler, call):
    """起一個只掛 POST /complete 的假伺服器，跑 call(url) 後收掉。"""
    app = web.Application()
    app.router.add_post("/complete", handler)
    server = TestServer(app)
    await server.start_server()
    try:
        return await call(str(server.make_url("/")).rstrip("/"))
    finally:
        await server.close()


def test_parse_maps_the_first_1_to_4_and_rejects_everything_else():
    assert connect_label.parse("1") == "send"
    assert connect_label.parse("2") == "hangup"
    assert connect_label.parse("3") == "ask"
    assert connect_label.parse("4") == "aside"
    assert connect_label.parse("答案是 3") == "ask"
    assert connect_label.parse("４") == "aside"
    assert connect_label.parse("10") == "send"  # 取第一個 1–4 數字
    assert connect_label.parse("5") is None
    assert connect_label.parse("") is None
    assert connect_label.parse("send") is None
    assert connect_label.parse(None) is None


@pytest.mark.asyncio
async def test_ask_local_200_returns_label_ms_raw_and_sends_the_documented_body():
    seen = []

    async def handler(request):
        seen.append(await request.json())
        return web.json_response({"text": " 2\n", "ms": 7})

    async def call(url):
        return await connect_label.ask_local("這個可以結束了", "demo-workflow", url, timeout_s=0.5)

    label, ms, raw, reason = await with_server(handler, call)
    assert (label, raw, reason) == ("hangup", " 2\n", None)
    assert ms >= 0
    body = seen[0]
    assert body["system"] == connect_label.LABEL_SYSTEM
    assert "目前接通的對話：demo-workflow" in body["user"]
    assert "這個可以結束了" in body["user"]
    assert body["max_tokens"] == 4 and body["wait_s"] == 0.3 and body["timeout_s"] == 0.5


@pytest.mark.asyncio
async def test_ask_local_503_is_busy():
    async def handler(request):
        return web.Response(status=503, text="busy")

    label, ms, raw, reason = await with_server(
        handler, lambda url: connect_label.ask_local("x", "demo-workflow", url, timeout_s=0.5))
    assert (label, raw, reason) == (None, "", "busy")
    assert ms >= 0


@pytest.mark.asyncio
async def test_ask_local_504_is_timeout():
    async def handler(request):
        return web.Response(status=504, text="timeout")

    label, ms, raw, reason = await with_server(
        handler, lambda url: connect_label.ask_local("x", "demo-workflow", url, timeout_s=0.5))
    assert (label, raw, reason) == (None, "", "timeout")
    assert ms >= 0


@pytest.mark.asyncio
async def test_ask_local_invalid_json_is_parse():
    async def handler(request):
        return web.Response(text="<html>不是 JSON</html>", content_type="text/plain")

    label, ms, raw, reason = await with_server(
        handler, lambda url: connect_label.ask_local("x", "demo-workflow", url, timeout_s=0.5))
    assert label is None and reason == "parse"
    assert "不是 JSON" in raw
    assert ms >= 0


@pytest.mark.asyncio
async def test_ask_local_valid_json_without_a_digit_is_parse():
    async def handler(request):
        return web.json_response({"text": "我不知道"})

    label, ms, raw, reason = await with_server(
        handler, lambda url: connect_label.ask_local("x", "demo-workflow", url, timeout_s=0.5))
    assert (label, raw, reason) == (None, "我不知道", "parse")
    assert ms >= 0


@pytest.mark.asyncio
async def test_ask_local_slow_server_times_out():
    async def handler(request):
        await asyncio.sleep(0.5)
        return web.json_response({"text": "1"})

    label, ms, raw, reason = await with_server(
        handler, lambda url: connect_label.ask_local("x", "demo-workflow", url, timeout_s=0.05))
    assert (label, raw, reason) == (None, "", "timeout")
    assert ms >= 0
