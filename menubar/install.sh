#!/bin/zsh
# 在 edge 機（遠端機）上跑一次：編譯選單列語音燈、裝成開機自動啟動（launchd，掛了自動重開）。
# 該機 swiftc 跟 SDK 版本不合時（遠端機 ），在別台編好：swiftc -O -target arm64-apple-macos14.0 -o voice-status VoiceStatus.swift，
# 複製過去後 install.sh <那個檔>。
set -e
cd "${0:A:h}"
BIN=~/.local/state/voice-front-desk/bin
mkdir -p "$BIN"
if [[ -n "$1" ]]; then cp "$1" "$BIN/voice-status"; else swiftc -O -target arm64-apple-macos14.0 -o "$BIN/voice-status" VoiceStatus.swift; fi
PL=~/Library/LaunchAgents/com.example.voice-status.plist
cat > "$PL" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.example.voice-status</string>
  <key>ProgramArguments</key><array><string>$BIN/voice-status</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict></plist>
PLIST
launchctl bootout gui/$(id -u)/com.example.voice-status 2>/dev/null || true
launchctl bootstrap gui/$(id -u) "$PL"
echo "voice-status installed"
