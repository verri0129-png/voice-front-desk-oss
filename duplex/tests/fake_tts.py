#!/usr/bin/env python3
"""A stand-in mouth for private test servers (DUPLEX_VOICE_PY=tests/fake_tts.sh): ready at once, every sentence
"spoken" in 0.05 s with no model loaded. The server logs tts_out for each one, so what would be voiced is visible."""
import json
import sys

print(json.dumps({"ready": True}), flush=True)
for line in sys.stdin:
    try:
        m = json.loads(line)
    except ValueError:
        continue
    if m.get("say") and "ep" in m:
        print(json.dumps({"ep": m["ep"], "text": m.get("text", ""), "turn": m.get("turn"), "synth_s": 0.05}), flush=True)
