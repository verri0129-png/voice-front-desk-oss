#!/bin/zsh
# DUPLEX_VOICE_PY for test servers: the server runs "$VOICE_PY -W ignore tts_worker.py"; this ignores those arguments.
exec ~/.local/state/voice-front-desk/duplex-venv/bin/python -I "${0:A:h}/fake_tts.py"
