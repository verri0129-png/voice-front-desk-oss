#!/bin/zsh
# 安裝／更新櫃檯小妹的本機大腦服務（launchd 常駐，開機自動啟動、掛掉自動重啟）。
# 用法：./install-brain-launchd.sh [install|uninstall]   （預設 install；可重複執行）
# 跑在 llm venv（有 mlx_lm），只綁 127.0.0.1:7871。auto = 依可用記憶體選 e128-ha 或 QwenPaw，之後每 30 秒檢查
# （brain/brains.json 的 _switch）。模型放內建碟 ~/.local/state/voice-front-desk/brains（launchd 程序不一定讀得到外接磁碟）；模型不在時服務照樣起來、/turn 回 503，7870 改用 Gemini。
# 7870 要有 DUPLEX_TEXT_BACKEND=local 與 DUPLEX_LOCAL_LLM_URL=http://127.0.0.1:7871 才會用它（install-launchd.sh）。
# 改了程式要 `launchctl kickstart -k gui/$(id -u)/com.example.counter-brain` 才生效。
set -euo pipefail
LABEL=com.example.counter-brain
PLIST=$HOME/Library/LaunchAgents/$LABEL.plist
DIR=${0:A:h}
PY=$HOME/.local/state/voice-front-desk/llm-venv/bin/python
LOG=$HOME/.local/state/voice-front-desk/duplex/brain.log
PORT=7871
DOMAIN=gui/$(id -u)

if [[ ${1:-install} == uninstall ]]; then
  launchctl bootout $DOMAIN/$LABEL 2>/dev/null || true
  rm -f $PLIST
  echo "已移除 $LABEL"
  exit 0
fi
[[ -x $PY ]] || { echo "找不到 $PY（llm venv）"; exit 1; }
[[ -f $DIR/localllm_server.py && -f $DIR/brain/brains.json ]] || { echo "找不到 $DIR/localllm_server.py 或 brain/（主資料夾還沒快轉到含大腦的 main？）"; exit 1; }
mkdir -p $(dirname $LOG)
cat > $PLIST <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>$LABEL</string>
<key>ProgramArguments</key><array><string>$PY</string><string>-I</string><string>localllm_server.py</string><string>auto</string><string>$PORT</string></array>
<key>WorkingDirectory</key><string>$DIR</string>
<key>RunAtLoad</key><true/>
<key>KeepAlive</key><true/>
<key>ThrottleInterval</key><integer>30</integer>
<key>EnvironmentVariables</key><dict><key>PATH</key><string>/usr/bin:/bin</string><key>HF_HUB_OFFLINE</key><string>1</string></dict>
<key>StandardOutPath</key><string>$LOG</string>
<key>StandardErrorPath</key><string>$LOG</string>
</dict></plist>
PL
launchctl bootout $DOMAIN/$LABEL 2>/dev/null || true
for i in 1 2 3 4 5 6 7 8 9 10; do launchctl print $DOMAIN/$LABEL >/dev/null 2>&1 || break; sleep 1; done
launchctl bootstrap $DOMAIN $PLIST
echo "已安裝 $LABEL；模型約 10 秒載完，之後 curl http://127.0.0.1:$PORT/ 回 ok:true。log：$LOG"
