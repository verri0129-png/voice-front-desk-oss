#!/bin/zsh
# DUPLEX_VOICE_PY for test servers: the server runs "$VOICE_PY -W ignore tts_worker.py"; this ignores those arguments.
exec "${DUPLEX_FAKE_PY:-python3}" -I "${0:A:h}/fake_tts.py"
