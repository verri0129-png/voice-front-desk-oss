#!/bin/zsh
# DEMO MODE: the real voice service with a FAKE Orca (fake workers), a FAKE Claude session list, a FAKE GitHub and, by default,
# a SILENT mouth. Nothing it does starts a terminal, a paid worker or a real Claude session.
#   demo/run.sh              start the service on http://127.0.0.1:7870 (DUPLEX_PORT to change)
#   demo/run.sh dispatch     send one task to a fake worker and watch it finish, then exit
# PY = the python to use (default .venv/bin/python in this repository).
# DEMO_REAL_VOICE=1 keeps the real TTS (needs the models and your own reference clip, see README).
set -eu
ROOT=${0:A:h:h}
PY=${PY:-$ROOT/.venv/bin/python}
[[ -x $PY ]] || { echo "no python at $PY (see README, Install)"; exit 1; }
WK=${DEMO_DIR:-$(mktemp -d)}
mkdir -p $WK/{jobs,sessions,projects,cwd,logs,notes,history,orca,runs}
T=$ROOT/duplex/tests
export DUPLEX_ORCA=$T/fake_orca.py FAKE_ORCA_DIR=$WK/orca FAKE_ORCA_LOG=$WK/orca.jsonl FAKE_ORCA_TERMINALS='{}' \
  FAKE_ORCA_WORK_S=${FAKE_ORCA_WORK_S:-3} DUPLEX_WORKER_RUNS=$WK/runs DUPLEX_SESSION_HOST_URL=http://127.0.0.1:9 \
  DUPLEX_CLAUDE=$T/fake_claude.py FAKE_CLAUDE_LOG=$WK/claude.jsonl DUPLEX_GH=$T/fake_gh.py FAKE_GH_LOG=$WK/gh.jsonl \
  FAKE_CLAUDE_AGENTS='[{"pid":1,"cwd":"/tmp/demo","kind":"interactive","name":"demo session","sessionId":"aaaaaaaa-0000-0000-0000-000000000000","status":"busy"}]' \
  DUPLEX_JOBS_DIR=$WK/jobs DUPLEX_SESSIONS_DIR=$WK/sessions DUPLEX_PROJECTS_DIR=$WK/projects DUPLEX_WORKER_CWD=$WK/cwd \
  DUPLEX_RC_LOGS=$WK/logs DUPLEX_SIDEBAR_LIST=0 DUPLEX_NOTES_DIR=$WK/notes DUPLEX_HISTORY=$WK/history \
  DUPLEX_LOG=$WK/server.log DUPLEX_ASR_SHARE=0
# the fakes run with "#!/usr/bin/env python3": put the chosen python first
export PATH=${PY:h}:$PATH
if [[ ${DEMO_REAL_VOICE:-0} != 1 ]]; then
  printf '#!/bin/sh\nexec "%s" -I "%s"\n' $PY $T/fake_tts.py > $WK/silent-mouth.sh
  chmod +x $WK/silent-mouth.sh
  export DUPLEX_VOICE_PY=$WK/silent-mouth.sh
else
  export DUPLEX_VOICE_PY=${DUPLEX_VOICE_PY:-$PY}
fi
echo "DEMO MODE (fake workers). Files in $WK"
cd $ROOT/duplex
if [[ ${1:-} == dispatch ]]; then exec $PY $ROOT/demo/dispatch.py; fi
exec $PY server.py
