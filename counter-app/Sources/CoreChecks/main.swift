import Foundation
import CounterCore

var failures = 0
var count = 0
func check(_ ok: Bool, _ name: String, line: Int = #line) {
    count += 1
    if !ok { failures += 1; print("FAIL (line \(line)): \(name)") }
}

// 協定：欄位與 duplex/tts_worker.py 送出的一致（ep/text/turn/sr/synth_s/wav=base64 int16）
let pcm = Data([1, 0, 2, 0, 3, 0])
let audioJSON = #"{"type":"audio","ep":3,"text":"好～","turn":1,"sr":24000,"synth_s":1.1,"wav":"\#(pcm.base64EncodedString())"}"#
check(parseServerMessage(audioJSON) == .audio(.init(ep: 3, text: "好～", sampleRate: 24000, pcm: pcm, turn: 1)), "parse audio (with turn)")
check(parseServerMessage(#"{"type":"ready"}"#) == .ready, "parse ready")
check(parseServerMessage(#"{"type":"stop","ep":7}"#) == .stop(ep: 7), "parse stop")
check(parseServerMessage(#"{"type":"you","text":"你好"}"#) == .you("你好"), "parse you")
check(parseServerMessage(#"{"type":"turn_end"}"#) == .turnEnd, "parse turn_end")
check(parseServerMessage(#"{"type":"error","text":"x"}"#) == .error("x"), "parse error")
check(parseServerMessage("not json") == .unknown, "bad json")
check(parseServerMessage(#"{"type":"audio","ep":1}"#) == .unknown, "audio missing wav")
check(parseServerMessage(#"{"type":"stop"}"#) == .unknown, "stop missing ep")

// stop 之後舊 ep 的音訊要丟；新連線要能歸零
var gate = PlaybackGate()
check(gate.accepts(0), "gate initial")
gate.stop(ep: 5)
check(!gate.accepts(4), "old ep dropped after stop")
check(gate.accepts(5) && gate.accepts(6), "current/newer ep accepted")
gate.reset()
check(gate.accepts(1), "gate reset on new connection")

// 插話偵測：沿用網頁版（> 0.02 連續 250 ms、她正在播）
var d = BargeDetector()
check(!d.feed(rms: 0.05, assistantPlaying: true), "barge 100ms")
check(!d.feed(rms: 0.05, assistantPlaying: true), "barge 200ms")
check(d.feed(rms: 0.05, assistantPlaying: true), "barge 300ms fires")
var np = BargeDetector()
check((0..<5).allSatisfy { _ in !np.feed(rms: 0.05, assistantPlaying: false) }, "no barge when not playing")
var quiet = BargeDetector()
check((0..<10).allSatisfy { _ in !quiet.feed(rms: 0.005, assistantPlaying: true) }, "no barge when quiet")
var blip = BargeDetector()
check(!blip.feed(rms: 0.05, assistantPlaying: true), "blip 1")
for _ in 0..<3 { _ = blip.feed(rms: 0, assistantPlaying: true) }
check(!blip.feed(rms: 0.05, assistantPlaying: true) && !blip.feed(rms: 0.05, assistantPlaying: true), "short blip after silence does not barge")
var many = BargeDetector()
var fired = 0
for _ in 0..<8 where many.feed(rms: 0.05, assistantPlaying: true) { fired += 1 }
check(fired == 2, "fires once per 300ms stretch, not every frame (got \(fired))")

// 燈號
check(Light.current(active: false, connected: false, assistantPlaying: false) == .off, "light off")
check(Light.current(active: true, connected: false, assistantPlaying: false) == .error, "light error")
check(Light.current(active: true, connected: true, assistantPlaying: false) == .listening, "light listening")
check(Light.current(active: true, connected: true, assistantPlaying: true) == .speaking, "light speaking")
check(Light.off.emoji == "⚪" && Light.listening.emoji == "🟢" && Light.speaking.emoji == "🔵", "light emoji")

// 回音判定與音量
check(echoVerdict(noiseRms: 0.002, residualRms: 0.006, referenceRms: 0.1).pass, "echo pass")
check(!echoVerdict(noiseRms: 0.002, residualRms: 0.04, referenceRms: 0.1).pass, "echo fail")
check(!echoVerdict(noiseRms: 0, residualRms: 0, referenceRms: 0.03, micSilent: true).pass, "silent mic must not pass the echo check")
check(echoVerdict(noiseRms: 0.0001, residualRms: 0.0001, referenceRms: 0.03, micSilent: false).pass, "quiet but alive mic passes")
check(rms(ofInt16: []) == 0, "rms empty")
check(abs(rms(ofInt16: [16384, -16384]) - 0.5) < 1e-6, "rms value")
let floats: [Float] = [0.5, -0.5]
check(floats.withUnsafeBufferPointer { abs(rms(ofFloat: $0) - 0.5) < 1e-6 }, "rms float value")
check([Float]().withUnsafeBufferPointer { rms(ofFloat: $0) } == 0, "rms float empty")
check(BargeDetector().threshold == bargeThreshold && bargeThreshold == 0.02, "shared barge threshold")

// 本地插話後，服務的 stop 還沒到之前，同一個 ep 的在途音訊也要丟；stop 到了才恢復
var g2 = PlaybackGate()
g2.stop(ep: 3)
check(g2.accepts(3), "gate accepts current ep")
g2.mute()
check(!g2.accepts(3) && !g2.accepts(4), "muted after local barge drops in-flight audio")
g2.stop(ep: 4)
check(g2.accepts(4) && !g2.accepts(3), "stop with new ep unmutes")
g2.mute(); g2.reset()
check(g2.accepts(0), "reset clears mute")

// 她沒在講時累積的話，不能讓她一開口就被插話
var pre = BargeDetector()
for _ in 0..<4 { _ = pre.feed(rms: 0.05, assistantPlaying: false) }
check(!pre.feed(rms: 0.05, assistantPlaying: true), "speech before she starts does not barge on her first frame")

// 回音檢查：短暫但持續的尖峰不能被整段平均沖淡
var spiky = [Float](repeating: 0.001, count: 30)
for i in 10..<13 { spiky[i] = 0.03 }
check(peakSustainedRms(frames: spiky) >= 0.029, "sustained spike is found")
check(peakSustainedRms(frames: spiky) > bargeThreshold, "spike would trigger barge → echo check must fail")
check(peakSustainedRms(frames: [0.01]) == 0.01 && peakSustainedRms(frames: []) == 0, "peakSustained edge cases")
check(peakSustainedRms(frames: [0.001, 0.05, 0.001]) < 0.03, "single-frame blip is not sustained")

// 對話紀錄（Transcript）
func texts(_ t: Transcript) -> [String] { t.entries.map(\.text) }
var cap = Transcript(maxEntries: 3)
cap.appendYou("你", at: 1); cap.appendYou("好", at: 2)
check(cap.entries.count == 1 && cap.entries[0].text == "你好" && cap.entries[0].role == .you && cap.entries[0].time == 1,
      "you fragments join one line, keep first time")
cap.endTurn(); cap.appendYou("再", at: 3)
check(cap.entries.count == 2 && cap.entries[1].text == "再", "new you line after turn end")
cap.appendHer("好～", turn: 1, at: 4); cap.appendHer("沒問題", turn: 1, at: 5)
check(cap.entries.last?.text == "好～沒問題" && cap.entries.last?.turn == 1, "her sentences of one turn share a line")
check(cap.entries.count == 3 && cap.entries[0].text == "你好", "three lines, nothing trimmed yet")
cap.appendHer("下一輪", turn: 2, at: 6)
check(cap.entries.last?.turn == 2 && cap.entries.count == 3, "different turn starts a new line")
check(cap.entries[0].text == "再", "oldest line trimmed once maxEntries exceeded")
cap.clear()
check(cap.entries.isEmpty, "clear")
var cap2 = Transcript()
cap2.appendYou("問", at: 1); cap2.endTurn(); cap2.appendHer("答", turn: 1, at: 2)
cap2.appendYou("再問", at: 3); cap2.endTurn(); cap2.appendHer("新答", turn: 1, at: 4)  // 服務重啟，turn 又從 1 開始
check(texts(cap2) == ["問", "答", "再問", "新答"], "same turn after a newer you line starts a new line, in order")
var cap3 = Transcript()
cap3.appendYou("問", at: 1); cap3.endTurn(); cap3.appendHer("好～", turn: 1, at: 2)
cap3.appendYou("嗯", at: 3)                    // 她講到一半，你的零碎片段（沒到插話）
cap3.appendHer("沒問題", turn: 1, at: 4)
check(texts(cap3) == ["問", "好～沒問題", "嗯"], "her sentence is not split by a stray you fragment")
var cap4 = Transcript()
var mid = Transcript(); mid.appendHer("它說 遠端機 的 A", turn: 3, at: 1); mid.endTurn(); mid.appendHer("pp 已經更新", turn: 3, at: 2, continuing: true)
check(mid.entries.count == 1 && mid.entries[0].text == "它說 遠端機 的 App 已經更新", "逐字顯示到一半這輪結束：後半段接回同一個泡泡")
cap4.appendYou("A", at: 1); cap4.appendHer("B", turn: 1, at: 2); cap4.appendYou("C", at: 3)  // 沒有 turn_end
check(texts(cap4) == ["A", "B", "C"], "you text after her line starts a new line, keeps order")
var typed = Transcript()
typed.appendHer("上一輪", turn: 1, at: 1); typed.appendTyped("打字問", at: 2); typed.appendHer("文字答", turn: 1, at: 3)
check(texts(typed) == ["上一輪", "打字問", "文字答"] && typed.entries[1].role == .typed, "typed line is its own turn; reply starts a new line")
typed.appendSystem("連不上", at: 4)
check(typed.entries.last?.role == .system, "system line")

// 畫面只重畫改過的部分：changedFrom／revision
var ct = Transcript(maxEntries: 4)
ct.appendYou("a", at: 1); ct.endTurn(); ct.appendHer("b", turn: 1, at: 2)
check(ct.changedFrom == 0 && ct.revision == 0, "new lines mark from the first new one")
ct.markDrawn(); ct.appendYou("嗯", at: 3); ct.markDrawn()
ct.appendHer("c", turn: 1, at: 4)   // 接回第 1 則（不是最後一則）
check(ct.changedFrom == 1 && texts(ct) == ["a", "bc", "嗯"], "editing an earlier her line marks that line")
let r0 = ct.revision
ct.appendTyped("t", at: 5); ct.appendSystem("s", at: 6)
check(ct.revision == r0 + 1 && ct.entries.count == 4, "dropping the oldest line is a structural change")
ct.mergeHistory([Entry(id: 1, time: 0, role: .her, text: "h")])
check(ct.revision == r0 + 2 && ct.oldestID == 1, "merging history is a structural change; oldest id is the first entry")
ct.clear()
check(ct.revision == r0 + 3 && ct.oldestID == nil, "clear is a structural change")

// 歷史分段合併與去重
func e(_ id: Int, _ t: Double, _ text: String) -> Entry { Entry(id: id, time: t, role: .her, text: text, turn: nil) }
var h = Transcript()
check(h.mergeHistory([e(5, 50, "e"), e(6, 60, "f")]) == 2 && texts(h) == ["e", "f"] && h.oldestID == 5, "first page")
check(h.mergeHistory([e(3, 30, "c"), e(4, 40, "d"), e(5, 50, "e")]) == 2 && texts(h) == ["c", "d", "e", "f"], "older page prepended, overlap deduped")
check(h.mergeHistory([e(4, 40, "d")]) == 0, "nothing new")
check(h.oldestID == 3, "oldest id after merge")
h.appendYou("即時", at: 100)
check(h.mergeHistory([e(1, 10, "a"), e(2, 20, "b")]) == 2 && texts(h) == ["a", "b", "c", "d", "e", "f", "即時"],
      "older page while live lines exist: live stays at the bottom")
var h2 = Transcript()
h2.appendYou("剛剛講的", at: 100)
check(h2.mergeHistory([e(7, 90, "之前"), e(8, 100, "剛剛講的"), e(9, 101, "她回的")]) == 1 && texts(h2) == ["之前", "剛剛講的"],
      "history overlapping the live session is skipped")
let pageJSON = #"{"entries":[{"id":1,"t":10.5,"role":"you","text":"嗨","turn":null},{"id":"x"},{"id":2,"t":11,"role":"typed","text":"打字"},{"id":3,"t":12,"role":"system","text":"no"},{"id":4,"t":13,"role":"her","text":"好","turn":2}],"more":true}"#
let page = parseHistoryPage(Data(pageJSON.utf8))
check(page?.more == true && page?.entries.map(\.id) == [1, 2, 4] && page?.entries[2].turn == 2 && page?.entries[1].role == .typed,
      "history page parsed, bad and system entries skipped")
check(parseHistoryPage(Data("nope".utf8)) == nil && parseHistoryPage(Data("{}".utf8)) == nil, "broken history page rejected")
check(historyURL(from: URL(string: "ws://127.0.0.1:7870/ws")!)?.absoluteString == "http://127.0.0.1:7870/history?limit=100", "local history url")
check(historyURL(from: URL(string: "wss://g.example.dev/ws")!, before: 42, limit: 50)?.absoluteString == "https://g.example.dev/history?limit=50&before=42",
      "gateway history url with cursor")
check(historyURL(from: URL(string: "http://x/ws")!) == nil, "non-websocket url rejected")
check(historyClearURL(from: URL(string: "wss://g.example.dev/ws")!)?.absoluteString == "https://g.example.dev/history/clear", "clear url")
check((try? JSONSerialization.jsonObject(with: Data(encodeAskContextMessage("關於「a\"b」：").utf8))) as? [String: String]
      == ["type": "ask_context", "text": "關於「a\"b」："], "問小妹 context is JSON type ask_context")
check(parseServerMessage(encodeTypedMessage("你好\n\"x\"")) == .unknown && encodeTypedMessage("a").contains(#""type":"text""#), "typed message is JSON type text")
check(typedMaxLength == 2000 && typedLength("你好a") == 3 && typedLength("👍🏽") == 2, "typed length counts Unicode scalars like Python len")
check(parseServerMessage(#"{"type":"reply","text":"好","turn":3}"#) == .reply(text: "好", turn: 3), "parse reply")
check(parseServerMessage(#"{"type":"notice","text":"紀錄暫停"}"#) == .notice("紀錄暫停"), "parse notice")
check(parseServerMessage(#"{"type":"switchboard","state":"idle"}"#) == .switchboard(.idle), "parse switchboard idle")
let sbJSON = #"{"type":"switchboard","state":"connected","target":{"id":"abc123","no":3,"name":"demo-workflow"}}"#
check(parseServerMessage(sbJSON) == .switchboard(.init(connected: true, id: "abc123", no: 3, name: "demo-workflow")),
      "parse switchboard connected")
check(parseServerMessage(#"{"type":"switchboard","state":"connected"}"#) == .unknown, "switchboard connected without target is unknown")
check(parseServerMessage(#"{"type":"switchboard","state":"wat"}"#) == .unknown, "unknown switchboard state")
check(encodeConnectMessage(id: "abc123") == #"{"id":"abc123","type":"connect"}"#, "encode connect")
check(encodeHangupMessage() == #"{"type":"hangup"}"#, "encode hangup")
func encodedObject(_ s: String) -> [String: Any]? {
    (try? JSONSerialization.jsonObject(with: Data(s.utf8))) as? [String: Any]
}
let recOn = encodedObject(encodeRecordingMessage(enabled: true))
check(recOn?["type"] as? String == "record_turns" && recOn?["enabled"] as? Bool == true, "encode recording on")
let recOff = encodedObject(encodeRecordingMessage(enabled: false))
check(recOff?["type"] as? String == "record_turns" && recOff?["enabled"] as? Bool == false, "encode recording off")

// 第二輪審查：歷史的舊行（服務重啟前的 turn 0）不能被這場新的回答接上去
var re = Transcript()
re.mergeHistory([Entry(id: 2, time: 10, role: .her, text: "舊回答", turn: 0)])
re.appendHer("新", turn: 0, at: 20); re.appendHer("回答", turn: 0, at: 21)
check(texts(re) == ["舊回答", "新回答"] && re.entries[1].id == nil, "new her turn 0 starts its own line; history line untouched; same-turn fragments join")
re.clear(); re.appendHer("清除後", turn: 0, at: 30)
check(texts(re) == ["清除後"], "first turn after clear is a new line")
var reYou = Transcript()
reYou.mergeHistory([Entry(id: 1, time: 1, role: .you, text: "舊的你", turn: nil)])
reYou.appendYou("新的你", at: 5)
check(texts(reYou) == ["舊的你", "新的你"], "you text never continues a history line")

// 翻頁游標：跟 Transcript 留下幾則無關
var cur = HistoryCursor()
check(cur.before == nil && cur.more, "cursor starts at the newest")
cur.advance(with: HistoryPage(entries: [e(8, 80, "h"), e(9, 90, "i")], more: true))
check(cur.before == 8 && cur.more, "cursor moves to the oldest id fetched")
var filtered = Transcript(); filtered.appendYou("即時", at: 50)
let whole = HistoryPage(entries: [e(6, 60, "f"), e(7, 70, "g")], more: true)  // 時間都晚於即時內容 → 全被濾掉
check(filtered.mergeHistory(whole.entries) == 0, "a page can be entirely filtered out")
cur.advance(with: whole)
check(cur.before == 6 && cur.more, "filtered page still advances the cursor and keeps more")
cur.advance(with: HistoryPage(entries: [e(6, 60, "f")], more: true))
check(!cur.more && cur.before == 6, "a page that does not move the cursor stops paging (no endless re-read)")
var cur2 = HistoryCursor(); cur2.advance(with: HistoryPage(entries: [], more: false))
check(!cur2.more, "empty page: nothing more")

// 日期分隔與匯出
var tpe = Calendar(identifier: .gregorian); tpe.timeZone = TimeZone(identifier: "Asia/Taipei")!
let day1 = 1_762_819_200.0  // 2025-11-11 08:00 台北
check(needsDateDivider(previous: nil, current: day1, calendar: tpe), "first entry gets a divider")
check(!needsDateDivider(previous: day1, current: day1 + 3600, calendar: tpe), "same day: no divider")
check(needsDateDivider(previous: day1, current: day1 + 86_400, calendar: tpe), "next day: divider")
let exported = exportText([Entry(time: day1, role: .you, text: "早"), Entry(time: day1 + 60, role: .her, text: "早安"),
                           Entry(time: day1 + 86_400, role: .typed, text: "隔天")], timeZone: tpe.timeZone)
check(exported == "── 2025-11-11 ──\n08:00 你：早\n08:01 小妹：早安\n\n── 2025-11-12 ──\n08:00 你（打字）：隔天\n", "export text format (got \(exported))")

// 逐字顯示的時間表、背景透明度
check(typingOffsets(count: 0, start: 1, duration: 2).isEmpty, "typing: empty text")
let offs = typingOffsets(count: 4, start: 1, duration: 2)
check(offs.count == 4 && offs[0] == 1 && abs(offs[3] - (1 + 2 * 0.9 * 0.75)) < 1e-9, "typing: starts at playback, 90% spread")
check(clampOpacity(0.1) == 0.1 && clampOpacity(-1) == 0 && clampOpacity(2) == 1 && clampOpacity(0.55) == 0.55, "opacity clamped to 0–100%")
check(glassFillScale(opacity: 0) == 0.5 && glassFillScale(opacity: 0.15) == 0.75 && glassFillScale(opacity: 0.3) == 1
      && glassFillScale(opacity: 1) == 1 && glassFillScale(opacity: -3) == 0.5, "glass fill thins to half below 30%, never to nothing")
check(nameplatePadAlpha(opacity: 0) == 1 && nameplatePadAlpha(opacity: 0.15) == 1 && abs(nameplatePadAlpha(opacity: 0.325) - 0.5) < 1e-9
      && nameplatePadAlpha(opacity: 0.5) == 0 && nameplatePadAlpha(opacity: 1) == 0 && nameplatePadAlpha(opacity: -1) == 1,
      "name pads: full at low haze, fade out by 50%")
do {  // 整片視窗的折射
    let (w, h) = (820.0, 640.0)
    let o = { (x: Double, y: Double) in GlassRefraction.offset(x: x, y: y, width: w, height: h) }
    let wave = GlassRefraction.ripple * 1.5  // 波最多加減這麼多
    let rw = GlassRefraction.rimWidth
    check(o(rw, 320).dx > 25 && o(820 - rw, 320).dx < -25 && o(410, rw).dy > 25 && o(410, 640 - rw).dy < -25, "refraction: just inside every edge the backdrop is pulled inward")
    check(abs(o(0, 320).dx) <= wave && abs(o(820, 320).dx) <= wave && abs(o(410, 0).dy) <= wave && abs(o(410, 640).dy) <= wave, "refraction: nothing but the ripple right at the edge, so the picture joins up with what is outside")
    check(abs(o(410, 320).dx) <= wave && abs(o(410, 320).dy) <= wave, "refraction: the centre only has the ripple")
    check(o(100, 320).dx > wave && o(200, 320).dx > o(300, 320).dx - 2 * wave && o(720, 320).dx < -wave, "refraction: the dome reaches well inside, not just the rim")
    check(o(rw, 320).dx - o(1, 320).dx > 20 && o(rw, 320).dx - o(rw + 24, 320).dx < 8, "refraction: the rim squeezes hard, the dome lets go slowly")
    // 取樣點一路往前（每 0.5 點至少走 0.15 點）：邊上才不會把後面的東西鏡射、或拉長三倍以上變成條紋（大小視窗、四個邊都要）
    for (ww, hh) in [(820.0, 640.0), (300.0, 200.0), (1920.0, 1080.0)] {
        var folds = 0
        for y in stride(from: 0.0, through: hh, by: 37) {
            var last = -Double.infinity
            for x in stride(from: 0.0, through: ww, by: 0.5) { let s = x + GlassRefraction.offset(x: x, y: y, width: ww, height: hh).dx; if s < last + 0.15 { folds += 1 }; last = s }
        }
        for x in stride(from: 0.0, through: ww, by: 37) {
            var last = -Double.infinity
            for y in stride(from: 0.0, through: hh, by: 0.5) { let s = y + GlassRefraction.offset(x: x, y: y, width: ww, height: hh).dy; if s < last + 0.15 { folds += 1 }; last = s }
        }
        check(folds == 0, "refraction: sampling keeps moving forward, so nothing is mirrored or stretched into streaks (\(Int(ww))x\(Int(hh)): \(folds))")
    }
    var worst = 0.0, bent = 0
    for x in stride(from: 0.0, through: w, by: 20) { for y in stride(from: 0.0, through: h, by: 20) {
        let p = o(x, y); worst = max(worst, abs(p.dx), abs(p.dy)); if abs(p.dx) + abs(p.dy) > 0.5 { bent += 1 }
    } }
    check(worst <= GlassRefraction.maxOffset, "refraction: never beyond the map's full scale")
    check(bent > 42 * 33 * 9 / 10, "refraction: over 90% of the surface bends the backdrop")
    let small = GlassRefraction.offset(x: 24, y: 100, width: 300, height: 200).dx
    check(small < o(rw, 320).dx - 5 && small > 2 * wave, "refraction: small windows bulge less")
    check(GlassRefraction.mapValue(0) == 32768 && GlassRefraction.mapValue(GlassRefraction.maxOffset) == 65535 && GlassRefraction.mapValue(-GlassRefraction.maxOffset) == 0
          && GlassRefraction.mapValue(999) == 65535, "refraction map: zero in the middle, positive offsets above it, clamped")
    let m = GlassRefraction.map(width: w, height: h, cols: 4, rows: 2)
    check(m.count == 32 && m[2] == 65535 && m[3] == 65535 && m[0] > 32768 && m[12] < 32768 && m[1] < 32768 && m[17] > 32768,
          "refraction map: RGBA rows from the top; left and right pull opposite ways, and so do top and bottom (vertical is stored negated)")
    check(GlassRefraction.map(width: w, height: h, cols: 0, rows: 5).isEmpty, "refraction map: empty size gives nothing")
    // 小片（泡泡、輸入列、膠囊、工作欄以外的玻璃片）：同一種形狀縮小，沒有波
    let p = { (x: Double, y: Double, ww: Double, hh: Double) in GlassRefraction.offset(x: x, y: y, width: ww, height: hh, pill: true) }
    check(p(0, 18, 300, 36).dx == 0 && p(300, 18, 300, 36).dx == 0 && p(150, 0, 300, 36).dy == 0 && p(150, 36, 300, 36).dy == 0 && p(150, 18, 300, 36).dx == 0 && p(150, 18, 300, 36).dy == 0,
          "pill refraction: nothing at the edge or in the middle (no ripple on a small pane)")
    check(p(8, 18, 300, 36).dx > 2.5 && p(292, 18, 300, 36).dx < -2.5 && p(150, 8, 300, 36).dy > 2.5 && p(150, 28, 300, 36).dy < -2.5, "pill refraction: a 36-point capsule still pulls its rim inward by a few points")
    check(p(10, 60, 400, 120).dx == GlassRefraction.pillBulge && p(10, 60, 400, 120).dx < o(GlassRefraction.rimWidth, 320).dx / 3, "pill refraction: a tall bubble tops out at the pill bulge, far below the window's")
    for (ww, hh) in [(300.0, 36.0), (36.0, 36.0), (60.0, 18.0), (420.0, 130.0), (12.0, 12.0)] {
        var folds = 0
        for y in stride(from: 0.0, through: hh, by: 3) {
            var last = -Double.infinity
            for x in stride(from: 0.0, through: ww, by: 0.5) { let s = x + p(x, y, ww, hh).dx; if s < last + 0.15 { folds += 1 }; last = s }
        }
        for x in stride(from: 0.0, through: ww, by: 3) {
            var last = -Double.infinity
            for y in stride(from: 0.0, through: hh, by: 0.5) { let s = y + p(x, y, ww, hh).dy; if s < last + 0.15 { folds += 1 }; last = s }
        }
        check(folds == 0, "pill refraction: sampling keeps moving forward on small panes too (\(Int(ww))x\(Int(hh)): \(folds))")
    }
    let pm = GlassRefraction.map(width: 300, height: 36, cols: 4, rows: 2, pill: true), wm = GlassRefraction.map(width: 300, height: 36, cols: 4, rows: 2)
    check(pm.count == 32 && pm != wm, "refraction map: the pill profile gives its own map")
}
check(windowGlassSoftness(opacity: 0) == 0.6 && abs(windowGlassSoftness(opacity: 0.15) - 6.3) < 1e-9 && windowGlassSoftness(opacity: 0.3) == 12 && windowGlassSoftness(opacity: 1) == 12,
      "window glass blurs along with the haze below 30%, so there is no sharp ghost under the half-faded blur")
check(windowGlassFallbackTag == "window-glass: FALLBACK", "the fallback log line keeps the string people grep for")
check(backdropBlurAlpha(opacity: 0) == 0 && backdropBlurAlpha(opacity: 0.15) == 0.5 && backdropBlurAlpha(opacity: 0.3) == 1
      && backdropBlurAlpha(opacity: 1) == 1, "blur fades out below 30% and is gone at 0")
for dark in [false, true] {
    check(backdropTintAlpha(opacity: 0, dark: dark) == 0, "0% is fully clear: no tint (dark=\(dark))")
}
check(clampOpacity(nil) == 0.5 && clampOpacity(.nan) == 0.5 && clampOpacity(-.infinity) == 0.5, "opacity bad values fall back to the default 50%")
// 霧度 → 壓色：最透時幾乎不壓（後面的顏色透得出來）、越往右越霧、最霧仍不是全黑／全白
for dark in [true, false] {
    let lo = backdropTintAlpha(opacity: 0.3, dark: dark), mid = backdropTintAlpha(opacity: 0.65, dark: dark), hi = backdropTintAlpha(opacity: 1, dark: dark)
    check(lo <= 0.1 && lo < mid && mid < hi && hi <= 0.85, "backdrop tint: clear at the low end, monotonic, never opaque (dark=\(dark): \(lo) \(mid) \(hi))")
    check(backdropTintAlpha(opacity: 0.4123537884078212, dark: dark) < 0.2, "backdrop tint: the saved 41% stays see-through (dark=\(dark))")
    check(backdropTintAlpha(opacity: -5, dark: dark) == 0 && backdropTintAlpha(opacity: 9, dark: dark) == hi, "backdrop tint clamps (dark=\(dark))")
}
// 泡泡顏色：選項、儲存值對應、兩邊對比
check(Set(bubblePresets.map(\.id)).count == bubblePresets.count && Set(bubblePresets.map(\.label)).count == bubblePresets.count, "bubble presets: unique ids and labels")
check(bubblePreset(id: nil).id == defaultBubblePresetID && bubblePreset(id: "green").id == defaultBubblePresetID && bubblePreset(id: "").id == defaultBubblePresetID,
      "bubble preset: unset or unknown falls back to the default")
check(bubblePresets.allSatisfy { bubblePreset(id: $0.id) == $0 }, "bubble preset: every saved id round-trips")
check(bubblePreset(id: "clear").rgb == nil && bubblePreset(id: "rose").label == "玫瑰", "bubble preset lookup")
for p in bubblePresets {
    for dark in [true, false] {
        let her = bubbleFill(p, right: false, dark: dark), you = bubbleFill(p, right: true, dark: dark)
        check(her == bubbleFill(bubblePresets[0], right: false, dark: dark), "\(p.id): her bubble is the same neutral glass for every preset")
        check(you != her && you.a <= 0.35 || (p.rgb == nil && you.a - her.a <= 0.21), "\(p.id): your bubble is a light tint, distinguishable from hers (dark=\(dark))")
        if let c = p.rgb { check(you.r == c[0] && you.g == c[1] && you.b == c[2], "\(p.id): your bubble uses the preset hue") }
        else { check(you.r == 1 && you.g == 1 && you.b == 1 && you != her, "clear: your bubble is colourless, one step brighter") }
        let acc = accentColor(p, dark: dark)
        check(acc.a == 1 && accentGlyphIsDark(p, dark: dark) == (acc.luminance > 0.6), "\(p.id): accent is opaque, glyph contrast follows luminance")
    }
}
check(accentGlyphIsDark(bubblePreset(id: "clear"), dark: true) && !accentGlyphIsDark(bubblePreset(id: "clear"), dark: false)
      && !accentGlyphIsDark(bubblePreset(id: "mist"), dark: true), "accent glyph: dark on white, white on near-black and on blue")
// 外觀設定：沒存過或認不得的值回預設；每個選項存了讀得回來
check(LookStyle.saved(nil) == .glass && LookStyle.saved("classic") == .classic && LookStyle.saved("old") == .glass, "look style: default is the new look, classic round-trips")
check(BubbleMaterial.saved(nil) == .glass && BubbleMaterial.saved("solid") == .solid && BubbleMaterial.saved("") == .glass, "bubble material: default is glass, solid round-trips")
check(AppearanceChoice.saved(nil) == .system && AppearanceChoice.saved("light") == .light && AppearanceChoice.saved("dark") == .dark && AppearanceChoice.saved("Dark") == .system,
      "appearance: default follows the system, light and dark round-trip")
check(LookStyle.allCases.allSatisfy { LookStyle.saved($0.rawValue) == $0 } && BubbleMaterial.allCases.allSatisfy { BubbleMaterial.saved($0.rawValue) == $0 }
      && AppearanceChoice.allCases.allSatisfy { AppearanceChoice.saved($0.rawValue) == $0 }, "view choices: every saved value round-trips")
check(Set(LookStyle.allCases.map(\.label)).count == 2 && Set(BubbleMaterial.allCases.map(\.label)).count == 2 && Set(AppearanceChoice.allCases.map(\.label)).count == 3,
      "view choices: unique menu labels")
// 新風格的顏色：中性玻璃的底色照原型；六種顏色在淺色、深色、兩種材質下都分得出來；小妹不跟著換
for material in BubbleMaterial.allCases {
    for dark in [true, false] {
        let paints = bubblePresets.map { glassPaint($0, material: material, dark: dark) }
        let tag = "\(material.rawValue) dark=\(dark)"
        check(paints.allSatisfy { $0.control == (dark ? RGBA(0, 0, 0, 0.24) : RGBA(1, 1, 1, 0.50)) }, "glass paint \(tag): neutral glass sits on black 24% / white 50%")
        check(paints.allSatisfy { $0.her == paints[0].her }, "glass paint \(tag): her bubble is the same for every preset")
        check(material != .glass || paints.allSatisfy { $0.her == $0.control }, "glass paint \(tag): glass bubbles differ only in the colour behind")
        // 疊在一般亮度的背景上之後的顏色，兩兩要有距離（含小妹的）
        let bg = dark ? 0.2 : 0.9
        func shown(_ c: RGBA) -> [Double] { [c.r, c.g, c.b].map { $0 * c.a + bg * (1 - c.a) } }
        func apart(_ a: RGBA, _ b: RGBA) -> Double { zip(shown(a), shown(b)).map { ($0 - $1) * ($0 - $1) }.reduce(0, +).squareRoot() }
        let swatches = paints.map(\.you) + [paints[0].her]
        let closest = swatches.indices.flatMap { i in swatches.indices.filter { $0 > i }.map { apart(swatches[i], swatches[$0]) } }.min() ?? 0
        check(closest >= 0.08, "glass paint \(tag): six colours and her bubble are all told apart (closest pair \(closest))")
        for (p, g) in zip(bubblePresets, paints) {
            if let c = p.rgb {  // 同一個色相（深色模式的玻璃泡泡會壓暗，比例不變）
                let k = g.you.r / c[0]
                check(k > 0 && k <= 1 && abs(g.you.g - c[1] * k) < 1e-9 && abs(g.you.b - c[2] * k) < 1e-9 && g.accent.r == c[0] && g.accent.g == c[1] && g.accent.b == c[2],
                      "glass paint \(tag) \(p.id): your bubble and the accent use the preset hue")
            }
            // 字跟底色的亮度要差得夠多。兩種狀態都算：視窗不是 key（色疊在背景上）、是 key（色疊在變亮的玻璃上，實測深色約 0.55、淺色約 0.98）
            func lum(_ c: RGBA, over base: Double) -> Double { c.luminance * c.a + base * (1 - c.a) }
            for base in [bg, dark ? 0.55 : 0.98] {
                check(abs((g.accentTextIsDark ? 0.08 : 1) - lum(g.accent, over: base)) >= 0.35, "glass paint \(tag) \(p.id): accent text contrasts with the accent (over \(base))")
                if material == .solid && base != bg { continue }  // 實色泡泡沒有玻璃，只有疊在背景上這一種
                for bubble in [g.you, g.her] {  // 泡泡裡的字：深色模式白、淺色模式近黑
                    check(abs((dark ? 1 : 0.1) - lum(bubble, over: base)) >= 0.4, "glass paint \(tag) \(p.id): text in a bubble stays readable (\(lum(bubble, over: base)) over \(base))")
                }
            }
        }
    }
}
check(clampFontSize(5) == 11 && clampFontSize(99) == 32 && clampFontSize(17) == 17 && clampFontSize(nil) == 15 && clampFontSize(.nan) == 15,
      "font size clamped 11–32, default 15")
check(isNearTop(visibleMinY: 0) && isNearTop(visibleMinY: 39) && !isNearTop(visibleMinY: 41), "near top triggers older page")
check(anchoredScrollY(oldY: 10, addedHeight: 300) == 310 && anchoredScrollY(oldY: 10, addedHeight: -5) == 10, "scroll anchored after prepend")

// 捲動：短內容貼底、在底部的判斷、往上捲暫停跟隨、捲回或按「↓ 最新」恢復
check(bottomAlignedOffset(contentHeight: 100, viewportHeight: 400) == 300, "short transcript pushed to the bottom")
check(bottomAlignedOffset(contentHeight: 900, viewportHeight: 400) == 0, "long transcript not offset")
check(isAtBottom(visibleMaxY: 1000, documentHeight: 1000), "exactly at bottom")
check(isAtBottom(visibleMaxY: 993, documentHeight: 1000), "within tolerance counts as bottom")
check(!isAtBottom(visibleMaxY: 990, documentHeight: 1000), "beyond tolerance is not bottom")
var follow = ScrollFollow()
check(follow.following && !follow.showsJumpButton, "follows by default, no jump button")
follow.userScrolled(visibleMaxY: 600, documentHeight: 1000)
check(!follow.following && follow.showsJumpButton, "scrolling up pauses following and shows ↓ 最新")
follow.userScrolled(visibleMaxY: 1000, documentHeight: 1000)
check(follow.following && !follow.showsJumpButton, "scrolling back to the bottom resumes following")
follow.userScrolled(visibleMaxY: 300, documentHeight: 1000)
follow.jumpToLatest()
check(follow.following, "↓ 最新 resumes following")
// bug：在底部用觸控板往上捲，一開始每次只動 1–5 點（在 8 點容差內）→ 仍算「…」→ 下次重畫又被拉回底部，捲不上去。
var tiny = ScrollFollow()
tiny.userScrolled(visibleMaxY: 997, documentHeight: 1000, previousVisibleMaxY: 1000)
check(!tiny.following, "a tiny upward scroll at the bottom pauses following (was snapped back)")
tiny.userScrolled(visibleMaxY: 995, documentHeight: 1000, previousVisibleMaxY: 997)
check(!tiny.following, "moving further up keeps following paused")
tiny.userScrolled(visibleMaxY: 999, documentHeight: 1000, previousVisibleMaxY: 995)
check(tiny.following, "scrolling down back into the bottom tolerance resumes following")
var bounce = ScrollFollow()
bounce.userScrolled(visibleMaxY: 1000, documentHeight: 1000, previousVisibleMaxY: 1012)
check(bounce.following, "rubber-band return from overscroll at the bottom is not a scroll up")

// 連線設定：貼上的網址與金鑰
let folded = "wss://your-gateway.exam\nple.workers.dev/ws"
check(sanitizeServerURL(folded)?.absoluteString == "wss://your-gateway.example.workers.dev/ws", "folded URL joined back")
check(sanitizeServerURL("  wss://g.example.dev/ws \n")?.absoluteString == "wss://g.example.dev/ws", "leading/trailing whitespace removed")
check(sanitizeServerURL("wss://g.exa mple.dev/\tws")?.absoluteString == "wss://g.example.dev/ws", "inner spaces and tabs removed")
check(sanitizeServerURL("https://g.example.dev/ws") == nil && sanitizeServerURL("g.example.dev/ws") == nil, "non ws/wss rejected")
check(sanitizeServerURL("wss:///ws") == nil && sanitizeServerURL("ws://") == nil, "missing host rejected")
check(sanitizeServerURL("") == nil && isValidServerURLText("  \n ") && !isValidServerURLText("counter-voice-gateway.workers.dev/ws"),
      "blank = not set (valid); missing wss:// is invalid")
check(sanitizeServerURL("ws://127.0.0.1:7870/ws").map(isLoopbackURL) == true && sanitizeServerURL("wss://g.example.dev/ws").map(isLoopbackURL) == false,
      "loopback detection")
let key48 = String(repeating: "ab12", count: 12)
check(stripAllWhitespace("ab12 ab12\nab12") == "ab12ab12ab12", "key whitespace removed everywhere")
check(keySummary(key48) == "48 字元，開頭 ab12…結尾 ab12", "48-hex key summary shows length and ends only (got \(keySummary(key48)))")
check(keySummary(String(key48.dropLast())).hasPrefix("47 字元") && keySummary(String(key48.dropLast())).contains("提示"), "short key gets a hint")
check(keySummary(String(repeating: "z", count: 48)).contains("提示"), "non-hex key gets a hint")
check(keySummary(" \n").hasPrefix("沒有金鑰") && !keySummary(key48).contains(key48), "empty key; summary never shows the whole key")

// 泡泡：名字只標連續的第一個、時間只標同人同分鐘連續的最後一個
do {
    var utc = Calendar(identifier: .gregorian); utc.timeZone = TimeZone(identifier: "UTC")!
    let t0 = 1_794_394_800.0  // 整分鐘
    let es = [Entry(time: t0 + 1, role: .her, text: "a"), Entry(time: t0 + 20, role: .her, text: "b"),
              Entry(time: t0 + 70, role: .her, text: "c"),            // 下一分鐘：b 要標時間
              Entry(time: t0 + 75, role: .you, text: "d"), Entry(time: t0 + 80, role: .you, text: "e"),
              Entry(time: t0 + 85, role: .her, text: "f"), Entry(time: t0 + 86, role: .system, text: "g")]
    let m = bubbleMarks(es, calendar: utc)
    check(m.map(\.showName) == [true, false, false, true, false, true, false], "name only on the first bubble of a run")
    check(m.map(\.showTime) == [false, true, true, false, true, true, true], "time only on the last bubble of a same-minute run")
    check(speakerLabel(.her) == "小妹" && isRightSide(.you) && isRightSide(.typed) && !isRightSide(.her), "小妹 on the left, you on the right")
}

check(tightenCJKSpacing("現 在 再 繼 續 。") == "現在再繼續。", "CJK spaces removed (got \(tightenCJKSpacing("現 在 再 繼 續 。")))")
check(tightenCJKSpacing("我說 cloud 。好 , 繼 續") == "我說 cloud 。好 , 繼續", "spaces next to Latin text kept")

// 人聲選單
check(voicesURL(from: URL(string: "ws://127.0.0.1:7870/ws")!)?.absoluteString == "http://127.0.0.1:7870/voices", "voices URL local")
check(voicesURL(from: URL(string: "wss://g.example.dev/ws")!)?.absoluteString == "https://g.example.dev/voices", "voices URL gateway")
let vj = #"{"default": "sweetb", "voices": [{"name": "sweetb", "label": "甜 sweet-b"}, {"name": "warm", "label": "溫暖 warm"}]}"#
check(parseVoices(Data(vj.utf8))?.voices.map(\.name) == ["sweetb", "warm"] && parseVoices(Data(vj.utf8))?.defaultName == "sweetb", "parse /voices")
check(parseVoices(Data("nope".utf8)) == nil && builtinVoices.count == 6, "bad /voices → nil; builtin list has 6")
// 大腦選單（耳朵 OctoASR、嘴巴 dots 固定，只換大腦）
check(BrainPreset.allCases == [.e128, .qwenpaw, .gemini, .claude] && BrainPreset.saved("claude") == .claude && BrainPreset.saved(nil) == .e128 && BrainPreset.saved("qwenpaw") == .qwenpaw
      && BrainPreset.saved("gemini") == .gemini && BrainPreset.saved("dots") == .e128,
      "brain presets: e128-ha default, QwenPaw, Gemini 雲端, nothing else")
check(BrainPreset.gemini.title(localBrain: nil, mouth: "drama") == "Gemini 雲端（OctoASR＋Fish Drama 3）",
      "Gemini 雲端: no local brain is the normal state, not 「沒回應」")
check(encodePresetMessage(.qwenpaw).contains(#""type":"preset""#) && encodePresetMessage(.qwenpaw).contains(#""name":"qwenpaw""#)
      && encodePresetMessage(.e128).contains(#""name":"e128-ha""#), "preset message JSON")
check(BrainPreset.e128.label == "e128-ha（OctoASR）" && BrainPreset.qwenpaw.label(mouth: "drama") == "QwenPaw（OctoASR＋Fish Drama 3）"
      && BrainPreset.e128.label(mouth: "dots") == "e128-ha（OctoASR＋dots）" && BrainPreset.e128.label(mouth: "new") == "e128-ha（OctoASR＋new）",
      "preset labels name the mouth the service reports")
check(BrainPreset.e128.title(localBrain: "e128-ha") == BrainPreset.e128.label
      && BrainPreset.e128.title(localBrain: "qwenpaw") == "e128-ha（記憶體不足，暫用 QwenPaw）"
      && BrainPreset.qwenpaw.title(localBrain: "qwenpaw", mouth: "drama") == "QwenPaw（OctoASR＋Fish Drama 3）"
      && BrainPreset.qwenpaw.title(localBrain: nil) == "QwenPaw（本機大腦沒回應，Gemini 代答）", "preset titles follow the running brain")
check(parseServerMessage(#"{"type":"models","preset":"e128-ha","local_brain":"qwenpaw","asr":"octo","engine":"dots"}"#)
      == .models(.init(preset: .e128, localBrain: "qwenpaw", mouth: "dots")), "parse models")
check(parseServerMessage(#"{"type":"models","preset":"bogus","local_brain":null}"#)
      == .models(.init(preset: nil, localBrain: nil)), "models: unknown preset → nil, null local brain")
check(encodeVoiceMessage("warm").contains(#""type":"voice""#) && encodeVoiceMessage("warm").contains(#""name":"warm""#), "voice message JSON")

// 附件訊息
do {
    let jpg = Data([0xFF, 0xD8, 0xFF, 0x01])
    let m = encodeAttachMessage(images: [jpg], files: [OutgoingFile(name: "a.txt", text: "hi")], text: "這是什麼")
    let o = (try? JSONSerialization.jsonObject(with: Data(m.utf8))) as? [String: Any]
    let imgs = o?["images"] as? [[String: String]]
    check(o?["type"] as? String == "attach" && imgs?.first?["mime"] == "image/jpeg"
          && imgs?.first?["data"] == jpg.base64EncodedString() && o?["text"] as? String == "這是什麼", "attach message JSON")
    check((o?["files"] as? [[String: String]])?.first?["name"] == "a.txt", "attach message files")
    check(attachmentLabel(imageCount: 1, fileNames: ["a.txt"], text: "這是什麼") == "[圖片] [檔案 a.txt] 這是什麼", "attachment label matches the service")
    check(attachmentLabel(imageCount: 2, fileNames: [], text: "") == "[圖片] [圖片]", "label without text")
    var t = Transcript()
    t.appendAttachment(text: "[圖片] 看", images: [jpg], at: 100)
    check(t.entries.last?.images == [jpg] && t.entries.last?.role == .typed, "attachment entry keeps the image in memory")
}

// 動態：等她回覆的 •••、麥克風音量條、滑動
do {
    var w = ReplyWait()
    check(!w.visible(at: 0), "no dots before anything is sent")
    w.typedSent(at: 10)
    check(w.visible(at: 10) && w.visible(at: 20), "dots right after typed send")
    check(!w.visible(at: 41), "dots give up after the timeout")
    w.clear()
    check(!w.visible(at: 11), "dots go away when she answers / turn ends")
    w.youHeard(at: 100)
    check(!w.visible(at: 100.5), "still speaking: no dots during the pause window")
    w.youHeard(at: 100.6)
    check(!w.visible(at: 101.2) && w.visible(at: 101.5), "dots only after the last speech fragment + pause")
    check(micLevel(rms: 0) == 0 && micLevel(rms: 0.004) == 0 && micLevel(rms: .nan) == 0, "mic level: silence and noise floor are 0")
    check(micLevel(rms: 0.5) == 1 && micLevel(rms: 0.03) > 0.3 && micLevel(rms: 0.03) < 0.7, "mic level: speech mid-range, loud clamps to 1")
    check(micLevel(rms: 0.02) < micLevel(rms: 0.05), "mic level is monotonic")
    let bars = meterBars(history: [0, 0, 1, 1, 1, 1, 1])
    check(bars.count == 5 && bars[2] == 1 && bars[0] < bars[2] && bars[0] == bars[4], "meter bars: centre tallest, symmetric")
    check(meterBars(history: [1]) == [0, 0, 0, 0, 0.55], "meter bars: newest level enters from the right")
    check(meterBars(history: []) == [0, 0, 0, 0, 0], "meter bars: empty history is flat")
    // 逐字顯示改由螢幕的更新節奏推進：每一格問「現在該出現幾個字」，結果要跟原本逐字排程的時間線一致
    let ro = typingOffsets(count: 7, start: 0.5, duration: 2)
    check((0..<7).allSatisfy { revealedCount(count: 7, start: 0.5, duration: 2, elapsed: ro[$0]) == $0 + 1 }, "reveal count matches the typing offsets")
    check(revealedCount(count: 7, start: 0.5, duration: 2, elapsed: 0.49) == 0 && revealedCount(count: 7, start: 0.5, duration: 2, elapsed: 99) == 7, "reveal: nothing before start, everything after the end")
    check(revealedCount(count: 0, start: 0, duration: 1, elapsed: 5) == 0 && revealedCount(count: 3, start: 0, duration: 0, elapsed: 0) == 3, "reveal: empty text, zero duration")
    // 更新率跟著螢幕：60／100（遠端機）／120／240（主機）都跑滿，讀不到就 60
    for hz in [60.0, 100, 120, 240] {
        let r = frameRateRange(screenMaxFPS: hz)
        check(r.maximum == hz && r.preferred == hz && r.minimum == 60, "frame rate range follows a \(Int(hz)) Hz screen")
    }
    check(frameRateRange(screenMaxFPS: 30).maximum == 30 && frameRateRange(screenMaxFPS: 30).minimum == 30, "30 Hz screen: range does not ask for more than the screen has")
    check([nil, 0, -1, .nan, .infinity].allSatisfy { frameRateRange(screenMaxFPS: $0).preferred == 60 }, "unknown or bad screen rate falls back to 60")
    // 對話欄：寬視窗／全螢幕置中、最寬 760；窄視窗維持整個寬度
    check(conversationColumn(available: 352).x == 0 && conversationColumn(available: 352).width == 352, "narrow window: column is the whole width")
    check(conversationColumn(available: 1892).width == 760 && conversationColumn(available: 1892).x == 566, "full screen: column capped and centred")
    check(conversationColumn(available: 760).x == 0 && conversationColumn(available: -5).width == 0, "column edge cases")
    check(glideStart(delta: 40, viewport: 400) == 40 && glideStart(delta: 900, viewport: 400) == 240
          && glideStart(delta: -900, viewport: 400) == -240, "glide start is capped")
}

// MARK: context 用量、斷線重連帶 resume=1、工作欄
do {
    typealias Usage = ServerMessage.Usage
    // usage 事件：欄位跟 duplex/server.py 送出的一致
    check(parseServerMessage(#"{"type":"usage","context_tokens":65536,"limit":131072,"estimated":false,"session_s":754.2}"#)
          == .usage(Usage(contextTokens: 65536, limit: 131072, estimated: false, sessionSeconds: 754.2)), "parse usage")
    check(parseServerMessage(#"{"type":"usage","context_tokens":1200,"limit":131072,"estimated":true,"session_s":3}"#)
          == .usage(Usage(contextTokens: 1200, limit: 131072, estimated: true, sessionSeconds: 3)), "parse usage: estimated, integer seconds")
    check(parseServerMessage(#"{"type":"usage","context_tokens":10,"limit":100}"#) == .usage(Usage(contextTokens: 10, limit: 100)),
          "parse usage: missing estimated/session_s default to false/0")
    check(parseServerMessage(#"{"type":"usage","limit":131072}"#) == .unknown && parseServerMessage(#"{"type":"usage","context_tokens":5}"#) == .unknown,
          "usage without tokens or limit is ignored (never guessed)")
    check(parseServerMessage(#"{"type":"usage","context_tokens":5,"limit":0}"#) == .unknown
          && parseServerMessage(#"{"type":"usage","context_tokens":-1,"limit":10}"#) == .unknown
          && parseServerMessage(#"{"type":"usage","context_tokens":"many","limit":10}"#) == .unknown, "usage with a zero limit, negative or non-numeric tokens is ignored")
    // 比例、百分比、顏色門檻（超過 80% 橘、超過 95% 紅）
    let half = Usage(contextTokens: 65536, limit: 131072)
    check(half.fraction == 0.5 && half.percentText == "50%" && half.level == .normal, "usage 50%: normal")
    check(Usage(contextTokens: 80, limit: 100).level == .normal && Usage(contextTokens: 81, limit: 100).level == .high, "usage: orange only above 80%")
    check(Usage(contextTokens: 95, limit: 100).level == .high && Usage(contextTokens: 96, limit: 100).level == .critical, "usage: red only above 95%")
    check(Usage(contextTokens: 111_412, limit: 131_072).percentText == "85%" && Usage(contextTokens: 127_140, limit: 131_072).percentText == "97%", "usage percent text")
    check(Usage(contextTokens: 999, limit: 1000).percentText == "99%" && Usage(contextTokens: 1000, limit: 1000).percentText == "100%", "usage percent rounds down: 100% only when full")
    check(Usage(contextTokens: 29, limit: 100).percentText == "29%" && Usage(contextTokens: 57, limit: 100).percentText == "57%", "usage percent exact integers (no float 28.999 → 28)")
    check(durationText(seconds: 1e300).hasSuffix("分") || durationText(seconds: 1e300).hasSuffix("小時"), "duration of a huge session_s does not crash")
    check(Usage(contextTokens: 5000, limit: 1000).fraction == 1 && Usage(contextTokens: 5000, limit: 1000).percentText == "100%" && Usage(contextTokens: 0, limit: 1000).fraction == 0, "usage fraction is clamped to 0…1")
    check(groupedThousands(0) == "0" && groupedThousands(999) == "999" && groupedThousands(1000) == "1,000" && groupedThousands(131_072) == "131,072"
          && groupedThousands(1_234_567) == "1,234,567" && groupedThousands(-12_345) == "-12,345", "thousands separators")
    check(durationText(seconds: 0) == "0 秒" && durationText(seconds: 59.9) == "59 秒" && durationText(seconds: 60) == "1 分" && durationText(seconds: 725) == "12 分 5 秒",
          "duration: seconds and minutes")
    check(durationText(seconds: 3600) == "1 小時" && durationText(seconds: 3780) == "1 小時 3 分" && durationText(seconds: .nan) == "0 秒" && durationText(seconds: -5) == "0 秒",
          "duration: hours, bad values")
    // 點開看到的幾行
    let d = usageDetail(half, sessionSeconds: 725)
    check(d.tokens == "已用 65,536／上限 131,072 token" && d.percent == "佔 50%" && d.duration == "這次啟用連了 12 分 5 秒", "usage detail lines")
    check(d.explanation == "同一次啟用內她記得的內容；停用再啟用會從頭開始。", "usage detail: plain-language explanation")
    check(usageDetail(Usage(contextTokens: 1200, limit: 131_072, estimated: true), sessionSeconds: 40).percent == "佔 0%（估算）", "usage detail: estimated is labelled")
    let none = usageDetail(nil, sessionSeconds: nil)
    check(none.tokens == "還沒有數字" && none.duration == "這次啟用還沒連上" && usageDetail(nil, sessionSeconds: 8).duration == "這次啟用連了 8 秒", "usage detail: no number yet")

    // 斷線自動重連帶 resume=1；第一次連／停用再啟用不帶
    func ws(_ s: String, _ resume: Bool) -> String { webSocketURL(URL(string: s)!, resume: resume).absoluteString }
    check(ws("ws://127.0.0.1:7870/ws", true) == "ws://127.0.0.1:7870/ws?resume=1" && ws("ws://127.0.0.1:7870/ws", false) == "ws://127.0.0.1:7870/ws", "resume: local url")
    check(ws("wss://your-gateway.example.workers.dev/ws", true) == "wss://your-gateway.example.workers.dev/ws?resume=1", "resume: Cloudflare wss url")
    check(ws("wss://g.example.dev/ws?room=a%20b&x=1", true) == "wss://g.example.dev/ws?room=a%20b&x=1&resume=1", "resume: existing query kept as is, resume appended")
    check(ws("wss://g.example.dev/ws?room=a%20b&x=1", false) == "wss://g.example.dev/ws?room=a%20b&x=1", "no resume: existing query untouched")
    check(ws("wss://g.example.dev/ws?resume=1", true) == "wss://g.example.dev/ws?resume=1" && ws("wss://g.example.dev/ws?resume=0&x=1", true) == "wss://g.example.dev/ws?x=1&resume=1",
          "resume: never doubled, a stale value is replaced")
    check(ws("wss://g.example.dev/ws?resume=1", false) == "wss://g.example.dev/ws" && ws("wss://g.example.dev/ws?x=1&resume=1", false) == "wss://g.example.dev/ws?x=1",
          "first connect / manual re-activation never carries resume, even if the saved url has it")
    check(ws("wss://g.example.dev", true) == "wss://g.example.dev?resume=1" && ws("ws://[::1]:7870/ws", true) == "ws://[::1]:7870/ws?resume=1", "resume: no path, IPv6 host")
    check(webSocketURL(URL(string: "wss://g.example.dev/ws")!, resume: true).host == "g.example.dev" && webSocketURL(URL(string: "wss://g.example.dev/ws")!, resume: true).scheme == "wss",
          "resume keeps scheme and host (the key is only sent over wss or loopback)")

    // 工作清單的網址
    check(workURL(from: URL(string: "ws://127.0.0.1:7870/ws")!)?.absoluteString == "http://127.0.0.1:7870/work", "work URL local")
    check(workURL(from: URL(string: "wss://g.example.dev/ws")!)?.absoluteString == "https://g.example.dev/work", "work URL gateway")
    check(workURL(from: URL(string: "wss://g.example.dev/ws?resume=1")!)?.absoluteString == "https://g.example.dev/work" && workURL(from: URL(string: "http://x/ws")!) == nil,
          "work URL drops the query; non-websocket url rejected")

    // GET /work 的解析：欄位跟 duplex/server.py 的 work_page 一致
    let workJSON = #"""
    {"t": 1.5, "sessions_ok": true, "sessions": [
      {"id": "a1", "name": "Mac·demo-dispatch", "folder": "/x", "group": "running", "detail": "接派工程式・3 分鐘", "mine": false,
       "no": 3, "host": "session_host", "can_send": false},
      {"id": "a2", "name": "fix-ci", "folder": "", "group": "running", "detail": "Sonnet 5.5・剛開始", "mine": true},
      {"id": "a3", "name": "demo-qa", "group": "waiting", "detail": "問：要不要重跑\n11/10？", "mine": false},
      {"id": "a4", "name": "verify-hello", "group": "done", "detail": "", "mine": true},
      {"id": "a5", "name": "  ", "group": "idle", "detail": "20:57 之後沒動"},
      {"id": "a6", "name": "weird", "group": "sleeping"},
      "garbage"],
     "github": {"t": 1.0, "ok": true,
       "prs": [{"repo": "me/demo-config", "number": 7, "title": "docs", "checks": "pass"},
               {"repo": "me/voice-front-desk", "number": 12, "title": "fix ci", "checks": "fail"},
               {"repo": "me/x", "number": 3, "title": "wip", "checks": "pending"},
               {"repo": "me/y", "number": 4, "title": "", "checks": "none"}, {"repo": "me/z"}],
       "issues": [{"repo": "me/demo-config", "number": 164, "title": "roadmap"}]}}
    """#
    let snap = parseWork(Data(workJSON.utf8))
    check(snap?.sessions.count == 5 && snap?.sessionsOK == true && snap?.github?.prs.count == 4 && snap?.github?.issues.count == 1,
          "parse work: unknown groups and broken rows are skipped")
    check(snap?.sessions[2].detail == "問：要不要重跑 11/10？" && snap?.sessions[4].name == "（沒有名字）", "parse work: detail on one line, blank name gets a placeholder")
    check(snap?.sessions[0].no == 3 && snap?.sessions[0].host == "session_host" && snap?.sessions[0].canSend == false
          && snap?.sessions[0].category == "Claude", "parse work: no, host, can_send")
    check(snap?.sessions[1].no == nil && snap?.sessions[1].host == "" && snap?.sessions[1].canSend == true,
          "parse work: old server rows without directory fields still parse")
    let orcaWork = parseWork(Data(#"{"sessions":[{"id":"h1","name":"x","group":"running","no":4,"host":"orca","can_send":true}]}"#.utf8))
    check(orcaWork?.sessions.first?.category == "Orca" && orcaWork?.sessions.first?.no == 4
          && orcaWork.map { workSections($0).first?.rows.first?.labelPrefix } == "4 Orca",
          "parse work: Orca category")
    check(parseWork(Data("nope".utf8)) == nil && parseWork(Data(#"{"sessions":"x"}"#.utf8)) == nil, "parse work: broken body is nil")
    check(parseWork(Data(#"{"sessions":[],"github":null}"#.utf8)) == WorkSnapshot(sessions: [], sessionsOK: true, github: nil), "parse work: github null, sessions_ok defaults to true")
    check(parseWork(Data(#"{"sessions":[],"sessions_ok":false}"#.utf8))?.sessionsOK == false, "parse work: sessions_ok false")

    // 分段：對話（照資料夾排）、GitHub；空的不出現
    let secs = workSections(snap!)
    check(secs.map(\.id) == [.sessions, .github], "sections: sessions then github")
    check(secs.map(\.heading) == ["對話  5", "GitHub"], "section headings carry the count (GitHub has none)")
    check(secs[0].rows.map(\.name) == ["demo-qa", "Mac·demo-dispatch", "fix-ci", "verify-hello", "（沒有名字）"]
          && secs[0].rows.map(\.kind) == [.waiting, .running, .running, .done, .idle], "different folders: waiting, running, done, idle")
    check(secs[0].rows[1].detail == "接派工程式・3 分鐘" && secs[0].rows[2].detail == "小妹派的・Sonnet 5.5・剛開始", "mine rows say 小妹派的 before the detail")
    check(secs[0].rows[1].no == 3 && secs[0].rows[1].category == "Claude" && secs[0].rows[1].sendNote == "只能念"
          && secs[0].rows[1].labelPrefix == "3 Claude 只能念", "work rows: number, category and 只能念 before the name")
    check(secs[0].rows[2].labelPrefix == "" && secs[0].rows[2].canSend, "work rows: old rows without fields show no prefix")
    check(secs[0].rows[3].detail == "小妹派的", "mine with no detail")
    let gh = secs[1].rows
    check(gh.map(\.name) == ["voice-front-desk #12", "demo-config #7", "x #3", "y #4", "demo-config #164"], "github rows: failing PR first, then PRs, then issues; short repo name")
    check(gh[0].kind == .githubProblem && gh.dropFirst().allSatisfy { $0.kind == .githubOpen }, "github: red only when CI failed, otherwise orange")
    check(gh.map(\.detail) == ["CI 沒過・未合併・fix ci", "CI 通過・未合併・docs", "CI 還在跑・未合併・wip", "未合併", "未關・roadmap"], "github details in plain words")
    check(Set(secs.flatMap(\.rows).map(\.key)).count == secs.flatMap(\.rows).count, "row keys are unique")
    check(gh.map { $0.url?.absoluteString ?? "" } == ["https://github.com/me/voice-front-desk/pull/12", "https://github.com/me/demo-config/pull/7",
                                                     "https://github.com/me/x/pull/3", "https://github.com/me/y/pull/4", "https://github.com/me/demo-config/issues/164"],
          "github rows open the PR or issue")

    // 問 Claude 的長答案：markdown 畫成粗體、程式碼、條列，符號不顯示
    do {
        let md = markdownSpans("**結論：選 1**\n\n| 項目 | Fable |\n|---|:---:|\n| 價格 | `$8` |\n## 細節\n- 看 [官網](https://x.example/a)\n```\nlet a = 1\n```")
        check(md.map(\.text).joined() == "結論：選 1\n\n項目 ｜ Fable\n價格 ｜ $8\n細節\n• 看 官網\nlet a = 1", "markdown: symbols gone, table rows joined with ｜")
        check(md.contains(MarkSpan("結論：選 1", .bold)) && md.contains(MarkSpan("項目 ｜ Fable", .bold)) && md.contains(MarkSpan("$8", .code))
              && md.contains(MarkSpan("細節", .bold)) && md.contains(MarkSpan("官網", .link(URL(string: "https://x.example/a")!)))
              && md.contains(MarkSpan("let a = 1", .code)), "markdown: bold, code, heading, link, code block")
        check(markdownSpans("好～今天星期五喔。") == [MarkSpan("好～今天星期五喔。")], "plain speech stays one plain span")
        check(markdownSpans("a | b") == [MarkSpan("a | b")] && markdownSpans("2*3*4") == [MarkSpan("2*3*4")], "stray | and * are left alone")
    }

    // 她叫 App 打開對話：只收 https 的 claude.ai／github.com，對話換成 Claude App 連結，可封存的開網頁
    check(parseServerMessage(#"{"type":"open","url":"https://claude.ai/code/session_01ABC"}"#) == .open(URL(string: "claude://code/session_01ABC")!),
          "open: a session opens in the Claude App")
    check(parseServerMessage(#"{"type":"open","url":"https://claude.ai/code/session_01ABC","tag":"可封存"}"#)
          == .open(URL(string: "https://claude.ai/code/session_01ABC")!), "open: 可封存 opens the web page")
    check(parseServerMessage(#"{"type":"open","url":"file:///etc/passwd"}"#) == .unknown
          && parseServerMessage(#"{"type":"open","url":"https://evil.example/x"}"#) == .unknown, "open: other links are ignored")

    // 同專案收成一組（同一個資料夾或同一個 repo 的應該可以收合）
    check(workProject(folder: "~/projects/my-project/.claude/worktrees/app-setup") == "my-project"
          && workProject(folder: "~/projects/my-project") == "my-project"
          && workProject(folder: "/Users/x/proj/") == "proj" && workProject(folder: "~") == "" && workProject(folder: "") == "",
          "worktrees count as their repo")
    let grouped = workSections(parseWork(Data(#"""
    {"sessions": [
      {"id": "g1", "name": "a", "group": "idle", "folder": "~/projects/cfg/.claude/worktrees/x"},
      {"id": "g2", "name": "b", "group": "idle", "folder": "~/demo-shop"},
      {"id": "g3", "name": "c", "group": "idle", "folder": "~/projects/cfg"},
      {"id": "g4", "name": "d", "group": "running", "folder": "~/projects/cfg"}],
     "github": {"ok": true, "prs": [{"repo": "me/cfg", "number": 1, "title": "t", "checks": "pass"}],
                "issues": [{"repo": "me/cfg", "number": 2, "title": "u"}]}}
    """#.utf8))!)
    // 同一個資料夾不要分在「…」和「…」兩處 → 在跑的 d 和閒置的 a、c 在同一組
    let sessEntries = grouped.first { $0.id == .sessions }!.entries
    check(sessEntries.count == 2, "sessions: cfg group + demo-shop group")
    if case .group(let g) = sessEntries[0] {
        check(g.key == "sessions:cfg" && g.rows.map(\.key) == ["s:g4", "s:g1", "s:g3"] && g.heading == "cfg", "one folder, running row first")
        check(!g.foldedByDefault, "a folder with something running starts open")
    } else { check(false, "first entry is the cfg group") }
    if case .group(let g) = sessEntries[1] { check(g.heading == "demo-shop" && g.rows.map(\.key) == ["s:g2"], "a single-project row gets its own group, after the busier folder") }
    else { check(false, "second entry is the demo-shop group") }
    let noFolder = workSections(parseWork(Data(#"{"sessions": [{"id": "n1", "name": "x", "group": "idle", "folder": ""}]}"#.utf8))!)
    check(noFolder[0].entries == [.row(noFolder[0].rows[0])], "a row with no project stays a row")
    let quiet = workSections(WorkSnapshot(sessions: [.init(id: "q1", name: "a", group: .idle, folder: "~/p"), .init(id: "q2", name: "b", group: .done, folder: "~/p")]))
    if case .group(let g) = quiet[0].entries[0] { check(g.foldedByDefault && g.rows.map(\.key) == ["s:q2", "s:q1"], "done before idle; a quiet folder starts folded") }
    else { check(false, "quiet folder is a group") }
    if case .group(let g) = grouped.first(where: { $0.id == .github })!.entries[0] { check(g.rows.count == 2, "PR and issue of one repo group") }
    else { check(false, "github rows of one repo group") }

    // 清理標籤與點開的網址（duplex/server.py work_items 的 cleanup、url）
    let cleanJSON = #"""
    {"sessions": [
      {"id": "k1", "name": "最近用過", "group": "idle", "detail": "08:10 之後沒動", "cleanup": "", "url": "https://claude.ai/code/session_01AAA"},
      {"id": "k2", "name": "舊的", "group": "idle", "detail": "5 天沒動・沒有待推的改動", "cleanup": "可封存", "url": "https://claude.ai/code/session_01BBB"},
      {"id": "k3", "name": "雙胞胎", "group": "idle", "detail": "與 k4 是同一個對話", "cleanup": "重複", "url": "javascript:alert(1)"},
      {"id": "k4", "name": "壞網址", "group": "idle", "url": "http://claude.ai/x"},
      {"id": "k5", "name": "別的網站", "group": "running", "url": "https://claude.ai.evil.example/x"},
      {"id": "k6", "name": "帶帳號", "group": "running", "url": "https://u@claude.ai/x"}]}
    """#
    let clean = parseWork(Data(cleanJSON.utf8))!
    check(clean.sessions.map(\.tag) == ["", "可封存", "重複", "", "", ""], "parse work: cleanup tag")
    check(clean.sessions.map { $0.url?.absoluteString ?? "" } == ["https://claude.ai/code/session_01AAA", "https://claude.ai/code/session_01BBB", "", "", "", ""],
          "parse work: only https claude.ai / github.com links are kept")
    let idleRows = workSections(clean).first { $0.id == .sessions }!.rows.filter { $0.kind == .idle }
    check(idleRows.map(\.name) == ["舊的", "雙胞胎", "最近用過", "壞網址"] && idleRows.map(\.tag) == ["可封存", "重複", "", ""],
          "tagged idle rows come first, the rest keep the service order")
    check(idleRows[0].url?.absoluteString == "https://claude.ai/code/session_01BBB" && idleRows[1].url == nil && idleRows[0].detail == "5 天沒動・沒有待推的改動",
          "row carries its link and the reason")
    check(rowLink("https://github.com/a/b/pull/1") != nil && rowLink("https://GitHub.com/a") != nil && rowLink(nil) == nil && rowLink("") == nil
          && rowLink("https://claude.ai:8443/x") == nil && rowLink("file:///etc/passwd") == nil, "rowLink: allowlist")
    func opened(_ tag: String, _ u: String) -> String? { WorkRow(key: "k", kind: .idle, name: "n", detail: "", tag: tag, url: rowLink(u)).openURL?.absoluteString }
    check(opened("", "https://claude.ai/code/session_01BBB") == "claude://code/session_01BBB" && opened("重複", "https://claude.ai/code/session_01BBB") == "claude://code/session_01BBB",
          "session rows open in the Claude App")
    check(opened("可封存", "https://claude.ai/code/session_01BBB") == "https://claude.ai/code/session_01BBB", "可封存 rows open the web page (archive is done there)")
    check(opened("", "https://github.com/a/b/pull/1") == "https://github.com/a/b/pull/1" && opened("", "https://claude.ai/code/session_01B?x=1") == "https://claude.ai/code/session_01B?x=1"
          && opened("", "https://claude.ai/code/session_") == "https://claude.ai/code/session_"
          && opened("", "https://claude.ai/code/session_%EF%BD%81") == "https://claude.ai/code/session_%EF%BD%81" && opened("", "https://claude.ai/code/session_a/../b") == "https://claude.ai/code/session_a/../b",
          "anything else keeps its https link")
    check(idleRows[0].sessionID == "k2", "session rows carry their id")
    check(idleRows[0].ask == "關於工作欄的對話「舊的」：" && gh.last?.ask == "關於 GitHub me/demo-config 的 issue #164「roadmap」："
          && gh[1].ask == "關於 GitHub me/demo-config 的 PR #7「docs」：", "問小妹: the row is named so she can look it up")
    let cj = #"{"sessions": [{"id": "e0000003", "name": "health", "group": "waiting", "detail": "等你", "reply": "! git pull"}]}"#
    check(workSections(parseWork(Data(cj.utf8))!).flatMap(\.rows).first?.copyText == "health\n等你", "copy has name and detail (an old server's reply field is ignored)")
    let dup = workSections(WorkSnapshot(sessions: [.init(id: "", name: "same", group: .idle), .init(id: "", name: "same", group: .idle), .init(id: "k", name: "a", group: .idle), .init(id: "k", name: "b", group: .idle)]))
    check(Set(dup[0].rows.map(\.key)).count == 4, "rows without an id or with a repeated id still get distinct keys")
    check(workSections(WorkSnapshot(sessions: [])).isEmpty && workSections(WorkSnapshot(sessions: [], github: .init(ok: true))).isEmpty, "nothing anywhere: no sections")
    let onlyIdle = workSections(WorkSnapshot(sessions: (0..<24).map { .init(id: "i\($0)", name: "s\($0)", group: .idle) }))
    check(onlyIdle.count == 1 && onlyIdle[0].heading == "對話  24" && workCollapsedByDefault.isEmpty, "empty sections are not listed; nothing starts collapsed")
    let ghDown = workSections(WorkSnapshot(sessions: [], github: .init(ok: false, error: "GitHub 查不到（原因記在 主機 的 log）")))
    check(ghDown.count == 1 && ghDown[0].rows.isEmpty && ghDown[0].note == "GitHub 查不到（原因記在 主機 的 log）", "github ok:false shows the reason instead of rows")
    check(workSections(WorkSnapshot(sessions: [], github: .init(ok: false)))[0].note == "GitHub 現在查不到", "github ok:false without a reason still says so")

    // 一次抓取的結果
    check(workFetch(status: 200, data: Data(#"{"sessions":[]}"#.utf8)) == .ok(WorkSnapshot(sessions: [])), "fetch 200")
    check(workFetch(status: 200, data: Data("<html>".utf8)) == .failed("工作清單的格式看不懂") && workFetch(status: 200, data: nil) == .failed("工作清單的格式看不懂"), "fetch 200 with a broken body")
    check(workFetch(status: 404, data: nil) == .unavailable && workFetch(status: nil, data: nil) == .failed("連不到工作清單"), "fetch 404 / no connection")
    check(workFetch(status: 500, data: nil) == .failed("工作清單讀不到（主機 回應 500）") && workFetch(status: 401, data: nil) == .failed("金鑰不對，看不到工作清單"), "fetch 500 / 401")
    check(workPollDelay(after: .ok(WorkSnapshot(sessions: []))) == 5 && workPollDelay(after: .failed("x")) == 5 && workPollDelay(after: .unavailable) == 60,
          "poll every 5 s; once a minute when this entry has no /work")

    // 面板顯示什麼
    var board = WorkBoard()
    let hhmm: (Double) -> String = { "t\(Int($0))" }
    check(board.message == "讀取中…" && board.sections.isEmpty && board.footnote(time: hhmm) == nil, "board: before the first answer")
    board.apply(.failed("連不到工作清單"), at: 1)
    check(board.message == "連不到工作清單" && board.footnote(time: hhmm) == nil, "board: failure with nothing to show goes in the panel body")
    board.apply(.ok(snap!), at: 10)
    check(board.message == nil && board.sections.count == 2 && board.footnote(time: hhmm) == nil && board.updatedAt == 10, "board: a list")
    board.apply(.failed("連不到工作清單"), at: 20)
    check(board.message == nil && board.sections.count == 2 && board.footnote(time: hhmm) == "連不到工作清單・顯示 t10 的", "board: failure keeps the last list and says so at the bottom")
    board.apply(.ok(WorkSnapshot(sessions: [], sessionsOK: false)), at: 30)
    check(board.message == "現在沒有工作" && board.sections.isEmpty && board.problem == nil, "board: empty list")
    board.apply(.ok(WorkSnapshot(sessions: [.init(id: "a", name: "a", group: .running)], sessionsOK: false)), at: 31)
    check(board.footnote(time: hhmm) == "清單可能不是最新的", "board: stale sessions are flagged")
    board.apply(.unavailable, at: 40)
    check(board.message == "這台看不到工作清單" && board.sections.isEmpty && board.snapshot == nil && board.footnote(time: hhmm) == nil, "board: 404 drops the list")
    board.apply(.failed("連不到工作清單"), at: 41)
    check(board.message == "連不到工作清單" && !board.unavailable, "board: a later failure replaces the 404 message")
    board.apply(.ok(snap!), at: 50); board.reset()
    check(board == WorkBoard() && board.message == "讀取中…", "board: reset after the connection settings change")

    // 面板出現的條件：使用者開著，而且對話欄還有 420 點
    check(workPanelReserve() == 264 && !workPanelFits(windowWidth: 683) && workPanelFits(windowWidth: 684), "panel needs a 420-point conversation column")
    check(workPanelReserve(300) == 342 && !workPanelFits(windowWidth: 761, panelWidth: 300) && workPanelFits(windowWidth: 762, panelWidth: 300), "a wider panel needs a wider window")
    check(clampWorkPanelWidth(300, windowWidth: 1200) == 300 && clampWorkPanelWidth(100, windowWidth: 1200) == 200 && clampWorkPanelWidth(900, windowWidth: 2000) == 480
          && clampWorkPanelWidth(400, windowWidth: 800) == 338 && clampWorkPanelWidth(400, windowWidth: 500) == 200, "drag width: range, and the conversation keeps 420")
    check(workPanelShown(enabled: true, windowWidth: 900) && !workPanelShown(enabled: false, windowWidth: 900) && !workPanelShown(enabled: true, windowWidth: 474),
          "panel shown only when enabled and the window is wide enough")
    check(WorkPanelMenu(enabled: true, windowWidth: 900) == .shown && WorkPanelMenu(enabled: true, windowWidth: 474) == .collapsed && WorkPanelMenu(enabled: false, windowWidth: 900) == .off,
          "menu state: shown / auto-collapsed / off")
    check(!WorkPanelMenu.shown.enabledAfterClick && WorkPanelMenu.collapsed.enabledAfterClick && WorkPanelMenu.off.enabledAfterClick,
          "menu click: shown → off; auto-collapsed stays on (the window is widened instead); off → on")
}

// 舊版服務多帶的欄位不影響播放
do {
    let wav = Data([5, 0, 6, 0]).base64EncodedString()
    let extra = #"{"type":"audio","ep":3,"text":"好","sr":24000,"wav":"\#(wav)","say":"好","voice":"sweetb","sim":0.8}"#
    check(parseServerMessage(extra) == .audio(.init(ep: 3, text: "好", sampleRate: 24000, pcm: Data([5, 0, 6, 0]))),
          "audio with extra fields still plays")
}

print(failures == 0 ? "OK：\(count) 項檢查全過" : "\(failures)/\(count) 項失敗")
exit(failures == 0 ? 0 : 1)
