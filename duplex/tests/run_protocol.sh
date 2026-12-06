#!/bin/zsh
# Protocol tests against a PRIVATE service instance (port 7879, its own log and history dir) so they never take
# over the connection of whoever is using the real service on 7870. Needs ~6 GB extra for a second TTS model.
# usage: tests/run_protocol.sh [pytest args, e.g. -k history]   (from voice-front-desk/duplex)
set -u
PY=${DUPLEX_PY:-~/.local/state/voice-front-desk/duplex-venv/bin/python}   # the duplex venv (README: Setup)
PORT=${DUPLEX_TEST_PORT:-7879}   # another port if 7879 is busy: DUPLEX_TEST_PORT=7881 tests/run_protocol.sh
LOGF=${TMPDIR:-/tmp}/duplex-test-$$.log
HIST=$(mktemp -d ${TMPDIR:-/tmp}/duplex-history-XXXXXX)
KEYF=$(mktemp ${TMPDIR:-/tmp}/duplex-key-XXXXXX)   # a throwaway gateway key for the guard test (never the real one)
TESTKEY=$(openssl rand -hex 16)
print -rn -- $TESTKEY > $KEYF
cd "${0:A:h}/.." || exit 1
# Seed the history: one file past the 30-day limit (must be deleted at startup) and one from two days ago.
$PY - "$HIST" <<'SEED'
import json, sys, time
from datetime import datetime
d = sys.argv[1]
for days, eid, text in ((40, 1, "四十天前的紀錄"), (2, 2, "兩天前的紀錄")):
    t = time.time() - days * 86400
    with open(f"{d}/{datetime.fromtimestamp(t).date().isoformat()}.jsonl", "w") as f:
        f.write(json.dumps({"id": eid, "t": t, "role": "you", "turn": None, "text": text}, ensure_ascii=False) + "\n")
SEED
# Workers: the fake `orca` CLI (tests/fake_orca.py: Orca workers) and the fake `claude` (tests/fake_claude.py:
# subscription sessions) with their own dirs and stand-in folders, so the test server never starts or stops a real
# terminal, a paid worker or a real Claude session. A fake worker runs 30 s: asking for its progress and then
# stopping it (two confirmed steps) took 21 s once, and at 20 s it had already finished. GitHub: the fake `gh` (tests/fake_gh.py), never the real
# account. One fake keyboard session is busy (字幕校對).
WK=$(mktemp -d ${TMPDIR:-/tmp}/duplex-workers-XXXXXX)
mkdir -p $WK/jobs $WK/sessions $WK/projects $WK/cwd $WK/logs
# 字幕校對 runs with --remote-control, so it is in the Claude App sidebar and the 工作欄 (/work) lists it.
echo '{"entrypoint":"cli","bridgeSessionId":"session_01AAAAAAAAAAAAAAAAAAAAAA"}' > $WK/sessions/1.json
FAKE_AGENTS='[{"pid":1,"cwd":"/Users/x/proj","kind":"interactive","name":"字幕校對","sessionId":"aaaaaaaa-0000-0000-0000-000000000000","status":"busy"},{"pid":2,"cwd":"/Users/x/other","kind":"interactive","name":"股票程式修正","sessionId":"bbbbbbbb-0000-0000-0000-000000000000","status":"idle"}]'
export DUPLEX_CLAUDE=$PWD/tests/fake_claude.py DUPLEX_JOBS_DIR=$WK/jobs DUPLEX_SESSIONS_DIR=$WK/sessions \
  DUPLEX_PROJECTS_DIR=$WK/projects DUPLEX_WORKER_CWD=$WK/cwd \
  DUPLEX_ORCA=$PWD/tests/fake_orca.py DUPLEX_WORKER_RUNS=$WK/runs FAKE_ORCA_DIR=$WK/orca FAKE_ORCA_LOG=$WK/orca.jsonl \
  FAKE_ORCA_WORK_S=${FAKE_ORCA_WORK_S:-30} \
  FAKE_ORCA_TERMINALS='{"term_u1":{"title":"my-shell","worktreePath":"/"}}' \
  FAKE_CLAUDE_LOG=$WK/calls.jsonl FAKE_CLAUDE_WORK_S=${FAKE_CLAUDE_WORK_S:-20} FAKE_CLAUDE_AGENTS=$FAKE_AGENTS \
  DUPLEX_RC_LOGS=$WK/logs DUPLEX_SIDEBAR_LIST=0 DUPLEX_NOTES_DIR=$WK/notes DUPLEX_GH=$PWD/tests/fake_gh.py FAKE_GH_LOG=$WK/gh.jsonl
# Fake GoAway every DUPLEX_ROTATE_S seconds per Gemini connection (the real one comes after ~10 minutes), so the
# switch to a new connection with the resumption handle is exercised by every longer test.
export DUPLEX_ROTATE_S=${DUPLEX_ROTATE_S:-40}
DUPLEX_ASR_SHARE=0 DUPLEX_PIPELINE=${DUPLEX_PIPELINE:-live} DUPLEX_PORT=$PORT DUPLEX_LOG=$LOGF DUPLEX_HISTORY=$HIST DUPLEX_KEY_FILE=$KEYF $PY server.py > "$LOGF.out" 2>&1 &
SERVER=$!
# Stop the test server and its TTS child by PID (never by name).
trap 'for c in $(pgrep -P $SERVER 2>/dev/null); do kill $c 2>/dev/null; done; kill $SERVER 2>/dev/null; rm -f $KEYF' EXIT
for _ in $(seq 1 90); do grep -q tts_ready "$LOGF" 2>/dev/null && break; sleep 1; done
grep -q tts_ready "$LOGF" 2>/dev/null || { echo "test server did not become ready"; tail -5 "$LOGF.out"; exit 1; }
DUPLEX_FAKE_LOG=$WK/calls.jsonl DUPLEX_FAKE_ORCA_LOG=$WK/orca.jsonl DUPLEX_WORKER_RUNS=$WK/runs DUPLEX_LIVE=1 DUPLEX_URL=ws://127.0.0.1:$PORT/ws DUPLEX_HISTORY=$HIST DUPLEX_TEST_LOG=$LOGF DUPLEX_TEST_KEY=$TESTKEY $PY -m pytest tests/test_protocol.py -q "$@"
rc=$?
echo "--- test-server log problems (none = clean):"
grep -E "session_error|tts_skip|tts_reader_died|gemini_closed|reply_cut_by_switch" "$LOGF" | cut -c1-200
echo "--- connection switches: $(grep -c session_resumed "$LOGF")"
echo "log: $LOGF  history: $HIST"
exit $rc
