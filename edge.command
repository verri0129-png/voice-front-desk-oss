#!/bin/zsh
# edge 機（遠端機）的收音程式啟動檔。voicectl on --where remote 經 ssh 用 `open -a Terminal` 開它：
# ssh 直接跑的行程拿不到麥克風（macOS 權限只給終端機這類 App），所以一定要在終端機視窗裡跑。
# 語音焦點被關掉時 listener 自己結束，視窗留著可以看紀錄。
cd "${0:A:h}" || exit 1
pkill -f "listener.py --server" 2>/dev/null
sleep 0.5; /usr/bin/osascript close-stale-terminals.applescript 2>/dev/null  # 舊視窗（含剛被結束的 listener）收掉
~/.local/state/voice-front-desk/venv/bin/python -I listener.py --server "ssh host" 2>&1 | tee -a ~/.local/state/voice-front-desk/listener.log
