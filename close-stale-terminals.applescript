-- 關掉語音留下、已經結束的終端機視窗（標題有「語音」或檔名有 voice-／edge.command）。
-- 還在跑的視窗（busy）不碰。用視窗 id 不用序號：關掉一個之後序號會變，會關錯視窗（關掉了錄聲紋中的視窗）。
tell application "Terminal"
	set targets to {}
	repeat with w in windows
		try
			set n to name of w
			if (n contains "語音" or n contains "voice-" or n contains "edge.command" or n contains "cleanup.command") then
				if not (busy of selected tab of w) then set end of targets to id of w
			end if
		end try
	end repeat
	repeat with wid in targets
		try
			close (first window whose id is wid)
		end try
	end repeat
end tell
