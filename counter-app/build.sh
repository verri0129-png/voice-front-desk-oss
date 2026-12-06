#!/bin/zsh
# 編譯並包成「櫃檯小妹.app」（一個正常的 macOS App：對話視窗＋選單列燈號；arm64、macOS 14+；只需要 Command Line Tools）。
# 用法：./build.sh            → 產出 dist/櫃檯小妹.app 與 dist/櫃檯小妹.zip（要傳給另一台 Mac 用）
#       ./build.sh install    → 另外複製到 ~/Applications（本機用）
#       COUNTER_DEV=1 ./build.sh → 測試版 dist/櫃檯小妹-dev.app：bundle id 是 com.example.counter.dev，設定存在自己的 defaults 網域，
#                               可以跟正在用的正式版同時開（不碰它的設定、不登記登入項目）；不打 zip、不能 install
set -euo pipefail
cd "$(dirname "$0")"
if [[ ${COUNTER_DEV:-} == 1 ]]; then
  [[ ${1:-} != install ]] || { echo "測試版不安裝到 ~/Applications" >&2; exit 1; }
  NAME="櫃檯小妹-dev"; BUNDLE_ID="com.example.counter.dev"
else
  NAME="櫃檯小妹"; BUNDLE_ID="com.example.counter"
fi
APP="dist/$NAME.app"
# 版本：打包日期＋commit；這個資料夾有沒 commit 的改動就加「+改」（選單「關於」那一行與關於視窗會顯示）
VERSION=$(date +%Y.%m.%d)
BUILD=$(git rev-parse --short HEAD 2>/dev/null || echo dev)
[[ -z $(git status --porcelain -- . 2>/dev/null) ]] || BUILD="$BUILD+改"

swift run CoreChecks            # 純邏輯檢查先過才打包
swift build -c release
BIN=$(swift build -c release --show-bin-path)/Counter

rm -rf "$APP" && mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$BIN" "$APP/Contents/MacOS/Counter"
# 回音檢查用的參考聲音（不隨 repo 附上，有放才打包）
[[ ! -f ../refs/voicebase-ref.wav ]] || cp ../refs/voicebase-ref.wav "$APP/Contents/Resources/voicebase-ref.wav"
# App 圖示（寫著「小妹」）：改設計就重跑 swift tools/make-icon.swift <iconset> 再 iconutil -c icns
cp Resources/AppIcon.icns "$APP/Contents/Resources/AppIcon.icns"
cat > "$APP/Contents/Info.plist" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>$BUNDLE_ID</string>
<key>CFBundleName</key><string>$NAME</string>
<key>CFBundleDisplayName</key><string>$NAME</string>
<key>CFBundleExecutable</key><string>Counter</string>
<key>CFBundleIconFile</key><string>AppIcon</string>
<key>CFBundleDevelopmentRegion</key><string>zh_TW</string>
<key>CFBundleLocalizations</key><array><string>zh_TW</string></array>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleVersion</key><string>$BUILD</string>
<key>CFBundleShortVersionString</key><string>$VERSION</string>
<key>LSMinimumSystemVersion</key><string>14.0</string>
<key>LSMultipleInstancesProhibited</key><true/>
<key>NSHighResolutionCapable</key><true/>
<key>NSMicrophoneUsageDescription</key><string>櫃檯小妹需要聽你說話。</string>
</dict></plist>
PL
# ad-hoc 簽章：重新編譯後 macOS 可能會重新詢問麥克風權限。
codesign --force --sign - "$APP"
if [[ ${COUNTER_DEV:-} == 1 ]]; then echo "已產出測試版 $APP（$BUNDLE_ID）"; exit 0; fi
# ditto：檔名 UTF-8、不帶資源分支；zip 裡只有一個 App。
rm -f "dist/櫃檯小妹.zip"
ditto -c -k --norsrc --keepParent "$APP" "dist/櫃檯小妹.zip"
echo "已產出 $APP 與 dist/櫃檯小妹.zip（版本 $VERSION・$BUILD）"

if [[ ${1:-} == install ]]; then
  mkdir -p ~/Applications
  rm -rf ~/Applications/櫃檯小妹.app
  cp -R "$APP" ~/Applications/
  echo "已安裝到 ~/Applications/櫃檯小妹.app"

fi
