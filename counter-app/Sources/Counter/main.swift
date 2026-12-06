import AppKit
import SwiftUI
import AVFoundation
import ServiceManagement
import CounterCore

/// 櫃檯小妹：一個正常的 macOS App（對話視窗＋右上角選單列燈號）。連 `COUNTER_SERVER`（預設本機 7870 的語音服務）。
/// 紅色關閉／Cmd+Q＝整個結束（停收音、斷線）；黃色最小化＝照常進行。
final class Controller: NSObject, NSApplicationDelegate, NSMenuDelegate, NSMenuItemValidation {
    private let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let audio = AudioIO()
    private var echo: EchoCheck?
    private var task: URLSessionWebSocketTask?
    private var gate = PlaybackGate()
    private var barge = BargeDetector()
    private var toggleSignalSource: DispatchSourceSignal?
    private let voicePicker = VoicePicker()
    private let voicePanel = VoicePanelModel()             // 標題列「人聲」小面板的資料
    private let presetPicker = ChoicePicker<BrainPreset>(key: "preset", title: "大腦", tip: "選 e128-ha 時記憶體不夠會自動暫用 QwenPaw；選 Gemini 雲端會把本機大腦卸掉、空出記憶體（本機大腦答不出來時也由 Gemini 代答）")
    private var active = false        // 使用者按了「啟用」
    private var connected = false     // 服務回了 ready
    private var everConnected = false // 這次啟用連上過（分辨「連不上」與「斷線」）
    private var outageReported = false
    private var checking = false
    private var lastLine = ""
    private var retryWork: DispatchWorkItem?
    private var epoch = 0             // 每次連線加一，讓舊連線的回呼失效
    // 標題列的 context 用量：服務每輪結束送一次；每次啟用從頭算（停用就清掉）
    private var usage: ServerMessage.Usage?
    private var usageAt: Date?        // 上面那個數字是什麼時候收到的
    private var connectedAt: Date?    // 這次啟用第一次連上的時間
    private var usagePreview = false  // 驗證用（COUNTER_FAKE_USAGE）：沒啟用也畫出用量膠囊
    /// 驗證用（只在 COUNTER_TEST_HOOKS=1 時）：COUNTER_NO_MIC=1「啟用」時不問麥克風權限、不開收音與播放，只連線。
    /// 拿假服務驗證連線、斷線重連、用量事件時，不會跳權限視窗，也不會真的收音。
    private static let noMic: Bool = {
        let env = ProcessInfo.processInfo.environment
        return env["COUNTER_TEST_HOOKS"] == "1" && env["COUNTER_NO_MIC"] == "1"
    }()

    private let conversation = ConversationWindow()
    private var transcript = Transcript()
    private var captionGen = 0        // stop／插話／停用時加一，讓排程中的逐字顯示失效
    private var replyWait = ReplyWait()  // 「小妹正在想」的 ••• 什麼時候亮
    /// 正在逐字顯示的句子：由 display link 每一格推進（跟螢幕的更新率同步，不用計時器一個字一個字排）。
    private struct Caption {
        let chars: [Character], turn: Int?, gen: Int
        let begin: CFTimeInterval, start: Double, duration: Double
        var shown = 0
    }
    private var captions: [Caption] = []
    private var captionLink: CADisplayLink?
    private var captionTicks = 0, captionTickStart: CFTimeInterval = 0  // 驗證用：這一段逐字顯示實際每秒推進幾格
    private let notifier = Notifier()
    private var cursor = HistoryCursor()  // 往更舊的紀錄翻頁到哪裡、還有沒有更舊的
    private var historyMore: Bool { cursor.more }
    private var historyLoading = false
    private var historyFailed = false
    /// 換連線設定或清除紀錄時加一：之前送出、還在路上的紀錄請求回來時一律丟掉（不併進新的紀錄）。
    private var historyGen = 0
    private var lastHistoryError = ""
    private enum LoadAll { case complete, truncated, failed(String) }
    private var inputState: (canType: Bool, hint: String?)?  // 上次設給輸入框的狀態（沒變就不重設，免得蓋掉「沒送出」的提示）

