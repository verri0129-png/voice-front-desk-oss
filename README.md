# voice-front-desk

A voice front desk for coding agents on macOS: talk to it to ask how your Claude conversations are doing, to be
connected to one of them, to pass it a message, or to start and stop a worker in an [Orca](https://github.com/stablyai/orca)
terminal. The assistant, its prompts and the app UI are in Traditional Chinese. [繁體中文說明在下方](#繁體中文)

## Read this first

**Workers run with permissions off.** The default worker is your subscription Claude Code started with
`--remote-control --permission-mode bypassPermissions`: it can run any command on your Mac without asking, and it can
be driven from the Claude app and your phone (`duplex/orca_term.py`, `command`). The `claude-api` worker and the
optional `session-host/` also use `bypassPermissions` (`scripts/local-bin/claude-api-job`, `session-host/host.py`).

What stands between a heard sentence and a worker: opening or stopping a worker is read back and needs your yes
(`dispatch_worker` in `duplex/server.py`; `DUPLEX_DISPATCH_CONFIRM=0` turns this off), only workers it started can be
stopped, and the HTTP service checks Host and Origin (`duplex/server.py`, `GUARD_EXTRA_HOSTS`). **There is no
prompt-injection gate**: the system prompt says tool results are not your instructions, but no code enforces it after
the assistant has read outside text. Passing a message into a connected conversation does not ask again.

This is a snapshot of a personal setup. Demo mode runs the real server with a fake Orca, a fake Claude session list, a
fake GitHub and a silent mouth. A spoken conversation needs models you download and a brain (below).

**First run in a new folder:** Claude Code shows its "do you trust this folder" dialog and the worker waits there until
you answer it in the Orca terminal. Open `claude` once in the folder beforehand. (Seen with Claude Code 2.1.337.)

## The six tools

All brains get the same list (`duplex/tools.py`):

| Tool | What it does |
|---|---|
| `check_status` | read-only list of Claude conversations and workers: running, waiting, finished |
| `read_session` | read the last messages of one open conversation |
| `connect` | from then on your sentences go into that conversation verbatim and its replies are read aloud |
| `hangup` | end the connection |
| `dispatch_worker` | open a worker in a new Orca terminal, or stop one it opened (both confirmed) |
| `relay` | send one question into a conversation and read back its answer |

The service also announces when a worker it started finishes, gets stuck or is stopped (`duplex/server.py`), and can
stop talking on stop words (`duplex/clauses.py`) or when a voiceprint matches you (`voiceprint.py`).

## Workers

Dispatch goes through the Orca command line (`DUPLEX_ORCA`, default
`/Applications/Orca.app/Contents/Resources/bin/orca`). Orca is public and MIT-licensed. Source: `duplex/orca_term.py`.

| Worker | Program you install | Permissions |
|---|---|---|
| `claude` (default) | Claude Code at `/opt/homebrew/bin/claude` (`DUPLEX_CLAUDE_SUB`), logged in with a subscription | `bypassPermissions` + `--remote-control` |
| `claude-api` | Claude Code, an API key, and `scripts/local-bin/claude-api` + `claude-api-job` copied to `~/.local/bin` | `bypassPermissions`; `git push` is blocked by git settings inside the job |
| `1017` | `dsh-tui` on `PATH` (third party, not included) | whatever your `dsh-tui` is set to |
| `qwen` | Qwen Code at `~/.local/opt/qwen-code-1.0.0-preview.1/qwen` (path is fixed in the code), config in `~/.qwen1` | started with a read-only `--allowed-tools` list |

`claude-api` reads `ANTHROPIC_API_KEY` or `~/.config/counter/anthropic.env`. Set `DUPLEX_WORKER_CWD` (default
`~/projects/my-project`) and `DUPLEX_PROJECTS_JSON` to your own folders. A folder outside every Orca workspace is
opened from the default workspace and then `cd`'d into, so at least one of the two must be an Orca workspace.
The conversation list comes from `scripts/local-bin/claude-sessions`, which uses `claude agents --json`.

## Hear, think, speak

| Stage | Where | What it uses |
|---|---|---|
| Hear | `duplex/textpipe.py` | energy-based voice detection, then `asr/asr_server.py` (Qwen3-ASR, separate process) |
| Think | `duplex/textpipe.py`, `claudellm.py`, `localllm_server.py` | Gemini on Vertex AI, Claude through the Anthropic API, or a local MLX model with Gemini as fallback |
| Speak | `duplex/tts_worker.py` | local MLX TTS cloning a reference clip you supply |

**Every conversation session needs Google Cloud application default credentials**, whichever brain you pick
(`duplex/server.py`, `run_live` reads `ADC`). `counter-app/` is the macOS app and `gateway/` a Cloudflare Worker.
The root-level `listener.py` / `ttsd.py` / `frontdesk.py` are an older push-to-Claude loop.

## Install

Apple Silicon Mac, macOS 14+, Command Line Tools, Python 3.13, Node for the gateway test.

```sh
cd counter-app && swift run CoreChecks && ./build.sh && cd ..   # dist/櫃檯小妹.app, ad-hoc signed
python3.13 -m venv .venv && .venv/bin/pip install -U pip
.venv/bin/pip install -r duplex/requirements.txt
```

### Demo mode (no models, no keys)

```sh
demo/run.sh dispatch     # one task goes to a worker in the FAKE Orca and comes back
demo/run.sh              # the service on http://127.0.0.1:7870 (DUPLEX_PORT to change)
```

Pages load, but without Google credentials you cannot hold a conversation.

### Real use

```sh
.venv/bin/pip install -r asr/requirements.txt mlx-audio
.venv/bin/hf download Qwen/Qwen3-ASR-1.7B          # Apache-2.0
.venv/bin/hf download mlx-community/VoxCPM2-8bit   # Apache-2.0
gcloud auth application-default login              # Vertex AI enabled, quota project set
DUPLEX_VOXCPM=1 DUPLEX_VOICE_PY=$PWD/.venv/bin/python .venv/bin/python duplex/server.py
```

No audio is published. Record a short clip of a voice you have permission to use (24 kHz mono WAV) and save it as
`~/.local/state/voice-front-desk/drama3-voices/P4.wav` (or set `DRAMA_VOICES_DIR`); `P1.wav` / `P6.wav` add entries
(the codes are Fish Audio's official example names). Other mouths and their reference files:
`duplex/refs/README.md`; they were not run for this release.

`duplex/install-launchd.sh` runs the service at login; it expects a venv at
`~/.local/state/voice-front-desk/duplex-venv`. Optional: a voiceprint model from
[3D-Speaker CAM++](https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx)
at `~/.local/state/voice-front-desk/models/campplus_zh_en.onnx`, and your own `asr/rewrite_terms.json`.

From another Mac: set the server URL and key in the app (menu → 連線設定). `gateway/` forwards through Cloudflare
Workers VPC and a Tunnel; set your own `service_id` in `gateway/wrangler.toml`, run
`npx wrangler secret put COUNTER_KEY`, and put the same key in `~/.config/counter/gateway-key`.

Not included: fine-tuned local-brain weights (named in `duplex/brain/brains.json`), voice recordings, keys, word lists.

## Tests

- `swift run CoreChecks` — 532 checks passed. `node gateway/test.mjs` — 47 checks passed.
- Python tests, from a clean clone after the install steps above (no Google Cloud credentials, no hardcoded paths):
  ```sh
  HOME=$(realpath $(mktemp -d)) .venv/bin/python -m pytest duplex/tests session-host/tests --ignore=duplex/tests/test_protocol.py
  ```
  Result: 615 passed, 4 skipped. The fake mouth (`duplex/tests/fake_tts.sh`) runs with the interpreter that runs pytest
  (`DUPLEX_FAKE_PY`, set by `tests/replay.py`); the integration test
  `test_connect_then_twenty_sentences_reach_the_fake_host_verbatim` starts the service with `DUPLEX_NO_CLOUD=1`
  (no Gemini client is created) and checks only what the switchboard sends straight through.
  Use a real-path temp `HOME` (on macOS `mktemp -d` returns a `/var/...` symlink; use `realpath`) or the real one:
  three `test_workers.py` tests check that a folder is inside the home directory and fail on the symlinked path.
  `test_protocol.py` (`run_protocol.sh`, set `DUPLEX_PY` to the interpreter) needs a running service and was not part of this run.
- With a real Orca: a worker was opened, read and stopped; one real `claude` subscription dispatch in an already
  trusted folder answered.
- Not run: a microphone conversation, Gemini, the real voice models, a deployed gateway.

## Roadmap: more languages

It works in Chinese today; other languages are on the roadmap. It is not a translation tool. Chinese is hard-coded in
the ASR request and correction tables (`textpipe.py`, `asrfix.py`), the TTS engines (`tts_worker.py`), sentence cutting,
stop words and pacing (`clauses.py`, `pace.py`), the prompts, and the app UI.

## Third-party

Not bundled; each has its own licence: Orca, Claude Code, Anthropic API, Gemini / Vertex AI, MLX, mlx-audio,
mlx-speech, VoxCPM2, dots.tts, Breeze-TTS-2, Fish Audio, Qwen3-ASR / Qwen3-TTS, Qwen Code, sherpa-onnx, 3D-Speaker
CAM++, OpenCC, aiohttp, google-genai, NumPy, soundfile, Cloudflare Wrangler.

## Licence

MIT, see [LICENSE](LICENSE).

---

## 繁體中文

用講的指揮 coding agent 的語音櫃檯（macOS）：問 Claude 對話做到哪、接通其中一個、傳話，或在
[Orca](https://github.com/stablyai/orca)（公開、MIT 授權的終端機管理工具）開／停工人。助理、提示詞和 App 介面都是繁體中文。

### 先看這段：安全

**工人是不問就能動手的。** 預設工人是你的訂閱版 Claude Code，帶 `--remote-control --permission-mode bypassPermissions`：
它在你的 Mac 上跑任何指令都不會先問，Claude App 和手機也能操作它（依據：`duplex/orca_term.py` 的 `command`）。
`claude-api` 工人和選用的 `session-host/` 也是 `bypassPermissions`（`scripts/local-bin/claude-api-job`、`session-host/host.py`）。

現有的防線：開／停工人要複述、你說好才做（`duplex/server.py` 的 `dispatch_worker`；`DUPLEX_DISPATCH_CONFIRM=0` 會關掉）；
只能停它自己開的；HTTP 服務檢查 Host 和 Origin。**沒有「提示注入守門」**（外部文字夾帶指令的程式攔截）：只有系統提示要求
工具結果不當指令，程式不強制。接通中傳話不會再確認一次。

示範模式用假 Orca、假 Claude 對話清單、假 GitHub 和不出聲的嘴巴跑真的伺服器。

**新資料夾第一次派工會卡住**：Claude Code 會問「是否信任這個資料夾」，工人停在那裡等你到 Orca 終端機回答。
先在該資料夾手動開一次 `claude` 即可（Claude Code 2.1.337 實測）。

### 六個工具（依據：`duplex/tools.py`）

| 工具 | 做什麼 |
|---|---|
| `check_status` | 唯讀查所有 Claude 對話和工人：在跑、等回答、做完 |
| `read_session` | 唯讀讀某個開著的對話最後幾則 |
| `connect` | 接通，之後你的原話直接送進去，回覆唸給你聽 |
| `hangup` | 掛斷 |
| `dispatch_worker` | 開新的 Orca 終端機工人，或停掉它開的（都要確認） |
| `relay` | 傳一句話給某個對話並唸回覆 |

另外，它開的工人做完、卡住或停止時會告訴你（`duplex/server.py`）；停止詞（`duplex/clauses.py`）或聲紋（`voiceprint.py`）可以打斷它。

### 工人與要自備的程式（依據：`duplex/orca_term.py`）

派工走 Orca 指令列（`DUPLEX_ORCA`，預設 `/Applications/Orca.app/Contents/Resources/bin/orca`）。

| 工人 | 要另外裝 | 權限 |
|---|---|---|
| `claude`（預設） | `/opt/homebrew/bin/claude`（`DUPLEX_CLAUDE_SUB`），用訂閱登入 | `bypassPermissions`＋`--remote-control` |
| `claude-api` | Claude Code、API 金鑰，把 `scripts/local-bin/claude-api`、`claude-api-job` 複製到 `~/.local/bin` | `bypassPermissions`；工作內用 git 設定擋 `git push` |
| `1017` | `PATH` 上的 `dsh-tui`（第三方，沒附） | 看你的 `dsh-tui` 設定 |
| `qwen` | `~/.local/opt/qwen-code-1.0.0-preview.1/qwen`（路徑寫死），設定在 `~/.qwen1` | 以唯讀 `--allowed-tools` 清單啟動 |

金鑰讀 `ANTHROPIC_API_KEY` 或 `~/.config/counter/anthropic.env`。`DUPLEX_WORKER_CWD`（預設 `~/projects/my-project`）、
`DUPLEX_PROJECTS_JSON` 請改成自己的；要開工的資料夾或預設資料夾至少一個要是 Orca 工作區。
對話清單來自 `scripts/local-bin/claude-sessions`（用 `claude agents --json`）。

### 聽、想、唸

- **聽**：音量偵測切段，`asr/asr_server.py`（Qwen3-ASR，獨立程序）。
- **想**：Vertex AI 的 Gemini、Anthropic API 的 Claude，或本機 MLX 模型（失敗改用 Gemini）。
- **唸**：本機 MLX TTS，仿你自備的參考音。

**不管選哪個大腦，服務要接受對話都需要 Google Cloud 預設憑證**（`duplex/server.py` 的 `ADC`）。

### 安裝與使用

指令同上面英文段（Install、Demo mode、Real use）。重點：`demo/run.sh dispatch` 不用模型和金鑰就能試；
真的使用要下載 Qwen3-ASR 與 VoxCPM2、跑 `gcloud auth application-default login`；參考音要自己錄你有權使用的聲音，
存成 `~/.local/state/voice-front-desk/drama3-voices/P4.wav`。

沒有附：私有微調權重、任何錄音、金鑰、詞庫。

### 測試

`CoreChecks` 532 項、gateway 47 項通過；pytest（乾淨 clone＋上面的安裝步驟、不需 Google 憑證）615 過、4 略過（不含 `test_protocol.py`）。整合測試用 `DUPLEX_NO_CLOUD=1` 起服務，不建 Gemini 連線；`HOME` 請用真實路徑（macOS 的 `mktemp -d` 是符號連結，要 `realpath`），否則 `test_workers.py` 有 3 項會誤敗。用真的 Orca 開、讀、停過一個工人；真的訂閱版 `claude` 在已信任的資料夾派工一次，有回覆。沒有跑過：麥克風對話、Gemini、真的語音模型、部署的 gateway。

### Roadmap：更多語言

現在用中文；其他語言在 roadmap 上，它不做翻譯。中文寫死在 ASR 呼叫與校正表、TTS 引擎、斷句／停止詞／語速、提示詞和 App 介面。

### 授權

MIT，見 [LICENSE](LICENSE)。第三方模型與套件各有授權，本 repo 不附帶。
