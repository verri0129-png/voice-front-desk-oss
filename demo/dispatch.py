"""DEMO: the service's own Workers class dispatching one task to a fake worker. Run through demo/run.sh dispatch."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "duplex"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from workers import Workers  # noqa: E402


async def main() -> int:
    workers = Workers(lambda event, **kw: None)
    sent = await workers.dispatch("say hello", name="demo-hello", worker="claude-api")
    print("dispatched:", sent)
    if not sent.get("ok"):
        return 1
    for _ in range(30):
        await asyncio.sleep(1)
        changes = await asyncio.to_thread(workers.changes)
        info = next((c for c in changes if c.get("id") == sent["id"]), {})
        if info:
            print("finished:", {k: info.get(k) for k in ("name", "worker", "state", "result")})
            return 0 if info.get("state") == "done" else 1
    print("the fake worker did not finish")
    return 1


sys.exit(asyncio.run(main()))
