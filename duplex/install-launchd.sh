#!/bin/zsh
# 安裝／更新櫃檯小妹語音服務的 launchd 常駐項目（開機自動啟動、掛掉自動重啟）。
# 用法：./install-launchd.sh [install|uninstall]   （預設 install；可重複執行）
# 服務從 config repo 主資料夾跑（config-autosync 會把它快轉到 origin/main）；
# 改了程式要 `launchctl kickstart -k gui/$(id -u)/com.example.voice-duplex` 才生效。
# 思考預設用本機大腦（install-brain-launchd.sh 裝的 7871），大腦不通時每句自動改用 Gemini；
# TEXT_BACKEND=gemini ./install-launchd.sh 只用 Gemini。重跑本檔會重啟 7870：先確認沒人在用。
set -euo pipefail
LABEL=com.example.voice-duplex
PLIST=$HOME/Library/LaunchAgents/$LABEL.plist
DIR=${0:A:h}
PY=$HOME/.local/state/voice-front-desk/duplex-venv/bin/python
LOG=$HOME/.local/state/voice-front-desk/duplex/launchd.log
DOMAIN=gui/$(id -u)
BRAIN_ENV=""
# 嘴巴預設 dots（約 3.2 GB；改：Drama 3 多吃約 23–28 GB，先用最小的）；MOUTH=drama ./install-launchd.sh 換回 Fish Drama 3。
MOUTH_ENV=""
# 預設其實是 VoxCPM2（約 6.9 GB）；沒有參考音時自動留在 dots；MOUTH=dots 直接用 dots。
[[ ${MOUTH:-voxcpm} == drama ]] && MOUTH_ENV="<key>DUPLEX_DRAMA</key><string>1</string>"
[[ ${MOUTH:-voxcpm} == voxcpm ]] && MOUTH_ENV="<key>DUPLEX_VOXCPM</key><string>1</string>"
[[ ${TEXT_BACKEND:-local} == local ]] && BRAIN_ENV="<key>DUPLEX_TEXT_BACKEND</key><string>local</string><key>DUPLEX_LOCAL_LLM_URL</key><string>http://127.0.0.1:7871</string>"

if [[ ${1:-install} == uninstall ]]; then
  launchctl bootout $DOMAIN/$LABEL 2>/dev/null || true
  rm -f $PLIST
  echo "已移除 $LABEL"
  exit 0
fi
[[ -x $PY ]] || { echo "找不到 $PY（見 README「重建環境」）"; exit 1; }
[[ -f $DIR/server.py ]] || { echo "找不到 $DIR/server.py（主資料夾還沒快轉到含 duplex 的 main？）"; exit 1; }
mkdir -p $(dirname $LOG)
cat > $PLIST <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>$LABEL</string>
<key>ProgramArguments</key><array><string>$PY</string><string>server.py</string></array>
<key>WorkingDirectory</key><string>$DIR</string>
<key>RunAtLoad</key><true/>
<key>KeepAlive</key><true/>
<key>ThrottleInterval</key><integer>30</integer>
<key>EnvironmentVariables</key><dict><key>PATH</key><string>$HOME/.local/bin:/opt/homebrew/bin:/usr/bin:/bin</string>$BRAIN_ENV$MOUTH_ENV</dict>
<key>StandardOutPath</key><string>$LOG</string>
<key>StandardErrorPath</key><string>$LOG</string>
</dict></plist>
PL
launchctl bootout $DOMAIN/$LABEL 2>/dev/null || true
# bootout 是非同步的：等舊的卸載完再 bootstrap，否則重跑安裝會失敗
for i in 1 2 3 4 5 6 7 8 9 10; do launchctl print $DOMAIN/$LABEL >/dev/null 2>&1 || break; sleep 1; done
launchctl bootstrap $DOMAIN $PLIST
echo "已安裝 $LABEL；載入約 75 秒，之後 http://127.0.0.1:7870 可用。log：$LOG"