    private lazy var settingsItem = NSMenuItem(title: "連線設定…", action: #selector(openSettings), keyEquivalent: "")
    private lazy var toggleItem = NSMenuItem(title: "", action: #selector(toggle), keyEquivalent: "")
    private lazy var echoItem = NSMenuItem(title: "回音檢查…", action: #selector(echoCheckClicked), keyEquivalent: "")
    private lazy var statusLine = NSMenuItem(title: "", action: nil, keyEquivalent: "")
    private lazy var captionLine = NSMenuItem(title: "", action: nil, keyEquivalent: "")
    private lazy var showItem = NSMenuItem(title: "顯示對話視窗", action: #selector(showWindow), keyEquivalent: "")
    private var refreshTimer: Timer?
    private var signalSource: DispatchSourceSignal?

    private let defaults = UserDefaults.standard

    func applicationDidFinishLaunching(_ n: Notification) {
        let env = ProcessInfo.processInfo.environment
        conversation.requestRedraw = { [weak self] in self?.redraw() }
        buildStatusMenu()
        buildMainMenu()
        conversation.opacity = clampOpacity(defaults.object(forKey: "windowOpacity") as? Double)
        conversation.bubbleColor = bubblePreset(id: defaults.string(forKey: "bubbleColor"))
        conversation.lookStyle = LookStyle.saved(defaults.string(forKey: "lookStyle"))
        conversation.bubbleMaterial = BubbleMaterial.saved(defaults.string(forKey: "bubbleMaterial"))
        conversation.appearance = AppearanceChoice.saved(defaults.string(forKey: "appearance"))
        conversation.fontSize = clampFontSize(defaults.object(forKey: "fontSize") as? Double)
        conversation.keepOnTop = defaults.bool(forKey: "keepOnTop")
        conversation.showsWorkPanel = defaults.object(forKey: "showWorkPanel") as? Bool ?? true  // 預設開
        conversation.onNearTop = { [weak self] in self?.loadOlder() }
        conversation.onSend = { [weak self] t in self?.sendTyped(t) ?? false }
        conversation.onAskContext = { [weak self] t in self?.sendAskContext(t) }
        conversation.onHangup = { [weak self] in self?.sendHangup() }
        conversation.work.onConnect = { [weak self] row in self?.sendConnect(row) }
        conversation.onToggle = { [weak self] in self?.toggle() }
        conversation.onNewConversation = { [weak self] in self?.newConversation() }
        conversation.onSendAttachments = { [weak self] t, items in self?.sendAttachments(t, items) ?? false }
        conversation.onScreenChange = { [weak self] in self?.captionLink?.preferredFrameRateRange = Motion.frameRate }
        presetPicker.install(in: conversation)
        presetPicker.onChange = { [weak self] in self?.sendPreset() }
        voicePicker.install(in: conversation, panel: NSHostingController(rootView: VoiceQuickPanel(m: voicePanel)))
        voicePicker.onChange = { [weak self] name in self?.sendVoice(name); self?.voicePanel.currentVoice = name }
        voicePicker.onList = { [weak self] in self?.syncVoiceOptions() }
        voicePanel.pickVoice = { [weak self] name in self?.voicePicker.select(name) }
        syncVoiceOptions()
        if env["COUNTER_TEST_HOOKS"] == "1", env["COUNTER_PREVIEW_ACCENTS"] == "1" { conversation.previewAccents = true }
        redraw()
        // 驗證用（只在 COUNTER_TEST_HOOKS=1 時）：COUNTER_NO_ACTIVATE=1 開視窗但不搶焦點（截圖時不打斷使用者）
        if env["COUNTER_TEST_HOOKS"] == "1", env["COUNTER_NO_ACTIVATE"] == "1" { conversation.showWithoutFocus() } else { conversation.show() }
        audio.onMicFrame = { [weak self] data, rms in DispatchQueue.main.async { self?.onMic(data, rms) } }
        registerLoginItem()
        refreshTimer = Timer.scheduledTimer(withTimeInterval: 0.3, repeats: true) { [weak self] _ in self?.refresh() }
        refreshTimer?.tolerance = 0.1
        refresh()
        loadRecent()
        if env["COUNTER_AUTOSTART"] == "1" { toggle() }
        if let s = env["COUNTER_EXIT_AFTER"], let t = Double(s) {  // 無頭驗證：幾秒後印狀態並結束
            DispatchQueue.main.asyncAfter(deadline: .now() + t) { [self] in logState(); NSApp.terminate(nil) }
        }
        // 驗證用：kill -USR1 <pid> 把視窗與對話狀態寫進 log。
        signal(SIGUSR1, SIG_IGN)
        let src = DispatchSource.makeSignalSource(signal: SIGUSR1, queue: .main)
        src.setEventHandler { [weak self] in self?.logState() }
        src.resume()
        signalSource = src
        // 驗證用（只在 COUNTER_TEST_HOOKS=1 時）：kill -USR2 <pid> 等於按「啟用／停用」。正式使用不開：
        // 否則同一個使用者的任何程式都能不經點擊就打開麥克風。
        signal(SIGUSR2, SIG_IGN)  // 沒開測試開關時就是忽略（預設動作會讓 App 直接結束）
        if env["COUNTER_TEST_HOOKS"] == "1" {
            let src2 = DispatchSource.makeSignalSource(signal: SIGUSR2, queue: .main)
            src2.setEventHandler { [weak self] in self?.toggle() }
            src2.resume()
            toggleSignalSource = src2
        }
        if env["COUNTER_TEST_HOOKS"] == "1", env["COUNTER_DEMO"] == "1" { runDemo(image: env["COUNTER_DEMO_IMAGE"]) }
        // 驗證用：COUNTER_HAZE_TO=<0..1> 開好 4 秒後把霧度改成這個值，走跟拉滑桿一樣的路（開著時改霧度有沒有生效）
        if env["COUNTER_TEST_HOOKS"] == "1", let s = env["COUNTER_HAZE_TO"], let v = Double(s) {
            DispatchQueue.main.asyncAfter(deadline: .now() + 4) { [weak self] in self?.conversation.opacity = clampOpacity(v) }
        }
        // 驗證用（只在 COUNTER_TEST_HOOKS=1 時）：COUNTER_FAKE_USAGE=<服務的 usage 事件 JSON>，或 none（啟用了但還沒有數字）。
        // 不啟用、不連線就把標題列的用量膠囊畫出來；事件走跟真的一樣的解析與處理。
        if env["COUNTER_TEST_HOOKS"] == "1", let s = env["COUNTER_FAKE_USAGE"] {
            usagePreview = true
            connectedAt = Date()
            if s == "none" { refresh() } else { handle(parseServerMessage(s)) }
        }
        if env["COUNTER_ECHO_ONCE"] == "1" { runEchoCheck(onDone: { exit(0) }) }  // 無頭驗證用：跑完印結果並結束
    }

    // 驗證用：量 display link 實際每秒叫幾次（kill -USR1 時跑 1 秒，結果寫進 log）。
    private var probeLink: CADisplayLink?
    private var probeCalls: [CFTimeInterval] = []

    private func probeFrameRate() {
        guard probeLink == nil else { return }
        probeCalls = []
        let link = conversation.displayLink(target: self, selector: #selector(probeFrame(_:)))
        link.add(to: .main, forMode: .common)
        probeLink = link
    }

    @objc private func probeFrame(_ link: CADisplayLink) {
        probeCalls.append(CACurrentMediaTime())
        guard let first = probeCalls.first, let last = probeCalls.last, last - first >= 1 else { return }
        link.invalidate(); probeLink = nil
        let gaps = zip(probeCalls.dropFirst(), probeCalls).map { ($0 - $1) * 1000 }.sorted()
        let mean = gaps.reduce(0, +) / Double(gaps.count)
        let mode = conversation.window.screen.flatMap { $0.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? CGDirectDisplayID }
            .flatMap { CGDisplayCopyDisplayMode($0)?.refreshRate } ?? 0
        logLine(String(format: "display link: %d callbacks in %.3fs = %.1f fps; interval mean %.2f ms, median %.2f, p99 %.2f, max %.2f; screen now %.0f Hz, max %.0f fps; requested %.0f–%.0f",
                       gaps.count, last - first, Double(gaps.count) / (last - first), mean, gaps[gaps.count / 2], gaps[min(gaps.count - 1, gaps.count * 99 / 100)],
                       gaps.last ?? 0, mode, Motion.maxFPS, link.preferredFrameRateRange.minimum, link.preferredFrameRateRange.maximum))
    }

    /// 驗證用（只在 COUNTER_TEST_HOOKS=1 且 COUNTER_DEMO=1 時）：不連服務、不開麥克風，在視窗裡演一遍會動的地方
    /// （附件方塊、帶圖的泡泡、•••、逐字顯示、音量條），錄影檢查動態用。演的內容只在記憶體裡，不會存進紀錄。
    private var demo = false

    private func runDemo(image path: String?) {
        demo = true
        conversation.previewAccents = true
        conversation.setInputEnabled(true, hint: nil)
        func at(_ t: Double, _ f: @escaping () -> Void) { DispatchQueue.main.asyncAfter(deadline: .now() + t, execute: f) }
        let pic = path.flatMap { AttachmentLoader.load(url: URL(fileURLWithPath: $0)) }
        var tick = 0
        let levels = Timer.scheduledTimer(withTimeInterval: 0.1, repeats: true) { [weak self] _ in
            tick += 1
            let talking = (tick / 12) % 2 == 0
            self?.conversation.setMicLevel(talking ? 0.35 + 0.6 * abs(sin(Double(tick) * 1.7)) : 0)
        }
        at(1.5) { [self] in if let pic { conversation.attach([pic]) } }
        at(3.0) { [self] in
            var images: [Data] = []
            if let pic, case .image(let d) = pic.kind { images = [d] }
            transcript.appendAttachment(text: attachmentLabel(imageCount: images.count, fileNames: [], text: "這張圖上寫了什麼字？請連形狀顏色一起說"), images: images, at: Date().timeIntervalSince1970)
            redraw()
            conversation.clearAttachments()
            replyWait.typedSent(at: Date().timeIntervalSince1970); syncTyping()
        }
        at(5.0) { [self] in
            let text = "欸～圖上有一個紅色的圓形，右邊還有黑色的「測試 42」跟「BANANA」字樣喔！字是粗體的，背景是白色，看起來像一張測試用的小卡片呢。"
            captions.append(Caption(chars: Array(text), turn: 9001, gen: captionGen, begin: CACurrentMediaTime(), start: 0, duration: 6.5))
            if captionLink == nil {
                let link = conversation.displayLink(target: self, selector: #selector(captionFrame(_:)))
                link.add(to: .main, forMode: .common)
                captionLink = link
            }
            captionTicks = 0; captionTickStart = CACurrentMediaTime()
            captionLink?.isPaused = false
        }
        at(12.0) { [self] in
            transcript.endTurn()
            transcript.appendTyped("謝謝，再用一句話總結", at: Date().timeIntervalSince1970); redraw()
            replyWait.typedSent(at: Date().timeIntervalSince1970); syncTyping()
        }
        at(13.6) { [self] in
            herSpoke()
            transcript.appendHer("一張紅圓配黑字的測試小卡。", turn: 9002, at: Date().timeIntervalSince1970); redraw()
        }
        at(15.5) { [self] in levels.invalidate(); conversation.setMicLevel(nil); logState() }
    }

    /// 驗證用。對話文字只有設了 COUNTER_LOG_LINES=1 才寫進 log（遠端機 不能留下對話文字）。
    private func logState() {
        probeFrameRate()
        let withText = ProcessInfo.processInfo.environment["COUNTER_LOG_LINES"] == "1"
        logLine("state: active=\(active) connected=\(connected) \(conversation.stateDescription())" +
                (withText ? " lines=\(transcript.entries.suffix(8).map { speakerLabel($0.role) + "：" + $0.text })" : ""))
    }

    // MARK: 結束：紅色關閉、Cmd+W、Cmd+Q 都走這裡

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        guard active || checking else { logLine("quit"); return .terminateNow }
        deactivate()  // 停收音、送 WebSocket 關閉框
        logLine("quit: stopped audio and closed the connection")
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { sender.reply(toApplicationShouldTerminate: true) }
        return .terminateLater
    }

    /// 點 Dock 圖示：把最小化或藏起來的視窗叫回來。
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        conversation.show(); return false
    }

    // MARK: 開關

    @objc private func toggle() { active ? deactivate() : activate() }

    private func activate() {
        guard !checking, !active else { return }
        let start = { [self] in
            guard !checking, !active else { return }  // 等權限的空檔狀態可能變了
            if !Self.noMic {
                do { try audio.start() } catch {
                    lastLine = "音訊啟動失敗：\(describe(error))"; logLine(lastLine)
                    system("音訊啟動失敗（\(error.localizedDescription)）。請檢查輸入／輸出裝置，再按一次「啟用」。")
                    refresh(); return
                }
            }
            active = true
            everConnected = false; outageReported = false  // 這次啟用還沒連上過：第一次連線不帶 resume
            usage = nil; usageAt = nil; connectedAt = nil  // 每次啟用她都從頭開始：用量也從頭
            if !conversation.window.isVisible { conversation.showWithoutFocus() }  // 啟用不搶視窗、不搶鍵盤焦點
            connect()
            conversation.work.feed.refreshNow()  // 剛啟用：工作欄馬上更新一次
            refresh()
        }
        if Self.noMic { start() } else { withMicAccess(start) }
    }

    /// 新對話：重連但不帶 resume，服務就丟掉這次的記憶從頭開始（跟停用再啟用一樣，只是不關麥克風）。沒啟用就直接啟用。
    private func newConversation() {
        guard active else { activate(); return }
        retryWork?.cancel()
        audio.stopPlayback()
        captionGen += 1
        replyWait.clear()
        everConnected = false; outageReported = false
        usage = nil; usageAt = nil; connectedAt = nil
        logLine("new conversation")
        system("新對話，小妹從這裡開始。")
        connect()
        refresh()
    }

    /// 取得麥克風權限後在主執行緒執行 `then`；沒有權限就在視窗裡說明去哪裡開。
    private func withMicAccess(_ then: @escaping () -> Void) {
        AVCaptureDevice.requestAccess(for: .audio) { [weak self] ok in
            DispatchQueue.main.async {
                guard let self else { return }
                if ok { then() } else {
                    self.lastLine = "沒有麥克風權限：系統設定 → 隱私權與安全性 → 麥克風"
                    self.system("沒有麥克風權限，小妹聽不到你。請到 系統設定 → 隱私權與安全性 → 麥克風，打開「櫃檯小妹」，再按「啟用」。")
                    self.refresh()
                }
            }
        }
    }

    private func deactivate() {
        active = false; connected = false
        retryWork?.cancel()
        epoch += 1
        task?.cancel(with: .normalClosure, reason: nil); task = nil
        audio.stopPlayback()
        audio.stop()
        captionGen += 1  // 還沒顯示的字不要再出現
        replyWait.clear()
        usage = nil; usageAt = nil; connectedAt = nil  // 停用＝這次啟用結束：用量膠囊收起來，下次從頭
        conversation.setSwitchboard(.idle)
        conversation.setMicLevel(nil)
        refresh()
    }

    // MARK: 連線

    /// 連線。這次啟用之前連上過（`everConnected`）＝App 因斷線自己重連：網址帶 `resume=1`，請服務接續同一次啟用（她不失憶）。
    /// 使用者按「啟用」（第一次、或停用後再啟用）時 `everConnected` 是 false，不帶。
    private func connect() {
        epoch += 1
        let mine = epoch
        gate.reset(); connected = false
        task?.cancel(with: .goingAway, reason: nil)
        let resume = everConnected
        logLine("connect: resume=\(resume)")
        let t = URLSession.shared.webSocketTask(with: Settings.request(resume: resume))
        task = t
        t.resume()
        receive(t, mine)
    }

    private func receive(_ t: URLSessionWebSocketTask, _ mine: Int) {
        t.receive { [weak self] result in
            DispatchQueue.main.async {
                guard let self, mine == self.epoch else { return }
                switch result {
                case .failure(let e):
                    self.connectionFailed(e, status: (t.response as? HTTPURLResponse)?.statusCode)
                case .success(let msg):
                    if case .string(let s) = msg { self.handle(parseServerMessage(s)) }
                    self.receive(t, mine)
                }
            }
        }
    }

    /// 連不上、斷線、金鑰錯：視窗裡說一次原因（同一次斷線不重複），背景時發系統通知，然後每 3 秒重試。
    private func connectionFailed(_ e: Error, status: Int?) {
        connected = false
        replyWait.clear()
        conversation.setSwitchboard(.idle)
        lastLine = "斷線：\(e.localizedDescription)"
        logLine("connection failed: status=\(status.map(String.init) ?? "-") \(describe(e))")
        if !outageReported {
            outageReported = true
            let host = Settings.serverURL.host ?? "?"
            let (kind, msg): (Notifier.Kind, String) = {
                if status == 401 { return (.error, Settings.wrongKeyMessage + "。") }
                if everConnected { return (.disconnected, "跟 主機（\(host)）斷線了，每 3 秒自動重連。") }
                let local = isLoopbackURL(Settings.serverURL)
                    ? "目前連的是這台本機（\(host)），若在 遠端機 請到 選單列 → 連線設定… 填 wss:// 網址。" : ""
                return (.unreachable, "連不上 主機 的語音服務（\(host)）：\(plain(e))。\(local)每 3 秒自動重試；請確認 主機 開著、服務有在跑、連線設定的網址正確。")
            }()
            system(msg)
            notifier.notify(kind, msg, inBackground: inBackground)
        }
        scheduleRetry()
        refresh()
    }

    /// 錯誤說明去掉句尾的「。」（接在句子中間用）。
    private func plain(_ e: Error) -> String {
        var s = e.localizedDescription
        while s.hasSuffix("。") || s.hasSuffix(".") { s.removeLast() }
        return s
    }

    private var inBackground: Bool { !NSApp.isActive || conversation.window.isMiniaturized || !conversation.window.isVisible }

    private func scheduleRetry() {
        guard active else { return }
        task?.cancel(with: .goingAway, reason: nil); task = nil
        retryWork?.cancel()
        let w = DispatchWorkItem { [weak self] in if self?.active == true { self?.connect() } }
        retryWork = w
        DispatchQueue.main.asyncAfter(deadline: .now() + 3, execute: w)
    }

    private func handle(_ m: ServerMessage) {
        let now = Date().timeIntervalSince1970
        switch m {
        case .ready:
            connected = true; lastLine = "連上了，直接說話"
            if outageReported && everConnected { system("重新連上了。") }
            everConnected = true; outageReported = false
            if connectedAt == nil { connectedAt = Date() }
            notifier.connected()
            if historyFailed { loadRecent() }
            sendVoice(voicePicker.selected)  // 每次連上都告訴服務用哪個人聲（服務重啟後會回到預設）
            sendPreset()  // 大腦組合也是
            sendRecordingPreference()  // 接通時存整句錄音的同意狀態（預設關）
        case .you(let t):
            lastLine = "你：" + t
            replyWait.youHeard(at: now)  // 講完停一下才亮 •••（還在講就不亮）
            transcript.appendYou(t, at: now); redraw()
        case .ai(let t): lastLine = "小妹：" + t
        case .audio(let a):
            guard gate.accepts(a.ep) else { return }  // stop 之後的舊 ep 音訊，丟掉
            lastLine = "小妹：" + a.text
            if let slot = audio.play(pcm: a.pcm, sampleRate: a.sampleRate) { typeOut(a, slot) }
        case .reply(let text, let turn):  // 打字那一輪：只有文字，馬上顯示
            lastLine = "小妹：" + text
            herSpoke()
            transcript.appendHer(text, turn: turn, at: now); redraw()
        case .stop(let ep): gate.stop(ep: ep); audio.stopPlayback(); captionGen += 1
        case .turnEnd: transcript.endTurn(); replyWait.clear()
        case .notice(let t): system(t)
        case .usage(let u): usage = u; usageAt = Date()  // 標題列的用量膠囊由下面的 refresh 更新
        case .models(let m):  // 只改顯示；使用者選的照樣存著，下次連上再送
            let p = m.preset ?? presetPicker.selected
            presetPicker.show(p)
            for c in BrainPreset.allCases { presetPicker.retitle(c, c == p ? c.title(localBrain: m.localBrain, mouth: m.mouth) : c.label(mouth: m.mouth)) }
        case .switchboard(let s):
            conversation.setSwitchboard(s)
            if s.connected { lastLine = s.label }
        case .open(let url):
            if !NSWorkspace.shared.open(url) { system("打不開這個對話（\(url.absoluteString)）。") }
        case .error(let t):
            replyWait.clear()
            lastLine = "服務錯誤：" + t
            system("主機 的語音服務出錯：\(t)。會自動重連；一直出現請看 主機 的 server.log。")
            notifier.notify(.error, "主機 的語音服務出錯：\(t)", inBackground: inBackground)
        case .unknown: break
        }
        refresh()
    }

    /// 她的句子在「這一句開始播放」才出現，並在播放時間內逐字顯示（跟瀏覽器版一樣，佔 90%）。
    private func typeOut(_ a: ServerMessage.Audio, _ slot: AudioIO.PlaySlot) {
        captions.append(Caption(chars: Array(a.text), turn: a.turn, gen: captionGen,  // 只留字跟 turn，不抓著整句的音訊
                                begin: CACurrentMediaTime(), start: slot.delay, duration: slot.duration))
        if captionLink == nil {
            let link = conversation.displayLink(target: self, selector: #selector(captionFrame(_:)))
            link.add(to: .main, forMode: .common)  // .common：拖視窗、開選單時字照樣出
            captionLink = link
        }
        if captionLink?.isPaused != false { captionTicks = 0; captionTickStart = CACurrentMediaTime() }
        captionLink?.isPaused = false
    }

    /// 螢幕每更新一格呼叫一次：這一格該出現的字一次補上、只重畫一次。
    @objc private func captionFrame(_ link: CADisplayLink) {
        captionTicks += 1
        advanceCaptions(now: link.targetTimestamp)
    }

    /// 把逐字顯示推進到 `now`。視窗看不到時 display link 會停，改由 0.3 秒的 refresh 補（紀錄不會漏字）。
    private func advanceCaptions(now: CFTimeInterval) {
        guard !captions.isEmpty else { captionLink?.isPaused = true; return }
        var changed = false
        for i in captions.indices where captions[i].gen == captionGen {
            let c = captions[i]
            let n = revealedCount(count: c.chars.count, start: c.start, duration: c.duration, elapsed: now - c.begin)
            guard n > c.shown else { continue }
            if !changed { herSpoke() }
            transcript.appendHer(String(c.chars[c.shown..<n]), turn: c.turn, at: Date().timeIntervalSince1970, continuing: c.shown > 0)
            captions[i].shown = n
            changed = true
        }
        captions.removeAll { $0.gen != captionGen || $0.shown >= $0.chars.count }
        if changed { redraw() }
        if captions.isEmpty {
            captionLink?.isPaused = true
            let secs = CACurrentMediaTime() - captionTickStart
            if captionTicks > 30, secs > 0 { logLine(String(format: "caption reveal: %d frames in %.2fs = %.1f fps (screen %.0f Hz)", captionTicks, secs, Double(captionTicks) / secs, Motion.maxFPS)) }
        }
    }

    private static let energyBarge = ProcessInfo.processInfo.environment["COUNTER_ENERGY_BARGE"] == "1"

    /// 她的字要出現了：••• 收掉，版面留給緊接著的那次重畫（字出現在 ••• 原本的位置，不會跳兩下）。
    private func herSpoke() {
        replyWait.clear()
        conversation.setTyping(false, layout: false)
    }

    /// ••• 該不該亮，跟畫面對齊（事件發生時、以及每 0.3 秒的 refresh 都會叫）。
    private func syncTyping() {
        conversation.setTyping((demo || (active && connected)) && replyWait.visible(at: Date().timeIntervalSince1970))
    }

    private func onMic(_ data: Data, _ rms: Float) {
        guard active else { return }
        conversation.setMicLevel(micLevel(rms: rms))  // 標題列的音量條：看得出麥克風有在收、你的聲音有進來
        guard connected, let t = task else { return }
        t.send(.data(data)) { _ in }
        // 音量偵測只當「候選」：她在播時有人出聲，請 主機 比對聲紋（背景電視、小孩、玩具不會過），
        // 是本人 主機 才送 stop，App 收到照常停播；說關鍵字也會停。要回到「音量一到就停」設 COUNTER_ENERGY_BARGE=1。
        if barge.feed(rms: rms, assistantPlaying: audio.isPlaying) {
            if Self.energyBarge {
                interruptLocally()
                t.send(.string(#"{"type":"barge"}"#)) { _ in }
            } else {
                t.send(.string(#"{"type":"barge_candidate"}"#)) { _ in }
            }
        }
    }

    /// 插話（開口或打字送出）：立刻停播、在途的舊句子也丟、還沒顯示的字不再冒出來；等服務的 stop（新 ep）再恢復。
    private func interruptLocally() {
        audio.stopPlayback()
        gate.mute()
        captionGen += 1
    }

    // MARK: 打字

    /// 換人聲：連著就送；沒連著時下次連上（.ready）會送。
    private func sendVoice(_ name: String) {
        guard connected, let t = task else { return }
        t.send(.string(encodeVoiceMessage(name))) { err in
            if let err { logLine("voice send failed: \(describe(err))") }
        }
    }

    private func syncVoiceOptions() {
        voicePanel.voiceOptions = voicePicker.options
        voicePanel.currentVoice = voicePicker.selected
    }

    /// 換大腦組合：連著就送；沒連著時下次連上（.ready）會送。
    private func sendPreset() {
        guard connected, let t = task else { return }
        t.send(.string(encodePresetMessage(presetPicker.selected))) { err in
            if let err { logLine("preset send failed: \(describe(err))") }
        }
    }

    /// 送出附件（圖片／檔案，可附一句話）；沒連上或塞不進一則訊息就回 false（附件保留）。
    /// 有附話：她看了就回（文字）。沒附話：只放進對話，她先不回，等你接著說或打字問。
    private func sendAttachments(_ text: String, _ items: [PendingAttachment]) -> Bool {
        guard active, connected, let t = task, typedLength(text) <= typedMaxLength else { return false }
        var images: [Data] = [], files: [OutgoingFile] = []
        for a in items {
            switch a.kind {
            case .image(let d): images.append(d)
            case .file(let name, let body): files.append(OutgoingFile(name: name, text: body))
            }
        }
        guard let fitted = AttachmentLoader.fit(images: images, fileBytes: files.reduce(0) { $0 + $1.text.utf8.count }) else {
            system("附件太大，一次送不出去：少選幾張圖或拆成兩次送。")
            return false
        }
        let label = attachmentLabel(imageCount: fitted.count, fileNames: files.map(\.name), text: text)
        interruptLocally()  // 她正在講就停（服務那邊也會換 ep）
        transcript.appendAttachment(text: label, images: fitted, at: Date().timeIntervalSince1970); redraw()
        if !text.isEmpty { replyWait.typedSent(at: Date().timeIntervalSince1970); syncTyping() }  // 沒附話她先不回，就不亮 •••
        let msg = encodeAttachMessage(images: fitted, files: files, text: text)
        logLine("attach send: images=\(fitted.count) files=\(files.count) bytes=\(msg.utf8.count)")
        t.send(.string(msg)) { [weak self] err in
            guard let err else { return }
            DispatchQueue.main.async {
                logLine("attach send failed: \(describe(err))")
                self?.system("附件沒送出（\(err.localizedDescription)），連上後請再送一次。")
            }
        }
        if text.isEmpty { system("已傳給小妹。接著用說的或打字問她就好。") }
        return true
    }

    /// 工作欄點一列（can_send）：送 connect 給服務，不經模型。服務會推 switchboard 狀態回來。
    private func sendConnect(_ row: WorkRow) {
        guard active, connected, let t = task else { system("先按「啟用」再接通。"); return }
        guard !row.sessionID.isEmpty else { system("這一列沒有對話 id，不能接通。"); return }
        t.send(.string(encodeConnectMessage(id: row.sessionID))) { [weak self] err in
            guard let err else { return }
            DispatchQueue.main.async {
                logLine("switchboard connect send failed: \(describe(err))")
                self?.system("接通訊息沒送出（\(err.localizedDescription)），連上後請再點一次。")
            }
        }
        logLine("switchboard connect sent host=\(row.host) canSend=\(row.canSend)")
    }

    /// 上方「掛斷」鈕：送 hangup 給服務，不經模型。
    private func sendHangup() {
        guard active, connected, let t = task else { return }
        t.send(.string(encodeHangupMessage())) { err in
            if let err { logLine("switchboard hangup send failed: \(describe(err))") }
        }
        logLine("switchboard hangup sent")
    }

    /// 把 App 設定裡的「接通時保存整句錄音」告訴服務（預設關）。
    private func sendRecordingPreference() {
        guard active, connected, let t = task else { return }
        t.send(.string(encodeRecordingMessage(enabled: Settings.saveTurnAudio))) { err in
            if let err { logLine("switchboard recording send failed: \(describe(err))") }
        }
    }

    /// 工作欄「問小妹」：把那一列先告訴她（她不回答），接著用說的問也算數。沒連上就只留在輸入框，打字送出時一樣帶著。
    private func sendAskContext(_ text: String) {
        guard active, connected, let t = task else { return }
        interruptLocally()  // 你要問了：她正在講就停（服務那邊也會換 ep）
        t.send(.string(encodeAskContextMessage(text))) { err in
            if let err { logLine("ask context send failed: \(describe(err))") }
        }
        logLine("ask context sent")
    }

    /// 送出打字；沒連上回 false（輸入框保留文字）。
    private func sendTyped(_ text: String) -> Bool {
        guard active, connected, let t = task, typedLength(text) <= typedMaxLength else { return false }
        interruptLocally()  // 她正在講就停（服務那邊也會換 ep）
        transcript.appendTyped(text, at: Date().timeIntervalSince1970); redraw()
        replyWait.typedSent(at: Date().timeIntervalSince1970); syncTyping()
        t.send(.string(encodeTypedMessage(text))) { [weak self] err in
            guard let err else { return }
            DispatchQueue.main.async {
                logLine("typed send failed: \(describe(err))")
                self?.system("剛剛打的「\(text.prefix(30))」沒送出（\(err.localizedDescription)），連上後請再送一次。")
                if self?.conversation.input.string.isEmpty == true { self?.conversation.restoreInput(text) }
            }
        }
        return true
    }

    // MARK: 對話紀錄

    private func system(_ t: String) {
        transcript.appendSystem(t, at: Date().timeIntervalSince1970)
        redraw()
    }

    private func redraw() {
        conversation.update(transcript)
        transcript.markDrawn()
    }

    /// 作廢所有在路上的紀錄請求，翻頁重新開始；在途請求的「載入中」狀態也一併清掉（它們回來時會被丟棄，沒人清）。
    private func invalidateHistory() {
        historyGen += 1
        historyLoading = false
        cursor = HistoryCursor()
        conversation.setStatus(nil)
        conversation.onRetry = nil
    }

    /// 讀一段紀錄並合併：管「載入中」旗標、狀態列與「還有更舊的」。`done` 收到這次新加了幾則（失敗是 nil）。
    /// 換伺服器或清除後（`historyGen` 變了）才回來的結果直接丟掉，`done` 也不呼叫。
    private func fetchPage(before: Int?, limit: Int = 100, loading: String, failure: String,
                           retry: (() -> Void)?, redrawNow: Bool = true, done: ((Int?) -> Void)? = nil) {
        historyLoading = true
        conversation.setStatus(loading)
        let gen = historyGen
        History.fetch(before: before, limit: limit) { [weak self] r in
            guard let self, gen == self.historyGen else { return }  // 過時（換了伺服器或清除過）
            self.historyLoading = false
            switch r {
            case .success(let page):
                let added = self.transcript.mergeHistory(page.entries)
                self.cursor.advance(with: page)
                self.conversation.setStatus(nil)
                if redrawNow { self.redraw() }
                done?(added)
            case .failure(let f):
                logLine("history load failed: \(f)")
                self.lastHistoryError = f.description
                self.conversation.onRetry = retry
                self.conversation.setStatus(failure + "：\(f)", retry: retry != nil)
                done?(nil)
            }
        }
    }

    /// 開啟時只載入最近一段（約 100 則）。
    private func loadRecent() {
        guard !historyLoading else { return }
        fetchPage(before: nil, loading: "讀取 主機 上的紀錄…", failure: "讀不到之前的紀錄",
                  retry: { [weak self] in self?.loadRecent() }) { [weak self] added in self?.historyFailed = added == nil }
    }

    /// 往上捲到頂：再要更舊的一段。
    private func loadOlder() {
        guard historyMore, !historyLoading, !historyFailed, let oldest = cursor.before else { return }
        fetchPage(before: oldest, loading: "載入更早的紀錄…", failure: "載入更早的紀錄失敗",
                  retry: { [weak self] in self?.loadOlder() })
    }

    /// Cmd+F／匯出：把保留期內的全部載進來（上限 5000 則），載入中顯示進度；全部載完才重畫一次。
    /// 結果分三種：全部載完、碰到上限（更早的沒載）、載入失敗（只有目前載入的）。
    private let loadAllCap = 5000
    private func loadAll(then: @escaping (LoadAll) -> Void) {
        if historyFailed { redraw(); then(.failed("之前的紀錄讀不到")); return }
        guard historyMore else { redraw(); then(.complete); return }
        guard transcript.entries.count < loadAllCap else { redraw(); then(.truncated); return }
        guard !historyLoading else { DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { [weak self] in self?.loadAll(then: then) }; return }
        fetchPage(before: cursor.before, limit: 500, loading: "載入全部紀錄中…（目前 \(transcript.entries.count) 則）",
                  failure: "載入全部紀錄失敗（只涵蓋目前載入的 \(transcript.entries.count) 則）", retry: nil, redrawNow: false) { [weak self] added in
            guard let self else { return }
            if added == nil { self.redraw(); then(.failed(self.lastHistoryError)) } else { self.loadAll(then: then) }
        }
    }

    @objc private func find(_ sender: Any?) {
        conversation.showFindBar()
        loadAll { [weak self] r in  // 背景載入全部，搜尋列會涵蓋新載入的內容
            guard let self else { return }
            if case .truncated = r {
                self.conversation.setStatus("搜尋只涵蓋最近 \(self.transcript.entries.count) 則（上限 \(self.loadAllCap)），更早的沒有載入")
            }  // 失敗時狀態列已經寫了原因與只涵蓋幾則
        }
    }

    @objc private func clearHistory(_ sender: Any?) {
        let a = NSAlert()
        a.messageText = "清除全部對話紀錄？"
        a.informativeText = "會刪掉 主機 上保存的全部紀錄（兩台 Mac 都看不到了），不能復原。"
        a.addButton(withTitle: "清除"); a.addButton(withTitle: "取消")
        a.buttons.first?.hasDestructiveAction = true
        // 掛在對話視窗上（sheet），Esc＝取消。
        a.beginSheetModal(for: conversation.window) { [weak self] resp in
            guard resp == .alertFirstButtonReturn else { return }
            self?.clearConfirmed()
        }
    }

    private func clearConfirmed() {
        History.clear { [weak self] f in
            guard let self else { return }
            if let f { self.system("清除紀錄失敗：\(f)"); return }
            self.invalidateHistory()  // 清除前送出的「更早的紀錄」請求回來也不能把舊內容併回來
            self.transcript.clear()
            self.cursor.advance(with: HistoryPage(entries: [], more: false))  // 剛清空：沒有更舊的
            self.redraw()
            logLine("history cleared")
        }
    }

    @objc private func export(_ sender: Any?) {
        let p = NSSavePanel()
        let f = DateFormatter(); f.dateFormat = "yyyy-MM-dd"
        p.nameFieldStringValue = "櫃檯小妹對話-\(f.string(from: Date())).txt"
        p.allowedContentTypes = [.plainText]
        guard p.runModal() == .OK, let url = p.url else { return }
        exportAll(to: url)
    }

    /// 先把全部紀錄載進來再寫檔。載入失敗不悄悄只匯出一部分：問要重試還是取消。碰到上限就在檔案開頭註明。
    private func exportAll(to url: URL) {
        loadAll { [weak self] r in
            guard let self else { return }
            let entries = self.transcript.entries.filter { $0.role != .system }
            var head = ""
            switch r {
            case .failed(let why):
                let a = NSAlert()
                a.messageText = "沒辦法讀到全部紀錄"
                a.informativeText = "目前只載入了 \(entries.count) 則（\(why)）。要重試，還是取消匯出？"
                a.addButton(withTitle: "重試"); a.addButton(withTitle: "取消")
                a.beginSheetModal(for: self.conversation.window) { [weak self] resp in
                    guard resp == .alertFirstButtonReturn, let self else { return }
                    self.historyFailed = false  // 重試：重新從目前最舊的那則往前讀
                    self.exportAll(to: url)
                }
                return
            case .truncated:
                head = "（只匯出最近 \(entries.count) 則；更早的紀錄超過上限 \(self.loadAllCap) 則，沒有匯出）\n\n"
            case .complete:
                break
            }
            do { try (head + exportText(entries)).write(to: url, atomically: true, encoding: .utf8); logLine("exported \(entries.count) entries to \(url.path) result=\(r)") }
            catch { self.system("匯出失敗：\(error.localizedDescription)") }
        }
    }

    // MARK: 回音檢查

    @objc private func echoCheckClicked() { runEchoCheck(onDone: nil) }

    private func runEchoCheck(onDone: (() -> Void)?) {
        guard !checking, !active else { lastLine = "請先停用再做回音檢查"; refresh(); return }
        guard let ref = EchoCheck.referenceURL() else { lastLine = "找不到 voicebase-ref.wav"; refresh(); return }
        withMicAccess { [self] in
            guard !checking, !active else { return }
            checking = true; lastLine = "回音檢查中，請安靜約 10 秒…"; refresh()
            let e = EchoCheck(audio: audio); echo = e
            e.run(refURL: ref) { [self] result in
                DispatchQueue.main.async { [self] in
                    checking = false; echo = nil
                    switch result {
                    case .success(let v) where v.micSilent:
                        lastLine = "回音檢查不合格：麥克風收到的全是靜音。請到 系統設定 → 隱私權與安全性 → 麥克風，確認「櫃檯小妹」已打開，並檢查預設輸入裝置"
                    case .success(let v):
                        lastLine = String(format: "回音檢查%@：殘留 %.5f（門檻 %.2f）底噪 %.5f 參考音 %.3f",
                                          v.pass ? "合格" : "不合格", v.residualRms, bargeThreshold, v.noiseRms, v.referenceRms)
                    case .failure(let err): lastLine = "回音檢查失敗：\(describe(err))"
                    }
                    logLine(lastLine)
                    system(lastLine)
                    refresh()
                    onDone?()
                }
            }
        }
    }

    // MARK: 顯示：選單列燈號、視窗標題、Dock 徽章、輸入框

    private func refresh() {
        let light = Light.current(active: active, connected: connected, assistantPlaying: audio.isPlaying)
        let label = checking ? "回音檢查中" : light.label
        item.button?.title = checking ? "🟡" : light.emoji
        statusLine.title = "櫃檯小妹：" + label
        captionLine.title = lastLine.isEmpty ? "（還沒有對話）" : String(lastLine.prefix(60))
        captionLine.toolTip = lastLine
        toggleItem.title = active ? "停用" : "啟用"
        toggleItem.isEnabled = !checking
        echoItem.isEnabled = !checking && !active
        settingsItem.isEnabled = !checking
        conversation.setTitle(label)
        conversation.setToggle(active: active, enabled: !checking)
        conversation.setUsage(active: active || usagePreview, usage: usage, receivedAt: usageAt, connectedAt: connectedAt)
        syncTyping()
        if !captions.isEmpty, !conversation.window.isVisible || conversation.window.isMiniaturized || !conversation.window.occlusionState.contains(.visible) {
            advanceCaptions(now: CACurrentMediaTime())  // 視窗看不到：display link 停了，字由這裡補
        }
        let badge = (active || checking) ? (checking ? "🟡" : light.emoji) : nil  // 最小化時從 Dock 也看得出狀態
        if NSApp.dockTile.badgeLabel != badge { NSApp.dockTile.badgeLabel = badge }
        let canType = active && connected
        let hint: String? = canType ? nil : (active ? "連線中…連上後才能打字" : "先按上方的「啟用」才能打字")
        if inputState?.canType != canType || inputState?.hint != hint {
            inputState = (canType, hint)
            conversation.setInputEnabled(canType, hint: hint)
        }
    }

    // MARK: 選單

    private func buildStatusMenu() {
        let menu = NSMenu()
        statusLine.isEnabled = false; captionLine.isEnabled = false
        for i in [statusLine, captionLine, .separator(), toggleItem, showItem, echoItem, settingsItem, .separator(),
                  NSMenuItem(title: "結束", action: #selector(quit), keyEquivalent: "q")] { menu.addItem(i) }
        menu.items.forEach { $0.target = self }
        item.menu = menu
    }

    private func buildMainMenu() {
        let main = NSMenu()
        func top(_ title: String, _ build: (NSMenu) -> Void) -> NSMenu {
            let m = NSMenu(title: title)
            build(m)
            let it = NSMenuItem(title: title, action: nil, keyEquivalent: "")
            it.submenu = m
            main.addItem(it)
            return m
        }
        func add(_ m: NSMenu, _ title: String, _ sel: Selector?, _ key: String = "", _ mods: NSEvent.ModifierFlags = .command,
                 target: AnyObject? = nil, tag: Int = 0) -> NSMenuItem {
            let i = m.addItem(withTitle: title, action: sel, keyEquivalent: key)
            i.keyEquivalentModifierMask = mods
            i.target = target
            i.tag = tag
            return i
        }
        _ = top("櫃檯小妹") { m in
            _ = add(m, "關於櫃檯小妹", #selector(NSApplication.orderFrontStandardAboutPanel(_:)))
            let info = Bundle.main.infoDictionary ?? [:]
            let ver = [info["CFBundleShortVersionString"], info["CFBundleVersion"]].compactMap { $0 as? String }.joined(separator: "・")
            if !ver.isEmpty { add(m, "版本 \(ver)", nil).isEnabled = false }
            m.addItem(.separator())
            _ = add(m, "連線設定…", #selector(openSettings), target: self)
            _ = add(m, "回音檢查…", #selector(echoCheckClicked), target: self)
            let login = add(m, "登入時自動啟動", #selector(toggleLogin), target: self)
            login.identifier = NSUserInterfaceItemIdentifier("login")
            m.addItem(.separator())
            _ = add(m, "隱藏櫃檯小妹", #selector(NSApplication.hide(_:)), "h")
            _ = add(m, "隱藏其他", #selector(NSApplication.hideOtherApplications(_:)), "h", [.command, .option])
            m.addItem(.separator())
            _ = add(m, "結束櫃檯小妹", #selector(NSApplication.terminate(_:)), "q")
            m.delegate = self
        }
        _ = top("檔案") { m in
            _ = add(m, "匯出對話…", #selector(export(_:)), "e", [.command, .shift], target: self)
            _ = add(m, "清除紀錄…", #selector(clearHistory(_:)), target: self)
            m.addItem(.separator())
            _ = add(m, "關閉視窗", #selector(NSWindow.performClose(_:)), "w")
        }
        _ = top("編輯") { m in
            _ = add(m, "還原", Selector(("undo:")), "z")
            _ = add(m, "重做", Selector(("redo:")), "z", [.command, .shift])
            m.addItem(.separator())
            _ = add(m, "剪下", #selector(NSText.cut(_:)), "x")
            _ = add(m, "拷貝", #selector(NSText.copy(_:)), "c")
            _ = add(m, "貼上", #selector(NSText.paste(_:)), "v")
            _ = add(m, "全選", #selector(NSText.selectAll(_:)), "a")
            m.addItem(.separator())
            _ = add(m, "尋找…", #selector(find(_:)), "f", target: self)
            _ = add(m, "找下一個", #selector(NSTextView.performFindPanelAction(_:)), "g",
                    target: conversation.text, tag: Int(NSTextFinder.Action.nextMatch.rawValue))
            _ = add(m, "找上一個", #selector(NSTextView.performFindPanelAction(_:)), "g", [.command, .shift],
                    target: conversation.text, tag: Int(NSTextFinder.Action.previousMatch.rawValue))
        }
        _ = top("檢視") { m in
            m.addItem(opacitySliderItem())
            let colors = NSMenu(title: "泡泡顏色")
            for p in bubblePresets {
                let i = add(colors, p.label, #selector(pickBubbleColor(_:)), target: self)
                i.representedObject = p.id
                i.image = Self.swatch(p)
            }
            colors.delegate = self
            let colorItem = NSMenuItem(title: "泡泡顏色", action: nil, keyEquivalent: "")
            colorItem.submenu = colors
            m.addItem(colorItem)
            m.addItem(choiceMenu("泡泡材質", BubbleMaterial.self, #selector(pickMaterial(_:))))
            m.addItem(choiceMenu("外觀", AppearanceChoice.self, #selector(pickAppearance(_:))))
            m.addItem(choiceMenu("外觀風格", LookStyle.self, #selector(pickLook(_:))))
            m.addItem(.separator())
            _ = add(m, "放大字體", #selector(fontBigger), "+", target: self)
            let alias = add(m, "放大字體", #selector(fontBigger), "=", target: self)  // Cmd+=（不用按 Shift）只當快捷鍵
            alias.isHidden = true
            alias.allowsKeyEquivalentWhenHidden = true
            _ = add(m, "縮小字體", #selector(fontSmaller), "-", target: self)
            _ = add(m, "實際大小", #selector(fontReset), "0", target: self)
            m.addItem(.separator())
            let panel = add(m, "顯示工作欄", #selector(toggleWorkPanel), target: self)
            panel.identifier = NSUserInterfaceItemIdentifier("workpanel")
            let top = add(m, "保持在最上層", #selector(toggleOnTop), target: self)
            top.identifier = NSUserInterfaceItemIdentifier("ontop")
            m.addItem(.separator())
            _ = add(m, "進入全螢幕", #selector(NSWindow.toggleFullScreen(_:)), "f", [.command, .control])
            m.delegate = self
        }
        let win = top("視窗") { m in
            _ = add(m, "最小化", #selector(NSWindow.performMiniaturize(_:)), "m")
            _ = add(m, "縮放", #selector(NSWindow.performZoom(_:)))
            m.addItem(.separator())
            _ = add(m, "顯示對話視窗", #selector(showWindow), "1", target: self)
            _ = add(m, "全部移到最前面", #selector(NSApplication.arrangeInFront(_:)))
        }
        NSApp.mainMenu = main
        NSApp.windowsMenu = win
    }

    /// 打開選單前更新勾選狀態。
    func menuNeedsUpdate(_ menu: NSMenu) {
        for i in menu.items {
            switch i.identifier?.rawValue {
            case "login": i.state = SMAppService.mainApp.status == .enabled ? .on : .off
            case "ontop": i.state = conversation.keepOnTop ? .on : .off
            case "workpanel":  // 打勾＝看得到；「–」＝開著但視窗太窄、自動收起來了（按了會把視窗拉寬）；沒勾＝關著
                let m = conversation.workPanelMenu
                i.state = m == .shown ? .on : (m == .collapsed ? .mixed : .off)
                i.toolTip = m == .collapsed ? "視窗太窄，工作欄先收起來了；按這裡把視窗拉寬" : nil
            default: break
            }
            if let s = i.view?.subviews.compactMap({ $0 as? NSSlider }).first { s.doubleValue = conversation.opacity }
            if let id = i.representedObject as? String {  // 幾選一的子選單：勾目前的那個
                let current: String?
                switch i.action {
                case #selector(pickBubbleColor(_:)): current = conversation.bubbleColor.id
                case #selector(pickMaterial(_:)): current = conversation.bubbleMaterial.rawValue
                case #selector(pickAppearance(_:)): current = conversation.appearance.rawValue
                case #selector(pickLook(_:)): current = (GlassPane.usesSystemLook ? LookStyle.glass : .classic).rawValue  // 舊系統沒有系統玻璃：實際用的是舊風格
                default: current = nil
                }
                if let current { i.state = id == current ? .on : .off }
            }
        }
    }

    /// 「幾選一」的子選單（泡泡材質、外觀、外觀風格）：每個選項帶著要存進 defaults 的字串。
    private func choiceMenu<T: ViewChoice>(_ title: String, _ type: T.Type, _ action: Selector) -> NSMenuItem {
        let sub = NSMenu(title: title)
        for c in T.allCases {
            let i = sub.addItem(withTitle: c.label, action: action, keyEquivalent: "")
            i.target = self
            i.representedObject = c.rawValue
        }
        sub.delegate = self
        let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
        item.submenu = sub
        return item
    }

    /// 泡泡材質只有新風格用得到；新風格要 macOS 26 的系統玻璃。
    func validateMenuItem(_ i: NSMenuItem) -> Bool {
        if i.action == #selector(pickMaterial(_:)) { return GlassPane.usesSystemLook }
        if i.action == #selector(pickLook(_:)), i.representedObject as? String == LookStyle.glass.rawValue { return GlassPane.systemGlassAvailable }
        return true
    }

    @objc private func pickLook(_ i: NSMenuItem) {
        let v = LookStyle.saved(i.representedObject as? String)
        conversation.lookStyle = v
        defaults.set(v.rawValue, forKey: "lookStyle")
    }

    @objc private func pickMaterial(_ i: NSMenuItem) {
        let v = BubbleMaterial.saved(i.representedObject as? String)
        conversation.bubbleMaterial = v
        defaults.set(v.rawValue, forKey: "bubbleMaterial")
    }

    @objc private func pickAppearance(_ i: NSMenuItem) {
        let v = AppearanceChoice.saved(i.representedObject as? String)
        conversation.appearance = v
        defaults.set(v.rawValue, forKey: "appearance")
    }

    @objc private func pickBubbleColor(_ i: NSMenuItem) {
        let p = bubblePreset(id: i.representedObject as? String)
        conversation.bubbleColor = p
        defaults.set(p.id, forKey: "bubbleColor")
    }

    /// 選單裡的小色票：那個選項的強調色；無色玻璃是一個空心圓。
    private static func swatch(_ p: BubblePreset) -> NSImage {
        NSImage(size: NSSize(width: 14, height: 14), flipped: false) { r in
            let dark = NSAppearance.currentDrawing().bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
            let dot = NSBezierPath(ovalIn: r.insetBy(dx: 1.5, dy: 1.5))
            if p.rgb != nil { accentColor(p, dark: dark).color.setFill(); dot.fill() }
            NSColor.labelColor.withAlphaComponent(p.rgb == nil ? 0.6 : 0.2).setStroke()
            dot.lineWidth = 1
            dot.stroke()
            return true
        }
    }

    private func opacitySliderItem() -> NSMenuItem {
        let v = NSView(frame: NSRect(x: 0, y: 0, width: 240, height: 46))
        let title = NSTextField(labelWithString: "玻璃霧度（左：全透　右：最霧）")
        title.font = .menuFont(ofSize: 12)
        title.textColor = .secondaryLabelColor
        title.frame = NSRect(x: 20, y: 24, width: 210, height: 16)
        let s = NSSlider(value: conversation.opacity, minValue: backgroundOpacityRange.lowerBound,
                         maxValue: backgroundOpacityRange.upperBound, target: self, action: #selector(opacityMoved(_:)))
        s.isContinuous = true
        s.frame = NSRect(x: 18, y: 4, width: 204, height: 20)
        v.addSubview(title); v.addSubview(s)
        let item = NSMenuItem()
        item.view = v
        return item
    }

    @objc private func opacityMoved(_ s: NSSlider) {
        let v = clampOpacity(s.doubleValue)
        conversation.opacity = v
        defaults.set(v, forKey: "windowOpacity")
    }

    private func setFont(_ v: Double) {
        let f = clampFontSize(v)
        conversation.fontSize = f
        defaults.set(f, forKey: "fontSize")
    }
    @objc private func fontBigger() { setFont(conversation.fontSize + 2) }
    @objc private func fontSmaller() { setFont(conversation.fontSize - 2) }
    @objc private func fontReset() { setFont(defaultFontSize) }

    @objc private func toggleWorkPanel() {
        defaults.set(conversation.workPanelMenuClicked(), forKey: "showWorkPanel")
    }

    @objc private func toggleOnTop() {
        conversation.keepOnTop.toggle()
        defaults.set(conversation.keepOnTop, forKey: "keepOnTop")
    }

    @objc private func showWindow() { conversation.show() }

    // MARK: 登入時自動啟動（只有包成 .app 才有效）

    private func registerLoginItem() {
        // 只有正式版登記；測試版（build.sh 的 COUNTER_DEV=1，bundle id 不同）不碰登入項目。
        guard Bundle.main.bundleURL.pathExtension == "app", Bundle.main.bundleIdentifier == "com.example.counter" else { return }
        // 只在第一次啟動登記；之後使用者在系統設定或選單關掉，就尊重他的選擇。
        guard !defaults.bool(forKey: "loginItemRegistered") else { return }
        defaults.set(true, forKey: "loginItemRegistered")
        let s = SMAppService.mainApp
        if s.status != .enabled { try? s.register() }
    }

    @objc private func toggleLogin() {
        let s = SMAppService.mainApp
        do { if s.status == .enabled { try s.unregister() } else { try s.register() } } catch { logLine("login item: \(describe(error))") }
    }

    @objc private func openSettings() {
        let wasActive = active
        if wasActive { deactivate() }
        if Settings.prompt() {
            lastLine = "已儲存連線設定：" + Settings.serverURL.absoluteString
            invalidateHistory()  // 舊伺服器還在路上的回應不能併進新伺服器的紀錄
            transcript.clear(); historyFailed = false  // invalidateHistory 已把游標重設
            redraw(); loadRecent()  // 換了服務：重新讀那台的紀錄
            conversation.work.feed.reset()  // 工作清單也是：之前那台的不留
        }
        if wasActive { activate() }
        refresh()
    }

    @objc private func quit() { NSApp.terminate(nil) }
}

let app = NSApplication.shared
let controller = Controller()
app.delegate = controller
app.setActivationPolicy(.regular)  // 一般 App：Dock、Cmd+Tab、選單列
app.run()
