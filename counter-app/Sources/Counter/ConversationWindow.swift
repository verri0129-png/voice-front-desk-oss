import AppKit
import CounterCore

/// 對話視窗：一般的 macOS 視窗（紅黃綠、可拖動、四邊四角調大小、記住位置大小），背景是玻璃。
/// 版面：上方一行狀態（載入歷史、連不上…）→ 對話紀錄（貼底、跟隨最新、可選取、Cmd+F）→ 輸入框。
/// 對話紀錄與輸入框放在 `column` 裡（`row` 包著它）；`row` 右邊是「工作」欄（`work`），從視窗頂端一路到底，
/// 出現時 `row` 與標題列讓出它的寬度，視窗太窄就自動收起。
final class ConversationWindow: NSObject, NSTextViewDelegate {
    let window: NSWindow
    private let background = NSVisualEffectView()  // 視窗後面的畫面：系統模糊（看得出顏色、讀不出字）
    private let dim = NSView()                     // 模糊上面再壓一層很薄的深／淺色；「玻璃霧度」滑桿調的是這層
    private let sheen = CAGradientLayer()          // 視窗上緣一抹光（玻璃的反光）
    private let windowGlass = ConversationWindow.makeWindowGlass()  // 新風格：整個視窗是一片玻璃，整片都折射（`WindowRefraction`；做不出來就用只折邊緣的 clear 系統玻璃），疊在模糊與色層上面
    private let bubbleHost = FlippedView()         // 泡泡的玻璃片（在文字後面、跟文字一起捲）
    private var bubbles: [BubbleLayoutManager.Bubble] = []  // 每個泡泡的位置（文字區座標）
    private var bubblesDirtyFrom: Int? = 0         // 從第幾個字元起要重算泡泡位置
    private var liveGlass: [Int: GlassPane] = [:]  // 畫面附近的泡泡 → 玻璃片（key = 字元位置 * 2 + 左右）
    private var spareGlass: [GlassPane] = []       // 捲出畫面後回收的玻璃片
    private let topFade = CAGradientLayer()        // 捲動區的遮罩：頂端淡出
    private var pads: [BubbleLayoutManager.Bubble] = []  // 沒有泡泡的小字（日期、系統訊息；名字不墊）每一行的位置：後面墊一小塊霧
    private var livePads: [Int: GlassPane] = [:]   // key = 那一行第一個字元的位置
    private var sparePads: [GlassPane] = []
    private let row = NSStackView()
    private var rowTrailing: NSLayoutConstraint!   // 對話欄的右緣：工作欄出現時往左讓
    /// 右邊的「工作」欄（清單的讀取、輪詢、畫面都在 `WorkPanel`；這裡只管它在不在畫面上）。
    let work = WorkPanel()
    /// 檢視 → 顯示工作欄：使用者的設定值。視窗太窄時會自動收起，但不改這個值。
    var showsWorkPanel = true { didSet { if showsWorkPanel != oldValue { syncWorkPanel() } } }
    private(set) var workShown = false             // 工作欄現在在不在畫面上（設定開著，而且視窗夠寬）
    private var reflowing = false                  // 對話欄的寬度正在因為工作欄而變：這次由 `keepingReadingPosition` 自己重畫
    private let column = NSStackView()
    private let statusBar = NSStackView()
    private let statusLabel = NSTextField(labelWithString: "")
    private let retryButton = NSButton(title: "重試", target: nil, action: nil)
    // 總機接通中：視窗上方「接通中：3 demo-workflow」＋掛斷鈕；待命就藏起來。
    private let switchboardBar = NSStackView()
    private let switchboardLabel = NSTextField(labelWithString: "")
    private let hangupButton = PressButton(title: "掛斷", target: nil, action: nil)
    private var hangupPane: GlassPane?
    var onHangup: (() -> Void)?
    private let scroll = NSScrollView()
    private let doc = FlippedView()
    let text = NSTextView()  // 對話紀錄（唯讀、可選取、系統搜尋列）
    private let jumpButton = PressButton(title: "↓ 最新", target: nil, action: nil)
    private var jumpShown = false
    private var jumpStrip: NSLayoutConstraint!   // 「↓ 最新」那一條的高度（0 或 38）
    private var selectedBubbles: Set<Int> = []   // 被選取碰到的泡泡（整個泡泡變色）
    private var jump: GlassPane!  // 「↓ 最新」的玻璃膠囊（強調色）
    private let inputScroll = NSScrollView()
    private let inputBox = GlassPane(cornerRadius: 18)  // 輸入框的玻璃膠囊
    let input = AttachTextView()  // ⌘V 貼圖片／檔案會變成附件
    private let attachButton = PressButton(title: "", target: nil, action: nil)
    private let attachView = GlassPane(cornerRadius: 18, depth: 0.85)  // 迴紋針
    private let tray = NSStackView()                 // 待送出的附件（輸入框上方）
    private var trayHeight: NSLayoutConstraint!
    private(set) var pending: [PendingAttachment] = []
    private var pasteMonitor: Any?
    /// 送出附件（可附一句話）；回傳 false 代表沒送出（附件與文字保留）。
    var onSendAttachments: ((String, [PendingAttachment]) -> Bool)?
    private let inputHint = NSTextField(labelWithString: "")
    /// 輸入框下方右邊的版本號（打包日期・commit），一眼看出 遠端機 有沒有更新到最新版
    private let versionLabel: NSTextField = {
        let info = Bundle.main.infoDictionary ?? [:]
        let ver = [info["CFBundleShortVersionString"], info["CFBundleVersion"]].compactMap { $0 as? String }.joined(separator: "・")
        let l = NSTextField(labelWithString: ver.isEmpty ? "" : "版本 \(ver)")
        l.font = .systemFont(ofSize: 10)
        l.textColor = .tertiaryLabelColor
        l.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        return l
    }()
    private let hintPad = GlassPane(cornerRadius: 7, pad: true)  // 提示字底下的霧墊：跟名字底下的同一種，霧度低時後面是深色畫面也讀得到
    private let sendButton = PressButton(title: "送出", target: nil, action: nil)

    private var follow = ScrollFollow()
    private var programmaticScroll = false
    private var lastVisibleMaxY: Double = 0     // 上次捲動後看得到的下緣（判斷往上或往下捲）
    private var renderedCount = 0            // 畫面上有幾則
    private var renderedRevision = -1        // 畫的是 Transcript 的哪一版（整體重排就要整份重畫）
    private var needsFullRedraw = true       // 字體、透明度、淺深色改了
    private var entryStarts: [Int] = []      // 每則在 textStorage 裡的起點
    private var style: Style?
    private let bubbleLM = BubbleLayoutManager()
    private var renderedWidth: CGFloat = 0     // 泡泡的左右位置跟寬度有關：寬度變了要整份重畫

    /// 要整份重畫時（字體、透明度、淺深色改了）請 App 用最新的紀錄呼叫 `update`。
    var requestRedraw: (() -> Void)?
    /// 使用者捲到頂端（要更舊的歷史）。
    var onNearTop: (() -> Void)?
    /// 送出打字；回傳 false 代表沒送出（輸入框保留文字）。
    var onSend: ((String) -> Bool)?
    /// 工作欄「問小妹」選了一列：先傳給她當背景（用說的問也帶得到）。
    var onAskContext: ((String) -> Void)?
    var onRetry: (() -> Void)?
    /// 標題列的「啟用／停用」。
    var onToggle: (() -> Void)?
    var onNewConversation: (() -> Void)?
    private let titleLabel = NSTextField(labelWithString: "櫃檯小妹")
    private let toggleButton = PressButton(title: "啟用", target: nil, action: nil)
    private let newButton = PressButton(title: "新對話", target: nil, action: nil)
    private let meter = MicMeter()               // 標題列：啟用時跟著你的聲音跳的音量條
    // 「小妹正在想」：她的名字＋一個裝著 ••• 的小泡泡，放在最後一則下面（她的第一個字會出現在同一個位置）
    private let typingPane = GlassPane(cornerRadius: BubbleLayoutManager.radius)
    private let typingDots = TypingDots()
    private let typingName = NSTextField(labelWithString: "")
    private(set) var typingShown = false
    private var growGlass = false                // 這次排版裡，已經在畫面上的泡泡換大小要用滑的（逐字長大）
    private var fadeMask: CALayer?               // 新訊息的字淡入用的遮罩（短暫）
    private var trayGen = 0

    private static let frameName = "CounterConversationFrame"
    /// 外觀風格（檢視 → 外觀風格）：新＝系統玻璃；舊＝自己畫的立體玻璃。兩套差在玻璃片的皮（`GlassPane`）與 `applyBackdrop`、`paintAccents` 的顏色。
    var lookStyle = LookStyle.fallback { didSet { if lookStyle != oldValue { GlassPane.look = lookStyle; applyBackdrop() } } }
    /// 泡泡材質（只有新風格用）：玻璃，或半透明的實色；標題列膠囊、輸入列、按鈕永遠是玻璃。
    var bubbleMaterial = BubbleMaterial.fallback { didSet { if bubbleMaterial != oldValue { applyBackdrop() } } }
    /// 淺／深色（檢視 → 外觀）：跟隨系統，或固定一種。
    var appearance = AppearanceChoice.fallback {
        didSet {
            switch appearance {
            case .system: window.appearance = nil
            case .light: window.appearance = NSAppearance(named: .aqua)
            case .dark: window.appearance = NSAppearance(named: .darkAqua)
            }
        }
    }
    private var newLook: Bool { GlassPane.usesSystemLook }
    private var solidBubbles: Bool { newLook && bubbleMaterial == .solid }
    /// 泡泡顏色（檢視 → 泡泡顏色）：你的泡泡與強調色（送出、↓ 最新、啟用）跟著它；小妹永遠是中性玻璃。
    var bubbleColor = bubblePreset(id: nil) { didSet { if bubbleColor != oldValue { applyBackdrop() } } }
    private let sendView = GlassPane(cornerRadius: 18, depth: 0.85)  // 送出鍵：圓形玻璃裡的 ↑
    private let sendDisc = NSView()  // 新風格：可以送出時，玻璃裡的白色圓底（控制中心「開著」的樣子）
    private var inputHeight: NSLayoutConstraint!   // 輸入框跟著內容長高（1 行到約 5 行）

    /// 玻璃霧度：0＝透明的玻璃（後面看得清楚，但整片視窗都把它折過；泡泡仍是系統玻璃）；往右先加模糊、再壓一層越來越厚的色。
    var opacity: Double = 1 { didSet { applyBackdrop() } }
    var fontSize: Double = defaultFontSize { didSet { rerenderAll() } }
    var keepOnTop = false { didSet { window.level = keepOnTop ? .floating : .normal } }

    override init() {
        let rect = NSRect(x: 0, y: 0, width: 520, height: 420)
        window = GlassWindow(contentRect: rect, styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
                          backing: .buffered, defer: false)
        super.init()
        background.material = .fullScreenUI  // 最透、顏色最飽和的系統模糊：後面彩色的東西會整片暈進來
        background.blendingMode = .behindWindow
        background.state = .active  // 視窗不在最前面時也維持模糊
        dim.wantsLayer = true
        sheen.startPoint = CGPoint(x: 0.5, y: 1); sheen.endPoint = CGPoint(x: 0.5, y: 0)  // 由上往下
        sheen.locations = [0, 0.22, 1]
        sheen.autoresizingMask = [.layerWidthSizable, .layerHeightSizable]
        dim.layer?.addSublayer(sheen)
        inputBox.fill(with: inputScroll)
        window.title = "櫃檯小妹"
        window.titlebarAppearsTransparent = true
        window.titleVisibility = .hidden  // 標題改由 titlebar accessory 顯示：「櫃檯小妹 — 沒啟用 [啟用]」
        window.isOpaque = false
        window.backgroundColor = .clear
        window.isReleasedWhenClosed = false
        window.isRestorable = false  // 不讓 macOS 把視窗狀態（含內容）存到 Saved Application State：遠端機 不留對話文字
        window.minSize = NSSize(width: 520, height: 320)  // user : 標題＋停用＋新對話＋人聲＋語音模型都放得下的寬度
        window.collectionBehavior = [.fullScreenPrimary]
        window.tabbingMode = .disallowed

        let root = AppearanceView(frame: rect)
        root.registerForDraggedTypes([.fileURL, .tiff, .png])
        root.onAppearanceChange = { [weak self] in self?.applyBackdrop(); self?.rerenderAll() }
        root.onDrop = { [weak self] pb in self?.addAttachments(from: pb) ?? false }
        // ⌘V 在視窗任何地方（焦點常在對話區而不是輸入框）：剪貼簿是圖片或檔案就變成附件，其餘照一般貼上
        pasteMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] ev in
            guard let self, ev.window === self.window,
                  ev.modifierFlags.intersection(.deviceIndependentFlagsMask) == .command,
                  ev.charactersIgnoringModifiers?.lowercased() == "v" else { return ev }
            return self.addAttachments(from: .general) ? nil : ev
        }
        // 驗證用（只在 COUNTER_TEST_HOOKS=1 時）：COUNTER_FAKE_DESKTOP=1 把一張彩色的假桌面畫在視窗最底層、模糊改吃視窗裡面的內容。
        // 單一視窗的截圖截不到視窗後面的桌面（玻璃後面會是一片灰），截圖時用它看玻璃折射彩色背景的樣子。
        let env = ProcessInfo.processInfo.environment
        let fakeDesktop = env["COUNTER_TEST_HOOKS"] == "1" && env["COUNTER_FAKE_DESKTOP"] == "1"
        if fakeDesktop { background.blendingMode = .withinWindow }
        for v in (fakeDesktop ? [FakeDesktop()] : []) + [background, dim] + [windowGlass].compactMap({ $0 }) as [NSView] {
            v.frame = root.bounds
            v.autoresizingMask = [.width, .height]
            root.addSubview(v)
        }
        window.contentView = root
        // 驗證用（只在 COUNTER_TEST_HOOKS=1 時）：COUNTER_RESIZE_SWEEP=1 開起來 3 秒後自己把視窗拉大再縮回來，在 log 留一行每一格花多久
        if env["COUNTER_TEST_HOOKS"] == "1", env["COUNTER_RESIZE_SWEEP"] == "1" {
            DispatchQueue.main.asyncAfter(deadline: .now() + 3) { [weak self] in
                guard let self else { return }
                ResizeSweep.start(window: self.window) { [weak self] t, s in self?.displayLink(target: t, selector: s) }
            }
        }

        buildTitlebar()
        buildStatusBar()
        buildSwitchboardBar()
        buildTranscript()
        buildInput()

        column.orientation = .vertical
        column.spacing = 4
        column.alignment = .leading
        fsHeader.isHidden = true
        fsHeader.heightAnchor.constraint(equalToConstant: 30).isActive = true
        for v in [fsHeader, statusBar, switchboardBar, scroll, inputRow()] {
            column.addArrangedSubview(v)
            v.translatesAutoresizingMaskIntoConstraints = false
            v.leadingAnchor.constraint(equalTo: column.leadingAnchor).isActive = true
            v.trailingAnchor.constraint(equalTo: column.trailingAnchor).isActive = true
        }
        scroll.setContentHuggingPriority(.defaultLow, for: .vertical)
        scroll.setContentCompressionResistancePriority(.defaultLow, for: .vertical)
        statusBar.isHidden = true
        switchboardBar.isHidden = true
        switchboardBar.heightAnchor.constraint(equalToConstant: 26).isActive = true

        row.orientation = .horizontal
        row.spacing = 12
        row.alignment = .top
        row.distribution = .fill  // 對話欄佔滿
        column.setContentHuggingPriority(.init(1), for: .horizontal)
        row.addArrangedSubview(column)
        row.translatesAutoresizingMaskIntoConstraints = false
        column.translatesAutoresizingMaskIntoConstraints = false
        root.addSubview(row)
        // 工作欄：對話欄右邊一整片玻璃，從視窗頂端（標題列那一段也是它的）到底；沒出現時藏著，對話欄用整個寬度
        let panel = work.pane
        panelWidth = panel.widthAnchor.constraint(equalToConstant: workWidth)
        panel.translatesAutoresizingMaskIntoConstraints = false
        panel.isHidden = true
        root.addSubview(panel)
        let guide = window.contentLayoutGuide as! NSLayoutGuide  // 標題列以下
        rowTrailing = row.trailingAnchor.constraint(equalTo: root.trailingAnchor, constant: -Self.sideInset)
        NSLayoutConstraint.activate([
            row.topAnchor.constraint(equalTo: guide.topAnchor, constant: 4),
            row.leadingAnchor.constraint(equalTo: root.leadingAnchor, constant: Self.sideInset),
            rowTrailing,
            row.bottomAnchor.constraint(equalTo: root.bottomAnchor, constant: -12),
            column.topAnchor.constraint(equalTo: row.topAnchor),
            column.bottomAnchor.constraint(equalTo: row.bottomAnchor),
            panel.topAnchor.constraint(equalTo: root.topAnchor, constant: 10),
            panel.bottomAnchor.constraint(equalTo: root.bottomAnchor, constant: -10),
            panel.trailingAnchor.constraint(equalTo: root.trailingAnchor, constant: -10),
            panelWidth,
        ])
        work.setWidth(workWidth)
        work.onResize = { [weak self] w in self?.resizeWorkPanel(to: w) }
        work.onAsk = { [weak self] text in self?.askAbout(text) }

        // 視窗搬到別的螢幕、或螢幕換了模式（更新率改了）：動畫與逐格更新跟著新的更新率
        NotificationCenter.default.addObserver(forName: NSWindow.didChangeScreenNotification, object: window, queue: .main) { [weak self] _ in
            self?.followScreen()
        }
        NotificationCenter.default.addObserver(forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main) { [weak self] _ in
            self?.followScreen()
        }
        // 最小化、還原、被別的視窗完全蓋住：工作欄的輪詢與走路的小人跟著停／恢復
        for name in [NSWindow.didMiniaturizeNotification, NSWindow.didDeminiaturizeNotification, NSWindow.didChangeOcclusionStateNotification] {
            NotificationCenter.default.addObserver(forName: name, object: window, queue: .main) { [weak self] _ in self?.syncWorkPanel() }
        }
        followScreen()
        if !window.setFrameUsingName(Self.frameName) { placeDefault() }
        if window.frame.width < window.minSize.width || window.frame.height < window.minSize.height {  // saved before the minimum grew
            var f = window.frame
            f.size = NSSize(width: max(f.width, window.minSize.width), height: max(f.height, window.minSize.height))
            window.setFrame(f, display: false)
        }
        window.setFrameAutosaveName(Self.frameName)
        setInputEnabled(false, hint: "先按標題列的「啟用」")
        applyBackdrop()
        syncWorkPanel()
    }

    // MARK: 工作欄：出現、收起

    /// 對話欄左右的留白（工作欄沒出現時）。
    private static let sideInset: CGFloat = 14
    /// 工作欄出現時，對話欄右緣離視窗右緣多遠（兩欄間距＋工作欄＋它右邊的留白）。
    private var workInset: CGFloat { CGFloat(workPanelReserve(Double(workWidth))) - Self.sideInset }
    /// 工作欄寬度：使用者拖左緣調整，記在 defaults（沒記過用預設 222）。
    private static let workWidthKey = "workPanelWidth"
    private var workWidth: CGFloat = {
        let w = UserDefaults.standard.double(forKey: ConversationWindow.workWidthKey)
        return CGFloat(w > 0 ? min(max(w, workPanelWidthRange.lowerBound), workPanelWidthRange.upperBound) : workPanelWidth)
    }()
    private var panelWidth: NSLayoutConstraint!

    /// 拖工作欄左緣：限在範圍內、對話欄至少留 420，對話欄跟著讓位，記起來。
    private func resizeWorkPanel(to w: CGFloat) {
        let new = CGFloat(clampWorkPanelWidth(Double(w), windowWidth: Double(window.frame.width)))
        guard abs(new - workWidth) > 0.5 else { return }
        workWidth = new
        UserDefaults.standard.set(Double(new), forKey: Self.workWidthKey)
        keepingReadingPosition {
            panelWidth.constant = new
            if workShown { rowTrailing.constant = -workInset }
            fitTitlebar()
            window.contentView?.layoutSubtreeIfNeeded()
        }
        work.setWidth(new)
    }

    /// 工作欄右鍵「問小妹」：這一列的說明放進輸入框開頭，游標停在後面等使用者打問題。
    private func askAbout(_ text: String) {
        guard !text.isEmpty else { return }
        window.makeKeyAndOrderFront(nil)
        guard input.isEditable else { NSSound.beep(); inputHint.stringValue = "先按標題列的「啟用」，再問小妹"; return }
        let draft = input.string.trimmingCharacters(in: .whitespacesAndNewlines)
        input.string = draft.hasPrefix(text) ? input.string : text + draft  // 打到一半的字留著，接在後面
        input.setSelectedRange(NSRange(location: (input.string as NSString).length, length: 0))
        window.makeFirstResponder(input)
        fitInput()
        onAskContext?(text)  // 也先告訴她：接著用說的問也知道是哪一項（不能只限文字）
        logLine("work: ask about a row")
    }

    /// 工作欄該不該在畫面上（設定開著、視窗夠寬），以及要不要輪詢、小人要不要走。
    /// 視窗大小、最小化、被蓋住、設定改了都叫它。
    private func syncWorkPanel() {
        let show = workPanelShown(enabled: showsWorkPanel, windowWidth: Double(window.frame.width), panelWidth: Double(workWidth))
        if show != workShown {
            workShown = show
            keepingReadingPosition {
                work.pane.isHidden = !show
                rowTrailing.constant = show ? -workInset : -Self.sideInset
                fitTitlebar()
                window.contentView?.layoutSubtreeIfNeeded()
            }
            if show, canAnimate, let l = work.pane.layer { l.add(Motion.ease("opacity", from: 0, to: 1, 0.2), forKey: "appear") }
        }
        let onScreen = show && window.isVisible && !window.isMiniaturized
        work.set(polling: onScreen, live: onScreen && window.occlusionState.contains(.visible))
    }

    /// 「檢視 → 顯示工作欄」現在是哪一種（打勾／被自動收起／關著）。
    var workPanelMenu: WorkPanelMenu { WorkPanelMenu(enabled: showsWorkPanel, windowWidth: Double(window.frame.width), panelWidth: Double(workWidth)) }

    /// 按了「檢視 → 顯示工作欄」：看得到就關掉；關著就打開；開著但視窗太窄被收起，就把視窗拉寬到放得下（設定值不變）。
    /// 回傳新的設定值。
    func workPanelMenuClicked() -> Bool {
        let on = workPanelMenu.enabledAfterClick
        showsWorkPanel = on
        if on, !workPanelFits(windowWidth: Double(window.frame.width), panelWidth: Double(workWidth)) {
            var f = window.frame
            f.size.width = CGFloat(workPanelReserve(Double(workWidth)) + workPanelMinColumn)
            if let visible = window.screen?.visibleFrame { f.origin.x = max(visible.minX, min(f.origin.x, visible.maxX - f.width)) }
            window.setFrame(f, display: true, animate: canAnimate)
        }
        syncWorkPanel()
        return on
    }

    /// 對話欄的寬度要變了（工作欄出現／消失）：跟隨最新時照舊貼在最底；往上看舊訊息時，眼前最上面那一行留在原位。
    /// 泡泡的位置跟寬度有關，所以當場照新寬度重畫一次（不等下一輪，拖拉視窗中也不等放開）。
    private func keepingReadingPosition(_ change: () -> Void) {
        let anchor = follow.following || renderedCount == 0 ? nil : readingAnchor()
        let was = (programmaticScroll, reflowing)
        programmaticScroll = true  // 這段時間的位移都不是使用者捲的
        reflowing = true
        change()
        if renderedCount > 0 { rerenderAll() }
        if let a = anchor, let lm = text.layoutManager, let len = text.textStorage?.length, len > 0 {
            let line = lm.lineFragmentRect(forGlyphAt: lm.glyphIndexForCharacter(at: min(a.character, len - 1)), effectiveRange: nil)
            scrollTo(y: Double(line.minY + a.offset + text.textContainerOrigin.y + text.frame.minY))
            updateJump()
            placeGlass()
        }
        (programmaticScroll, reflowing) = was
    }

    /// 眼前最上面那一行是哪個字、它的上緣離看得到的上緣多遠。
    private func readingAnchor() -> (character: Int, offset: CGFloat)? {
        guard let lm = text.layoutManager, let tc = text.textContainer, (text.textStorage?.length ?? 0) > 0 else { return nil }
        let top = scroll.contentView.bounds.minY - text.frame.minY - text.textContainerOrigin.y  // 文字容器座標
        let g = lm.glyphIndex(for: NSPoint(x: tc.containerSize.width / 2, y: max(0, top)), in: tc)
        return (lm.characterIndexForGlyph(at: g), top - lm.lineFragmentRect(forGlyphAt: g, effectiveRange: nil).minY)
    }

    /// 視窗換到別的螢幕（或螢幕換了更新率）時呼叫：動畫與逐格更新改用那個螢幕的更新率。
    var onScreenChange: (() -> Void)?

    private func followScreen() {
        if let fps = window.screen?.maximumFramesPerSecond, fps > 0 { Motion.maxFPS = Float(fps) }
        onScreenChange?()
    }

    /// 跟著視窗所在螢幕走的 display link（視窗搬到別的螢幕會自己換節奏）。
    func displayLink(target: Any, selector: Selector) -> CADisplayLink {
        followScreen()
        let link = window.displayLink(target: target, selector: selector)
        link.preferredFrameRateRange = Motion.frameRate
        return link
    }

    /// 視窗那一整片玻璃：clear 的系統玻璃，圓角跟視窗一樣。霧度拉到 0 時模糊和色都沒了，只剩它——
    /// 後面看得清楚，但視窗邊緣還有系統玻璃的折射和高光（控制中心的樣子）。沒有系統玻璃（macOS 26 以前）就沒有這層。
    private static func makeWindowGlass() -> NSView? {
        guard #available(macOS 26.0, *) else { return nil }
        if let refraction = WindowRefraction.make() { return refraction }  // 整片都折；做不出來才用下面只折邊緣的系統玻璃
        let g = NSGlassEffectView()
        g.style = .clear
        g.cornerRadius = windowCornerRadius
        g.contentView = NSView()
        return g
    }
    /// 全螢幕時視窗是方的，玻璃的圓角跟著拿掉。
    private func roundWindowGlass(_ on: Bool) {
        (windowGlass as? WindowRefraction)?.cornerRadius = on ? Self.windowCornerRadius : 0
        if #available(macOS 26.0, *) { (windowGlass as? NSGlassEffectView)?.cornerRadius = on ? Self.windowCornerRadius : 0 }
    }
    /// macOS 26 沒有工具列的視窗的圓角。
    private static let windowCornerRadius: CGFloat = 16

    private var padsOn = true  // 上次擺的時候霧度有沒有在「要墊子」的範圍
    private var haloDark: Bool?  // 沒玻璃墊著的字的陰影現在是哪一色（nil＝還沒設）
    private var isDark: Bool { window.effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua }

    /// 模糊上面那層色（很薄：顏色要透得出來），以及所有玻璃片的底色。
    private func applyBackdrop() {
        let dark = isDark
        let base = dark ? NSColor(srgbRed: 0.05, green: 0.05, blue: 0.08, alpha: 1) : NSColor(white: 0.98, alpha: 1)
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        dim.layer?.backgroundColor = base.withAlphaComponent(CGFloat(backdropTintAlpha(opacity: opacity, dark: dark))).cgColor
        background.alphaValue = CGFloat(backdropBlurAlpha(opacity: opacity))
        sheen.isHidden = newLook  // 新風格的背景只有霧化加這層薄色
        windowGlass?.isHidden = !newLook
        (windowGlass as? WindowRefraction)?.dark = dark
        (windowGlass as? WindowRefraction)?.softness = CGFloat(windowGlassSoftness(opacity: opacity))
        // 沒有玻璃墊著的字（標題、狀態、輸入框下面的提示、「人聲」）：跟對話裡的名字一樣加相反色的淡陰影，後面透上來什麼都讀得到。
        if haloDark != dark {  // 只跟深淺色有關：拉霧度滑桿時不用每一格重設
            haloDark = dark
            let halo = NSShadow()
            halo.shadowColor = (dark ? NSColor.black : NSColor.white).withAlphaComponent(1)
            halo.shadowBlurRadius = 2.5
            halo.shadowOffset = .zero
            for v in [titleLabel, statusLabel, inputHint, typingName, versionLabel] + trailingLabels { v.wantsLayer = true; v.shadow = halo }
        }
        sheen.frame = dim.bounds
        sheen.colors = [dark ? 0.10 : 0.30, dark ? 0.02 : 0.08, 0].map { NSColor.white.withAlphaComponent($0).cgColor }
        CATransaction.commit()
        let accent = NSColor.controlAccentColor.usingColorSpace(.sRGB)
        if newLook {
            // 顏色交給玻璃片（放在玻璃後面＋設成 tintColor；實色泡泡就是那塊色）：小妹中性、你的是泡泡顏色，兩邊同一種材質只差顏色。
            // 霧度低的時候這塊色跟著變薄（到 0 剩一半）：色太厚，泡泡看起來是一塊平的色，看不出是玻璃。
            let p = glassPaint(bubbleColor, material: bubbleMaterial, dark: dark)
            let thin = CGFloat(glassFillScale(opacity: opacity))
            func thinned(_ c: RGBA) -> NSColor { c.color.withAlphaComponent(CGFloat(c.a) * thin) }
            herFill = thinned(p.her)
            youFill = thinned(p.you)
            controlFill = thinned(p.control)
            // 被選取的泡泡：系統強調色，濃到跟你的泡泡顏色分得出來；深色模式壓暗一點（白字）、淺色模式淡一點（深色字）
            selectedFill = (dark ? accent?.blended(withFraction: 0.35, of: .black)?.withAlphaComponent(0.85) : accent?.withAlphaComponent(0.5)) ?? youFill
        } else {
            // 小妹的泡泡：中性玻璃；你的泡泡：同一種玻璃加一層淡淡的色（兩邊對比不強）。
            // 顏色塗在玻璃片自己的圖層上，不用 tintColor：視窗不在最前面時系統會把 tintColor 拿掉。
            herFill = bubbleFill(bubbleColor, right: false, dark: dark).color
            youFill = bubbleFill(bubbleColor, right: true, dark: dark).color
            controlFill = herFill
            // 被選取的泡泡：系統強調色，半透明（深色濃一點、淺色淡一點，字都還讀得清楚）
            selectedFill = accent?.withAlphaComponent(dark ? 0.55 : 0.36) ?? youFill
        }
        // 只選一個泡泡裡的一段時的反白。舊風格：半透明的系統選取色；新風格的泡泡自己有顏色（霧藍配藍色反白會看不出來），
        // 改用跟字同一個色的淡淡一層，深／淺色、哪個泡泡顏色都看得到。
        text.selectedTextAttributes = [.backgroundColor: newLook ? NSColor.labelColor.withAlphaComponent(0.28)
                                                                 : NSColor.selectedTextBackgroundColor.withAlphaComponent(0.55)]
        typingPane.solid = solidBubbles
        for (key, v) in liveGlass { v.solid = solidBubbles; v.apply(fill: fill(forBubble: key), dark: dark) }
        // 墊子的濃淡跟著霧度；跨過「有／沒有」的界線時要重放（0 的時候根本沒擺）
        let padAlpha = CGFloat(nameplatePadAlpha(opacity: opacity))
        if newLook, padsOn != (padAlpha > 0) { padsOn = padAlpha > 0; placeGlass() }
        for (_, v) in livePads { v.apply(fill: .clear, dark: dark); v.alphaValue = padAlpha }
        hintPad.isHidden = !newLook || padAlpha == 0
        hintPad.alphaValue = padAlpha
        hintPad.apply(fill: .clear, dark: dark)
        // 工作欄：新風格是跟視窗同一種整片折射的玻璃，不吃這個色（自己壓一層薄的深／淺色）；舊風格跟其他中性玻璃片同一個底色
        for v in [inputBox, work.pane] + capsules + tray.arrangedSubviews.compactMap({ $0 as? GlassPane }) { v.apply(fill: controlFill, dark: dark) }
        paintAccents()
    }
    private var selectedFill = NSColor.controlAccentColor.withAlphaComponent(0.5)
    private var herFill = NSColor.white.withAlphaComponent(0.07)
    private var youFill = NSColor.white.withAlphaComponent(0.14)
    private var controlFill = NSColor.white.withAlphaComponent(0.07)  // 中性的控制項（輸入列、迴紋針、標題列膠囊、附件方塊）
    private var capsules: [GlassPane] = []       // 標題列上的中性膠囊（context 用量、人聲）
    private let titleBar = NSStackView()         // 整條標題列（一個 accessory，跟著視窗寬度）
    private var trailingLabels: [NSTextField] = []  // 「大腦」「人聲」：窄時先藏
    private let usage = UsageChip()              // context 用量的膠囊（圓環＋百分比）：啟用中才有；窄時比「人聲」晚藏
    private var usageWanted = false              // 現在該不該有它（啟用中）
    private var togglePane: GlassPane?           // 「啟用／停用」的膠囊

    /// 強調色的三個地方：送出鍵（能送出時）、「↓ 最新」、「啟用」（還沒啟用時，提醒按這裡）。
    private func paintAccents() {
        let dark = isDark
        let accent = accentColor(bubbleColor, dark: dark).color
        let ink = NSColor(white: 0.08, alpha: 1)
        // 三個強調鈕的底色、上面的字、送出鍵的箭頭
        let sendFill: NSColor, jumpFill: NSColor, callFill: NSColor, glyph: NSColor, arrow: NSColor
        if newLook {
            // 亮的強調色配深色字；送出鍵可以按時，玻璃裡再放白色圓底＋深色箭頭
            let p = glassPaint(bubbleColor, material: bubbleMaterial, dark: dark)
            (sendFill, jumpFill, callFill) = (p.accent.color, p.accent.color, p.accent.color)
            glyph = p.accentTextIsDark ? ink : .white
            arrow = ink
        } else {
            (sendFill, jumpFill, callFill) = (accent.withAlphaComponent(0.92), accent.withAlphaComponent(0.88), accent.withAlphaComponent(0.85))
            glyph = accentGlyphIsDark(bubbleColor, dark: dark) ? ink : .white
            arrow = glyph
        }
        let on = sendButton.isEnabled
        sendView.apply(fill: on ? sendFill : controlFill, dark: dark, animated: true)
        Motion.setShown(sendDisc, on && newLook)
        sendButton.contentTintColor = on ? arrow : .tertiaryLabelColor
        attachView.apply(fill: controlFill, dark: dark)
        attachButton.contentTintColor = attachButton.isEnabled ? .labelColor : .tertiaryLabelColor
        jump?.apply(fill: jumpFill, dark: dark)
        jumpButton.attributedTitle = NSAttributedString(string: "↓ 最新", attributes: [.font: NSFont.systemFont(ofSize: 13, weight: .semibold), .foregroundColor: glyph])
        let call = toggleButton.title == "啟用" && toggleButton.isEnabled
        togglePane?.apply(fill: call ? callFill : controlFill, dark: dark, animated: true)
        meter.color = (dark ? accent.blended(withFraction: 0.35, of: .white) : accent.blended(withFraction: 0.25, of: .black)) ?? accent
        typingPane.apply(fill: herFill, dark: dark)
        toggleButton.attributedTitle = NSAttributedString(string: toggleButton.title, attributes: [
            .font: NSFont.systemFont(ofSize: 12, weight: .semibold),
            .foregroundColor: call ? glyph : (toggleButton.isEnabled ? NSColor.labelColor : NSColor.tertiaryLabelColor)])
    }

    private func placeDefault() {
        guard let f = NSScreen.main?.visibleFrame else { window.center(); return }
        window.setFrameOrigin(NSPoint(x: f.maxX - window.frame.width - 40, y: f.minY + 40))
    }

    // MARK: 版面

    /// 標題列（紅黃綠右邊）：狀態文字＋啟用／停用按鈕，按鈕緊接在狀態右邊。
    private func buildTitlebar() {
        titleLabel.font = .systemFont(ofSize: 13, weight: .semibold)
        titleLabel.textColor = .labelColor
        titleLabel.lineBreakMode = .byTruncatingTail
        toggleButton.isBordered = false
        let toggle = Self.capsule(toggleButton)
        togglePane = toggle
        toggleButton.pressTarget = toggle
        toggleButton.target = self
        toggleButton.action = #selector(toggleTapped)
        // 新對話：小妹從頭開始（她不記得前面講的；畫面上的紀錄留著）。要的
        newButton.isBordered = false
        newButton.attributedTitle = NSAttributedString(string: newButton.title, attributes: [
            .font: NSFont.systemFont(ofSize: 12, weight: .semibold), .foregroundColor: NSColor.labelColor])
        newButton.toolTip = "小妹從頭開始，不記得前面講的；畫面上的紀錄留著"
        let newPane = Self.capsule(newButton)
        newButton.pressTarget = newPane
        newButton.target = self
        newButton.action = #selector(newTapped)
        newPane.setContentCompressionResistancePriority(Self.titlebarKeep, for: .horizontal)
        capsules.append(newPane)
        meter.isHidden = true
        meter.toolTip = "麥克風音量"
        meter.setContentCompressionResistancePriority(Self.titlebarKeep, for: .horizontal)
        meter.setContentHuggingPriority(.required, for: .horizontal)
        // 整條標題列只有一個 accessory，寬度跟著視窗走（fitTitlebar）：左「標題＋啟用＋context 用量」、右「人聲＋下拉」。
        // 窄的時候先藏「人聲」兩字、再藏 context 用量、最後才把標題截成「…」；「啟用」與下拉選單永遠完整，不會互相蓋住。
        let spacer = NSView()
        spacer.setContentHuggingPriority(.init(1), for: .horizontal)
        spacer.setContentCompressionResistancePriority(.init(1), for: .horizontal)
        titleLabel.setContentCompressionResistancePriority(.init(200), for: .horizontal)
        titleLabel.setContentHuggingPriority(.init(260), for: .horizontal)
        toggle.setContentCompressionResistancePriority(Self.titlebarKeep, for: .horizontal)
        // 膠囊沒有固有寬度，寬度跟著裡面的按鈕：按鈕本身也要 titlebarKeep，否則被擠成「…」（截圖）
        toggleButton.setContentCompressionResistancePriority(Self.titlebarKeep, for: .horizontal)
        newButton.setContentCompressionResistancePriority(Self.titlebarKeep, for: .horizontal)
        capsules.append(usage.pane)
        titleBar.setViews([titleLabel, toggle, newPane, usage.pane, meter, spacer], in: .leading)
        titleBar.orientation = .horizontal
        titleBar.spacing = 8
        titleBar.alignment = .centerY
        titleBar.distribution = .fill
        titleBar.edgeInsets = NSEdgeInsets(top: 0, left: 6, bottom: 0, right: 10)
        titleBar.frame = NSRect(x: 0, y: 0, width: 300, height: 28)
        dockTitleBar(inWindow: false)
        NotificationCenter.default.addObserver(forName: NSWindow.didResizeNotification, object: window, queue: .main) { [weak self] _ in
            self?.syncWorkPanel()  // 視窗太窄就收起工作欄、變寬再出現（標題列的寬度跟著它）
            self?.fitTitlebar()
        }
        // 全螢幕時 macOS 會把標題列收起來（滑鼠碰到螢幕上緣才出現）：狀態、「啟用／停用」、人聲就看不到也按不到。
        // 所以全螢幕時把同一條搬進視窗內容的最上面（對齊對話欄）；離開全螢幕再搬回標題列。
        NotificationCenter.default.addObserver(forName: NSWindow.willEnterFullScreenNotification, object: window, queue: .main) { [weak self] _ in
            self?.inScreenTransition = true
        }
        NotificationCenter.default.addObserver(forName: NSWindow.didEnterFullScreenNotification, object: window, queue: .main) { [weak self] _ in
            self?.dockTitleBar(inWindow: true)
            self?.roundWindowGlass(false)
            self?.inScreenTransition = false
            self?.layoutDocument()
        }
        NotificationCenter.default.addObserver(forName: NSWindow.willExitFullScreenNotification, object: window, queue: .main) { [weak self] _ in
            self?.inScreenTransition = true
            self?.dockTitleBar(inWindow: false)
            self?.roundWindowGlass(true)
        }
        NotificationCenter.default.addObserver(forName: NSWindow.didExitFullScreenNotification, object: window, queue: .main) { [weak self] _ in
            self?.inScreenTransition = false
            self?.layoutDocument()
        }
    }

    private var inScreenTransition = false   // 進出全螢幕的動畫中：這段時間的位移都不是使用者捲的
    private let fsHeader = NSView()   // 全螢幕時放標題列那一條的地方（平常藏著、不佔高度）
    private var titleInWindow = false

    private func dockTitleBar(inWindow: Bool) {
        while !window.titlebarAccessoryViewControllers.isEmpty { window.removeTitlebarAccessoryViewController(at: 0) }
        titleBar.removeFromSuperview()
        titleInWindow = inWindow
        fsHeader.isHidden = !inWindow
        if inWindow {
            fsHeader.addSubview(titleBar)
        } else {
            let acc = NSTitlebarAccessoryViewController()
            acc.view = titleBar
            acc.layoutAttribute = .leading
            window.addTitlebarAccessoryViewController(acc)
        }
        window.contentView?.layoutSubtreeIfNeeded()
        fitTitlebar()
    }

    /// 標題列右邊放一組控制（大腦、人聲）：說明文字＋下拉選單，下拉選單包成跟「啟用」同一套的玻璃膠囊。
    func setTitlebarTrailing(label: NSTextField, control: NSButton) {
        control.isBordered = false
        control.setContentCompressionResistancePriority(Self.titlebarKeep, for: .horizontal)  // 選單不截成「Qwen3-…」，寧可先藏字
        let pane = Self.capsule(control, pad: 8)
        pane.apply(fill: controlFill, dark: isDark)
        pane.setContentCompressionResistancePriority(Self.titlebarKeep, for: .horizontal)
        capsules.append(pane)
        trailingLabels.append(label)
        titleBar.addArrangedSubview(label)
        titleBar.addArrangedSubview(pane)
        fitTitlebar()
    }

    /// 標題列寬度＝視窗寬度扣掉紅黃綠（工作欄出現時再扣掉它佔的那一段）；空間不夠就依序藏：
    /// 先「大腦」「人聲」幾個字，再 context 用量，最後標題才截成「…」。
    private func fitTitlebar() {
        let leadingInset: CGFloat = 78  // 紅黃綠按鈕佔的寬度
        let w: CGFloat
        if titleInWindow {  // 全螢幕：在視窗內容裡，跟對話欄同寬、置中
            let col = conversationColumn(available: Double(fsHeader.bounds.width))
            w = max(120, CGFloat(col.width))
            titleBar.frame = NSRect(x: CGFloat(col.x), y: 1, width: w, height: 28)
        } else {
            // 工作欄從視窗頂端開始：標題列停在對話欄右緣，人聲選單不會跑到工作欄上面
            w = max(120, window.frame.width - leadingInset - (workShown ? workInset - Self.sideInset : 0))
            if abs(titleBar.frame.width - w) > 0.5 { titleBar.setFrameSize(NSSize(width: w, height: 28)) }
        }
        // 每個元件完整的寬度：有固有寬度的用它（標題被截時 fittingSize 會變小），玻璃膠囊沒有就用 fittingSize；空白彈簧是 0
        func full(_ v: NSView) -> CGFloat { let iw = v.intrinsicContentSize.width; return iw > 0 ? iw : v.fittingSize.width }
        // 要算進去的：「人聲」兩字與 context 用量看「該不該有」（這裡才決定藏不藏）；其餘藏起來的（沒啟用時的音量條）不佔位
        var parts = titleBar.arrangedSubviews.filter { v in
            if let l = v as? NSTextField, trailingLabels.contains(l) { return true }
            if v === usage.pane { return usageWanted }
            return !v.isHidden
        }
        func need() -> CGFloat {
            parts.reduce(0) { $0 + full($1) } + titleBar.spacing * CGFloat(max(0, parts.count - 1)) + titleBar.edgeInsets.left + titleBar.edgeInsets.right
        }
        let hideLabels = need() > w  // 一起藏：只藏一個時幾個選單看起來不對稱
        if hideLabels { parts.removeAll { v in trailingLabels.contains { $0 === v } } }
        for l in trailingLabels where l.isHidden != hideLabels { l.isHidden = hideLabels }
        let hideUsage = !usageWanted || need() > w
        if usage.pane.isHidden != hideUsage {
            usage.pane.isHidden = hideUsage
            if hideUsage { usage.closePopover() }
        }
        guard !titleInWindow else { return }
        // 視窗最小寬度跟著標題列走（縮小時「…」變成「…」，要限制視窗、不是縮按鈕）：
        // 一定要完整的元件（啟用、新對話、音量條、大腦／人聲選單）＋間距＋紅黃綠。選單的字會變（「…」），所以每次重算。
        let keep = parts.filter { v in !(v === titleLabel || v === usage.pane || v is NSTextField && trailingLabels.contains { $0 === v }) && full(v) > 0 }
        let keepW = keep.reduce(0) { $0 + full($1) } + titleBar.spacing * CGFloat(keep.count) + titleBar.edgeInsets.left + titleBar.edgeInsets.right
        let minW = max(520, ceil(keepW + leadingInset + (workShown ? workInset - Self.sideInset : 0)))
        if abs(window.minSize.width - minW) > 0.5 { window.minSize = NSSize(width: minW, height: window.minSize.height) }
        if window.frame.width < minW - 0.5, !window.styleMask.contains(.fullScreen) {
            var f = window.frame
            f.size.width = minW
            DispatchQueue.main.async { [weak self] in self?.window.setFrame(f, display: true) }  // 不在 resize 通知裡改大小
        }
    }

    /// 標題列的 context 用量。`active` false＝沒啟用（藏起來）；`usage` nil＝啟用了但服務還沒給數字（顯示「—」）。
    /// `receivedAt`：這個數字是什麼時候收到的；`connectedAt`：這次啟用第一次連上的時間（都用來算「連了多久」）。
    func setUsage(active: Bool, usage u: ServerMessage.Usage?, receivedAt: Date?, connectedAt: Date?) {
        let textChanged = usage.set(u, receivedAt: receivedAt, connectedAt: connectedAt)
        guard textChanged || active != usageWanted else { return }  // refresh 每 0.3 秒呼叫一次；沒變就不重排
        usageWanted = active
        fitTitlebar()
    }

    /// 小玻璃膠囊：把沒有外框的按鈕／下拉選單放進立體玻璃裡（標題列、「…」）。
    /// 標題列上「…」的元件用 999，不用 required：全部 required 時，只要某一刻放不下（例如視窗剛打開、標題列還是
    /// 初始寬度），AppKit 要丟掉其中幾條 required 才解得開（推測沒再補回），「…」「…」就一直停在 18 pt 寬的「…」
    /// （截圖，空間明明夠）。999 仍比標題（200）和彈簧（1）高，窄時照樣先截標題。
    static let titlebarKeep = NSLayoutConstraint.Priority(999)

    static func capsule(_ control: NSView, height: CGFloat = 24, pad: CGFloat = 11) -> GlassPane {
        let g = GlassPane(cornerRadius: height / 2, depth: 0.7)
        control.translatesAutoresizingMaskIntoConstraints = false
        g.content.addSubview(control)
        g.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            control.centerXAnchor.constraint(equalTo: g.centerXAnchor),
            control.centerYAnchor.constraint(equalTo: g.centerYAnchor),
            g.heightAnchor.constraint(equalToConstant: height),
            g.widthAnchor.constraint(equalTo: control.widthAnchor, constant: 2 * pad),
        ])
        return g
    }

    @objc private func toggleTapped() { onToggle?() }
    @objc private func newTapped() { onNewConversation?() }

    func setToggle(active: Bool, enabled: Bool) {
        let t = active ? "停用" : "啟用"
        guard toggleButton.title != t || toggleButton.isEnabled != enabled else { return }  // refresh 每 0.3 秒呼叫一次
        if toggleButton.title != t { Motion.crossfade(toggleButton) }
        toggleButton.title = t
        toggleButton.isEnabled = enabled
        paintAccents()
    }

    /// 標題列的音量條：`nil` = 沒在收音（藏起來）；其餘是這個音框的音量 0…1。
    func setMicLevel(_ level: Double?) {
        guard let level else {
            if meterOn { meterOn = false; meter.rest(); Motion.setShown(meter, false); fitTitlebar() }
            return
        }
        if !meterOn { meterOn = true; Motion.setShown(meter, true); fitTitlebar() }
        meter.push(level)
    }
    private var meterOn = false

    private func buildStatusBar() {
        statusBar.orientation = .horizontal
        statusBar.spacing = 8
        statusLabel.font = .systemFont(ofSize: 12)
        statusLabel.textColor = .secondaryLabelColor
        statusLabel.lineBreakMode = .byTruncatingTail
        statusLabel.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        if #available(macOS 26.0, *) { retryButton.bezelStyle = .glass } else { retryButton.bezelStyle = .rounded }
        retryButton.controlSize = .small
        retryButton.target = self
        retryButton.action = #selector(retryTapped)
        statusBar.addArrangedSubview(statusLabel)
        statusBar.addArrangedSubview(retryButton)
    }

    private func buildTranscript() {
        scroll.hasVerticalScroller = true
        scroll.autohidesScrollers = true
        scroll.drawsBackground = false
        scroll.contentView.drawsBackground = false
        scroll.documentView = doc
        doc.addSubview(bubbleHost)
        doc.addSubview(text)
        text.textContainer?.replaceLayoutManager(bubbleLM)  // 在每則訊息後面畫泡泡（文字仍是同一個 NSTextView：可選取、Cmd+F）
        text.textContainer?.lineFragmentPadding = 0  // 泡泡位置用段落縮排精算，不要再多 5 點內距（會提早換行、右邊泡泡被切）
        text.isEditable = false
        text.isSelectable = true
        text.drawsBackground = false
        text.isRichText = true
        text.usesFindBar = true                // Cmd+F：系統內建搜尋列（高亮、Cmd+G 下一個、Esc 關閉）
        text.isIncrementalSearchingEnabled = true
        text.delegate = self  // 選取範圍變了要知道：跨泡泡的選取改成整個泡泡變色
        text.isVerticallyResizable = false
        text.isHorizontallyResizable = false
        text.textContainerInset = NSSize(width: 2, height: 18)  // 上下留白：最後一個泡泡的落影不會被捲動區切掉
        text.textContainer?.widthTracksTextView = true
        text.textContainer?.containerSize = NSSize(width: 100, height: CGFloat.greatestFiniteMagnitude)
        NotificationCenter.default.addObserver(forName: NSWindow.didEndLiveResizeNotification, object: window, queue: .main) { [weak self] _ in
            self?.rerenderAll()  // 拖拉視窗時沒重排泡泡，放開才整份重畫一次
        }
        // 對話捲到頂端不是硬切一刀：最上面 18 點淡出
        scroll.wantsLayer = true
        topFade.colors = [NSColor.clear.cgColor, NSColor.black.cgColor]
        scroll.layer?.mask = topFade
        scroll.contentView.postsBoundsChangedNotifications = true
        scroll.contentView.postsFrameChangedNotifications = true
        NotificationCenter.default.addObserver(self, selector: #selector(clipBoundsChanged), name: NSView.boundsDidChangeNotification, object: scroll.contentView)
        NotificationCenter.default.addObserver(self, selector: #selector(clipFrameChanged), name: NSView.frameDidChangeNotification, object: scroll.contentView)
        jumpButton.isBordered = false
        jumpButton.target = self
        jumpButton.action = #selector(jumpTapped)
        jump = Self.capsule(jumpButton, height: 30, pad: 14)
        jump.depth = 0.9
        jump.isHidden = true
        jumpButton.pressTarget = jump
        typingPane.fill(with: typingDots)
        typingPane.isHidden = true
        typingName.isHidden = true
        typingPane.setAccessibilityElement(true)
        typingPane.setAccessibilityLabel("小妹正在想")
        doc.addSubview(typingName)
        doc.addSubview(typingPane)
    }

    private func buildInput() {
        inputScroll.hasVerticalScroller = true
        inputScroll.autohidesScrollers = true
        inputScroll.borderType = .noBorder
        inputScroll.drawsBackground = false
        input.frame = NSRect(x: 0, y: 0, width: 400, height: 50)
        input.minSize = NSSize(width: 0, height: 0)
        input.maxSize = NSSize(width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude)
        inputScroll.documentView = input
        input.isRichText = false
        input.drawsBackground = false
        input.font = .systemFont(ofSize: 14)
        input.textContainerInset = NSSize(width: 10, height: 9)
        input.isVerticallyResizable = true
        input.isHorizontallyResizable = false
        input.autoresizingMask = [.width]
        input.textContainer?.containerSize = NSSize(width: 400, height: CGFloat.greatestFiniteMagnitude)
        input.textContainer?.widthTracksTextView = true
        input.delegate = self
        input.allowsUndo = true
        inputHint.font = .systemFont(ofSize: 12)
        inputHint.textColor = .secondaryLabelColor
        // 像各家通訊軟體：輸入膠囊旁一顆圓形的送出鍵
        sendButton.isBordered = false
        sendButton.title = ""
        sendButton.image = NSImage(systemSymbolName: "arrow.up", accessibilityDescription: "送出")?
            .withSymbolConfiguration(.init(pointSize: 15, weight: .bold))
        sendButton.imagePosition = .imageOnly
        sendButton.toolTip = "送出（Enter）"
        sendButton.setAccessibilityLabel("送出")
        sendDisc.wantsLayer = true
        sendDisc.layer?.backgroundColor = NSColor.white.cgColor
        sendDisc.layer?.cornerRadius = 15
        sendDisc.frame = NSRect(x: 3, y: 3, width: 30, height: 30)  // 送出鍵 36 點：四周留 3 點玻璃
        sendDisc.isHidden = true
        sendView.content.addSubview(sendDisc)
        sendView.fill(with: sendButton)
        sendView.widthAnchor.constraint(equalToConstant: 36).isActive = true
        sendView.heightAnchor.constraint(equalToConstant: 36).isActive = true
        sendButton.pressTarget = sendView
        attachButton.pressTarget = attachView
        sendButton.target = self
        sendButton.action = #selector(sendTapped)
        sendButton.keyEquivalent = ""
        // 迴紋針：跟送出鍵同一套圓形玻璃
        attachButton.isBordered = false
        attachButton.image = NSImage(systemSymbolName: "paperclip", accessibilityDescription: "附加圖片或檔案")?
            .withSymbolConfiguration(.init(pointSize: 15, weight: .semibold))
        attachButton.imagePosition = .imageOnly
        attachButton.toolTip = "附加圖片、PDF 或文字檔（也可以拖進視窗或 ⌘V 貼上）"
        attachButton.setAccessibilityLabel("附加")
        attachButton.target = self
        attachButton.action = #selector(attachTapped)
        attachView.fill(with: attachButton)
        attachView.widthAnchor.constraint(equalToConstant: 36).isActive = true
        attachView.heightAnchor.constraint(equalToConstant: 36).isActive = true
        input.onPasteAttachments = { [weak self] pb in self?.addAttachments(from: pb) ?? false }
        tray.orientation = .horizontal
        tray.spacing = 6
        tray.alignment = .centerY
        tray.distribution = .gravityAreas
    }

    @objc private func attachTapped() {
        AttachmentLoader.pickFiles(for: window) { [weak self] urls in
            guard let self else { return }
            let r = AttachmentLoader.load(urls: urls)
            self.add(r.items, rejected: r.rejected)
        }
    }

    /// 剪貼簿或拖進來的東西變成附件；不是圖片／檔案就回 false（交給一般貼上）。
    @discardableResult
    func addAttachments(from pb: NSPasteboard) -> Bool {
        guard input.isEditable, let r = AttachmentLoader.load(pasteboard: pb) else { return false }
        add(r.items, rejected: r.rejected)
        return true
    }

    /// 驗證用：直接放進待送出的附件（跟貼上、拖進來走同一條路）。
    func attach(_ items: [PendingAttachment]) { add(items, rejected: []) }

    private func add(_ items: [PendingAttachment], rejected: [String]) {
        var items = items
        let images = pending.filter { if case .image = $0.kind { return true } else { return false } }.count
        var dropped = 0
        items = items.filter { a in
            guard case .image = a.kind else { return true }
            if images + items.prefix(while: { $0.name != a.name }).filter({ if case .image = $0.kind { return true } else { return false } }).count < AttachmentLoader.maxImages { return true }
            dropped += 1; return false
        }
        let had = pending.count
        pending += items
        rebuildTray(newFrom: had)
        var notes: [String] = []
        if !rejected.isEmpty { notes.append("看不懂的檔案沒有加入：" + rejected.prefix(3).joined(separator: "、") + "（支援圖片、PDF、文字檔）") }
        if dropped > 0 { notes.append("一次最多 \(AttachmentLoader.maxImages) 張圖片") }
        if !notes.isEmpty { inputHint.stringValue = notes.joined(separator: "；") }
        window.makeFirstResponder(input)
    }

    /// 重排附件列。`newFrom`：從第幾個開始是剛加的（一個接一個彈出來）。
    private func rebuildTray(newFrom: Int? = nil) {
        trayGen += 1
        tray.arrangedSubviews.forEach { $0.removeFromSuperview() }
        var fresh: [NSView] = []
        for (i, a) in pending.enumerated() {
            let c = chip(for: a, index: i)
            tray.addArrangedSubview(c)
            if let n = newFrom, i >= n { fresh.append(c) }
        }
        let h: CGFloat = pending.isEmpty ? 0 : 40
        tray.isHidden = pending.isEmpty
        if trayHeight.constant != h {  // 附件列出現／收起：對話區跟著滑上去／滑下來，不用跳的
            gliding {
                trayHeight.constant = h
                window.contentView?.layoutSubtreeIfNeeded()
            }
        } else {
            window.contentView?.layoutSubtreeIfNeeded()
        }
        for (k, c) in fresh.enumerated() { Motion.popIn(c, from: 0.7, delay: Double(k) * 0.05) }
        paintAccents()
    }

    /// 附件方塊縮小淡出，然後重排（中途又有變動就以最新的為準）。
    private func dismissChips(_ chips: [NSView]) {
        guard !chips.isEmpty, !Motion.reduce else { rebuildTray(); return }
        trayGen += 1
        let gen = trayGen
        for (k, c) in chips.enumerated() {
            Motion.popOut(c, to: 0.6) { [weak self] in
                if k == chips.count - 1, let self, gen == self.trayGen { self.rebuildTray() }
            }
        }
    }

    /// 一個附件小方塊：縮圖＋檔名＋✕（玻璃膠囊）。
    private func chip(for a: PendingAttachment, index: Int) -> NSView {
        let pane = GlassPane(cornerRadius: 10, depth: 0.6)
        pane.apply(fill: controlFill, dark: isDark)
        let thumb = NSImageView(image: a.thumbnail)
        thumb.imageScaling = .scaleProportionallyUpOrDown
        thumb.wantsLayer = true
        thumb.layer?.cornerRadius = 5
        thumb.layer?.masksToBounds = true
        let label = NSTextField(labelWithString: a.name)
        label.font = .systemFont(ofSize: 11)
        label.textColor = .secondaryLabelColor
        label.lineBreakMode = .byTruncatingMiddle
        let close = NSButton(title: "", target: self, action: #selector(removeChip(_:)))
        close.isBordered = false
        close.image = NSImage(systemSymbolName: "xmark.circle.fill", accessibilityDescription: "移除 \(a.name)")
        close.contentTintColor = .secondaryLabelColor
        close.tag = index
        let row = NSStackView(views: [thumb, label, close])
        row.orientation = .horizontal
        row.spacing = 6
        row.edgeInsets = NSEdgeInsets(top: 4, left: 5, bottom: 4, right: 6)
        // 用約束把內容釘在玻璃四邊，玻璃的寬度才會被內容撐開（fill(with:) 是自動縮放鋪滿，不會回報寬度，
        // 放進 stack view 會被壓成一條細線）
        pane.content.addSubview(row)
        for v in [thumb, label, close, row, pane] as [NSView] { v.translatesAutoresizingMaskIntoConstraints = false }
        NSLayoutConstraint.activate([
            row.leadingAnchor.constraint(equalTo: pane.leadingAnchor),
            row.trailingAnchor.constraint(equalTo: pane.trailingAnchor),
            row.topAnchor.constraint(equalTo: pane.topAnchor),
            row.bottomAnchor.constraint(equalTo: pane.bottomAnchor),
            thumb.widthAnchor.constraint(equalToConstant: 26), thumb.heightAnchor.constraint(equalToConstant: 26),
            label.widthAnchor.constraint(lessThanOrEqualToConstant: 110),
            pane.heightAnchor.constraint(equalToConstant: 34),
        ])
        return pane
    }

    @objc private func removeChip(_ sender: NSButton) {
        guard pending.indices.contains(sender.tag) else { return }
        pending.remove(at: sender.tag)
        let chips = tray.arrangedSubviews
        guard chips.indices.contains(sender.tag) else { rebuildTray(); return }
        dismissChips([chips[sender.tag]])
    }

    /// 送出後清掉待送的附件。
    func clearAttachments() {
        pending = []
        dismissChips(tray.arrangedSubviews)
    }

    private func inputRow() -> NSView {
        let outer = NSView()
        inputHeight = inputBox.heightAnchor.constraint(equalToConstant: 36)
        trayHeight = tray.heightAnchor.constraint(equalToConstant: 0)
        tray.isHidden = true
        for s in [jump!, tray, attachView, inputBox, sendView, hintPad, inputHint, versionLabel] as [NSView] { s.translatesAutoresizingMaskIntoConstraints = false; outer.addSubview(s) }
        // 「↓ 最新」有自己的一條位置（對話區跟輸入列之間，出現時才撐開）：不會壓在訊息的字上面
        jumpStrip = tray.topAnchor.constraint(equalTo: outer.topAnchor, constant: 0)
        let v = Self.columnGuide(in: outer)  // 跟對話欄同寬、置中：全螢幕時輸入膠囊不會橫跨整個螢幕
        NSLayoutConstraint.activate([
            tray.leadingAnchor.constraint(equalTo: v.leadingAnchor),
            tray.trailingAnchor.constraint(lessThanOrEqualTo: v.trailingAnchor),
            jumpStrip,
            jump.centerXAnchor.constraint(equalTo: v.centerXAnchor),
            jump.topAnchor.constraint(equalTo: v.topAnchor, constant: 2),
            trayHeight,
            attachView.leadingAnchor.constraint(equalTo: v.leadingAnchor),
            attachView.bottomAnchor.constraint(equalTo: inputBox.bottomAnchor),
            inputBox.leadingAnchor.constraint(equalTo: attachView.trailingAnchor, constant: 8),
            inputBox.topAnchor.constraint(equalTo: tray.bottomAnchor, constant: 6),
            inputHeight,
            sendView.leadingAnchor.constraint(equalTo: inputBox.trailingAnchor, constant: 8),
            sendView.trailingAnchor.constraint(equalTo: v.trailingAnchor),
            sendView.bottomAnchor.constraint(equalTo: inputBox.bottomAnchor),
            inputHint.leadingAnchor.constraint(equalTo: v.leadingAnchor, constant: 4),
            inputHint.trailingAnchor.constraint(lessThanOrEqualTo: versionLabel.leadingAnchor, constant: -8),
            versionLabel.trailingAnchor.constraint(equalTo: v.trailingAnchor, constant: -4),
            versionLabel.firstBaselineAnchor.constraint(equalTo: inputHint.firstBaselineAnchor),
            inputHint.topAnchor.constraint(equalTo: inputBox.bottomAnchor, constant: 3),
            inputHint.bottomAnchor.constraint(equalTo: v.bottomAnchor),
            hintPad.leadingAnchor.constraint(equalTo: inputHint.leadingAnchor, constant: -5),
            hintPad.trailingAnchor.constraint(equalTo: inputHint.trailingAnchor, constant: 5),
            hintPad.topAnchor.constraint(equalTo: inputHint.topAnchor, constant: -1),
            hintPad.bottomAnchor.constraint(equalTo: inputHint.bottomAnchor, constant: 1),
        ])
        return outer
    }

    /// 一條跟對話欄對齊的參考線：最寬 760、置中；容器比較窄時就是整個寬度。
    private static func columnGuide(in container: NSView) -> NSLayoutGuide {
        let g = NSLayoutGuide()
        container.addLayoutGuide(g)
        let fill = g.widthAnchor.constraint(equalTo: container.widthAnchor)
        fill.priority = .init(400)  // 比「拖拉視窗」(510) 低：不會反過來卡住視窗寬度
        NSLayoutConstraint.activate([
            g.topAnchor.constraint(equalTo: container.topAnchor), g.bottomAnchor.constraint(equalTo: container.bottomAnchor),
            g.centerXAnchor.constraint(equalTo: container.centerXAnchor),
            g.widthAnchor.constraint(lessThanOrEqualToConstant: CGFloat(conversationMaxWidth)), fill,
        ])
        return g
    }

    // MARK: 對外

    func show() {
        if window.isMiniaturized { window.deminiaturize(nil) }
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        syncWorkPanel()  // 視窗看得到了：工作欄開始輪詢
    }

    /// 顯示視窗但不啟用 App、不變成 key window（使用者正在別的 App 打字時不被打斷）。
    func showWithoutFocus() {
        if window.isMiniaturized { window.deminiaturize(nil) }
        window.orderFront(nil)
        syncWorkPanel()
    }

    /// 把沒送出的文字放回輸入框（跟打字一樣會依內容長高）。
    func restoreInput(_ t: String) {
        input.string = t
        fitInput()
    }

    func setTitle(_ state: String) {
        let t = "櫃檯小妹 — " + state
        guard window.title != t else { return }  // refresh 每 0.3 秒呼叫一次；沒變就不要重設
        window.title = t           // Mission Control／視窗選單仍看得到
        window.miniwindowTitle = t
        let animate = !Motion.reduce && window.isVisible && !titleLabel.stringValue.isEmpty
        if animate { Motion.crossfade(titleLabel) }
        titleLabel.stringValue = t
        fitTitlebar()
        if animate {  // 標題變長變短時，「啟用」跟音量條滑到新位置，不用跳的
            NSAnimationContext.runAnimationGroup { ctx in
                ctx.duration = 0.28
                ctx.timingFunction = CAMediaTimingFunction(name: .easeOut)
                ctx.allowsImplicitAnimation = true
                titleBar.layoutSubtreeIfNeeded()
            }
        }
    }

    /// 上方的狀態列：nil = 藏起來。
    func setStatus(_ s: String?, retry: Bool = false) {
        statusBar.isHidden = s == nil
        statusLabel.stringValue = s ?? ""
        retryButton.isHidden = !retry
    }

    /// 總機接通中：上方顯示「接通中：<編號> <名字>」與掛斷鈕；收到 idle 就藏起來。
    func setSwitchboard(_ s: SwitchboardState) {
        switchboardBar.isHidden = !s.connected
        switchboardLabel.stringValue = s.label
        switchboardLabel.toolTip = s.label.isEmpty ? nil : s.label
    }

    private func buildSwitchboardBar() {
        switchboardBar.orientation = .horizontal
        switchboardBar.spacing = 8
        switchboardBar.alignment = .centerY
        switchboardBar.edgeInsets = NSEdgeInsets(top: 0, left: Self.sideInset, bottom: 0, right: Self.sideInset)
        switchboardLabel.font = .systemFont(ofSize: 12, weight: .medium)
        switchboardLabel.textColor = .labelColor
        switchboardLabel.lineBreakMode = .byTruncatingTail
        switchboardLabel.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        hangupButton.isBordered = false
        hangupButton.target = self
        hangupButton.action = #selector(hangupTapped)
        hangupPane = Self.capsule(hangupButton, height: 22, pad: 9)
        if let pane = hangupPane {
            capsules.append(pane)
            switchboardBar.addArrangedSubview(pane)
        }
        switchboardBar.addArrangedSubview(switchboardLabel)
        switchboardBar.setViews([switchboardLabel, hangupPane].compactMap { $0 }, in: .leading)
    }

    @objc private func hangupTapped() { onHangup?() }

    /// 驗證用（只在 COUNTER_TEST_HOOKS=1 時由 App 設）：不用真的啟用，也把送出鍵畫成可送出、顯示「↓ 最新」，截圖看強調色。
    var previewAccents = false { didSet { updateJump() } }

    func setInputEnabled(_ on: Bool, hint: String?) {
        let on = on || previewAccents
        input.isEditable = on
        input.textColor = on ? .labelColor : .tertiaryLabelColor
        sendButton.isEnabled = on
        attachButton.isEnabled = on
        paintAccents()
        inputHint.stringValue = hint ?? "Enter 送出、Shift+Enter 換行；打字小妹只回文字、不出聲"
    }

    func showFindBar() {
        window.makeFirstResponder(text)
        let item = NSMenuItem(); item.tag = Int(NSTextFinder.Action.showFindInterface.rawValue)
        text.performFindPanelAction(item)
    }

    // MARK: 輸入框：Enter 送出、Shift+Enter 換行

    /// 輸入框最多 typedMaxLength 字（跟服務端存的長度一致，畫面與紀錄才不會不一樣）。
    func textView(_ tv: NSTextView, shouldChangeTextIn range: NSRange, replacementString s: String?) -> Bool {
        guard tv === input, let s else { return true }
        let after = (tv.string as NSString).replacingCharacters(in: range, with: s)
        if typedLength(after) <= typedMaxLength { return true }
        inputHint.stringValue = "最多 \(typedMaxLength) 字，超過的部分沒有放進來"
        return false
    }

    func textView(_ tv: NSTextView, doCommandBy sel: Selector) -> Bool {
        guard tv === input, sel == #selector(NSResponder.insertNewline(_:)) else { return false }
        if NSApp.currentEvent?.modifierFlags.contains(.shift) == true {
            tv.insertNewlineIgnoringFieldEditor(nil)
        } else {
            sendTapped()
        }
        return true
    }

    func textDidChange(_ n: Notification) {
        if (n.object as? NSTextView) === input { fitInput() }
    }

    /// 輸入膠囊的高度跟著內容：一行時是膠囊，多行時長高，超過約 5 行就在裡面捲。
    private func fitInput() {
        guard let lm = input.layoutManager, let tc = input.textContainer else { return }
        lm.ensureLayout(for: tc)
        let h = ceil(lm.usedRect(for: tc).height) + 2 * input.textContainerInset.height
        let target = min(max(h, 36), 112)
        if inputHeight.constant != target { inputHeight.constant = target }
    }

    @objc private func sendTapped() {
        let t = input.string.trimmingCharacters(in: .whitespacesAndNewlines)
        guard input.isEditable else { return }
        if !pending.isEmpty {
            if onSendAttachments?(t, pending) == true { input.string = ""; fitInput(); clearAttachments(); sentFeedback() }
            else { inputHint.stringValue = "附件沒送出，請重試（附件和文字都還在）" }
            return
        }
        guard !t.isEmpty else { return }
        if onSend?(t) == true { input.string = ""; fitInput(); sentFeedback() } else { inputHint.stringValue = "沒送出，請重試（文字還在）" }
    }

    /// 送出成功：用 Enter 送的也讓送出鍵「按」一下（用滑鼠按的已經有按下回饋）。
    private func sentFeedback() {
        if NSApp.currentEvent?.type == .keyDown { Motion.tap(sendView) }
    }

    @objc private func retryTapped() { onRetry?() }

    // MARK: 對話紀錄：畫

    /// 用最新的紀錄重畫。逐字顯示或新增幾則時只重畫改過的那則以後（`changedFrom`）；
    /// 合併歷史、清除、字體／透明度／淺深色改了才整份重畫。
    func update(_ t: Transcript) {
        let entries = t.entries
        if entries.isEmpty { follow.jumpToLatest() }  // 清空後沒有東西可以往上看：恢復跟隨、收起「↓ 最新」
        let structural = t.revision != renderedRevision
        let full = needsFullRedraw || structural || renderedCount == 0 || entries.count < renderedCount
        if !full && t.changedFrom == nil { return }
        // 從改過的那則畫起；新增的時候前一則的結尾要補換行，所以至少從畫面上的最後一則開始。
        let from = full ? 0 : max(0, min(t.changedFrom ?? renderedCount - 1, renderedCount - 1))
        let st = currentStyle()
        let storage = text.textStorage!
        let oldDocH = doc.frame.height
        let oldY = scroll.contentView.bounds.origin.y
        let grewOnTop = structural && entries.count > renderedCount && renderedCount > 0
        // 動態只給「接在最後面的新內容」：整份重畫、載入歷史、往上看舊訊息時都不動
        let animate = !full && canAnimate && follow.following
        let oldCount = renderedCount
        let before = animate ? anchorY() : 0
        storage.beginEditing()
        if full {
            storage.setAttributedString(render(entries, from: 0, style: st))
        } else {
            storage.replaceCharacters(in: NSRange(location: entryStarts[from], length: storage.length - entryStarts[from]),
                                      with: render(entries, from: from, style: st))
        }
        storage.endEditing()
        let dirty = full ? 0 : entryStarts[from]
        bubblesDirtyFrom = min(bubblesDirtyFrom ?? dirty, dirty)
        renderedCount = entries.count
        renderedRevision = t.revision
        needsFullRedraw = false
        growGlass = animate
        layoutDocument()
        growGlass = false
        if animate {
            glide(from: before)
            if entries.count > oldCount, oldCount < entryStarts.count { appear(fromCharacter: entryStarts[oldCount]) }
        }
        if !follow.following && grewOnTop {  // 上面多了舊內容：眼前的字不動
            scrollTo(y: anchoredScrollY(oldY: oldY, addedHeight: doc.frame.height - oldDocH))
        }
    }

    private func rerenderAll() {
        needsFullRedraw = true
        style = nil
        requestRedraw?()
    }

    /// 畫字用的字型、顏色、陰影；只在字體、淺深色、透明度門檻改變時重建。
    private struct Style {
        let key: String
        let small: NSFont, bold: NSFont, body: NSFont
        let shadow: NSShadow, para: NSParagraphStyle, center: NSParagraphStyle
    }

    private static let dayFormat: DateFormatter = {
        let f = DateFormatter(); f.dateFormat = "yyyy年M月d日 EEEE"; f.locale = Locale(identifier: "zh_TW"); return f
    }()
    private static let timeFormat: DateFormatter = { let f = DateFormatter(); f.dateFormat = "HH:mm"; return f }()

    private func currentStyle() -> Style {
        let dark = window.effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
        let key = "\(fontSize)-\(dark)"
        if let st = style, st.key == key { return st }
        let fs = CGFloat(fontSize)
        // 沒有泡泡墊著的字（名字、日期、系統訊息）加相反色的淡陰影（深色模式白字配黑影）。
        let shadow = NSShadow()
        shadow.shadowColor = (dark ? NSColor.black : NSColor.white).withAlphaComponent(1)
        shadow.shadowBlurRadius = 2.5
        shadow.shadowOffset = .zero
        let para = NSMutableParagraphStyle(); para.paragraphSpacing = fs * 0.45
        let center = NSMutableParagraphStyle(); center.alignment = .center; center.paragraphSpacing = fs * 0.4; center.paragraphSpacingBefore = fs * 0.3
        let st = Style(key: key, small: .monospacedDigitSystemFont(ofSize: max(10, fs * 0.72), weight: .regular),
                       bold: .systemFont(ofSize: max(10, fs * 0.74), weight: .medium), body: .systemFont(ofSize: fs, weight: .regular),
                       shadow: shadow, para: para, center: center)
        style = st
        return st
    }

    /// 泡泡的版面常數（點）：左右留白、泡泡內距、泡泡之間的距離、泡泡最寬佔多少。
    private static let sideMargin: CGFloat = 6, gap: CGFloat = 6, maxFraction: CGFloat = 0.74
    private static let padX = BubbleLayoutManager.padX, padY = BubbleLayoutManager.padY  // 同一組：文字縮排與泡泡外框才對得齊

    /// 她的訊息：markdown（問 Claude 的長答案）畫成粗體、程式碼、連結；換行改行分隔，整則仍是同一個泡泡。
    private func marked(_ text: String, _ st: Style) -> NSMutableAttributedString {
        let out = NSMutableAttributedString()
        let bold = NSFontManager.shared.convert(st.body, toHaveTrait: .boldFontMask)
        let code = NSFont.monospacedSystemFont(ofSize: st.body.pointSize * 0.9, weight: .regular)
        for span in markdownSpans(text) {
            var a: [NSAttributedString.Key: Any] = [.font: st.body, .foregroundColor: NSColor.labelColor]
            switch span.style {
            case .plain: break
            case .bold: a[.font] = bold
            case .code: a[.font] = code; a[.foregroundColor] = NSColor.secondaryLabelColor
            case .link(let u): a[.link] = u
            }
            out.append(NSAttributedString(string: span.text.replacingOccurrences(of: "\n", with: "\u{2028}"), attributes: a))
        }
        return out
    }

    private func render(_ entries: [Entry], from: Int, style st: Style) -> NSAttributedString {
        let out = NSMutableAttributedString()
        let offset = from == 0 ? 0 : entryStarts[from]  // 這次從哪裡開始重畫
        entryStarts.removeSubrange(min(from, entryStarts.count)...)
        let lo = max(0, from - 1)  // 標示只看前後一則：從前一則算起就夠，不必每個字都重算整份
        let marks = bubbleMarks(Array(entries[lo...]))
        let cw = max(120, renderedWidth - 2 * text.textContainerInset.width)  // 文字區寬度
        let maxText = floor(cw * Self.maxFraction) - 2 * Self.padX
        for i in from..<entries.count {
            entryStarts.append(offset + out.length)
            let e = entries[i]
            let prev = i > 0 ? entries[i - 1].time : nil
            let date = Date(timeIntervalSince1970: e.time)
            let last = i == entries.count - 1
            if needsDateDivider(previous: prev, current: e.time) {
                out.append(NSAttributedString(string: "── \(Self.dayFormat.string(from: date)) ──\n",
                    attributes: [.font: st.small, .foregroundColor: NSColor.secondaryLabelColor, .paragraphStyle: st.center, .shadow: st.shadow, .pad: true]))
            }
            if e.role == .system {  // 系統訊息：置中小字，不是泡泡
                out.append(NSAttributedString(string: "⚠︎ " + e.text + "  " + Self.timeFormat.string(from: date) + (last ? "" : "\n"),
                    attributes: [.font: st.small, .foregroundColor: NSColor.systemOrange, .paragraphStyle: st.center, .shadow: st.shadow, .pad: true]))
                continue
            }
            let right = isRightSide(e.role)
            let m = marks[i - lo]
            // 泡泡內容：訊息（裡面的換行改成行分隔，整則仍是同一段 → 同一個泡泡）＋同分鐘最後一則才有的時間
            var shown = e.role == .you ? tightenCJKSpacing(e.text) : e.text  // 語音辨識常回「現 在 再 繼 續」
            if !e.images.isEmpty {  // 圖片直接畫在泡泡裡，文字裡的「[圖片]」標籤就不用了
                shown = shown.replacingOccurrences(of: "[圖片] ", with: "").replacingOccurrences(of: "[圖片]", with: "")
            }
            let body = e.role == .her ? marked(shown, st) : NSMutableAttributedString(string: shown.replacingOccurrences(of: "\n", with: "\u{2028}"),
                attributes: [.font: st.body, .foregroundColor: NSColor.labelColor])
            if !e.images.isEmpty {
                let pics = NSMutableAttributedString()
                for d in e.images {
                    guard let img = NSImage(data: d), img.size.width > 0 else { continue }
                    let side = min(220, maxText)
                    let k = min(side / img.size.width, side / img.size.height, 1)
                    let att = NSTextAttachment()
                    att.image = img
                    att.bounds = CGRect(x: 0, y: 0, width: floor(img.size.width * k), height: floor(img.size.height * k))
                    if pics.length > 0 { pics.append(NSAttributedString(string: " ")) }
                    pics.append(NSAttributedString(attachment: att))
                }
                if body.length > 0 { pics.append(NSAttributedString(string: "\u{2028}", attributes: [.font: st.body])) }
                body.insert(pics, at: 0)
            }
            if m.showTime {
                body.append(NSAttributedString(string: "\u{00A0}\u{00A0}" + Self.timeFormat.string(from: date),
                    attributes: [.font: st.small, .baselineOffset: -1,
                                 .foregroundColor: NSColor.secondaryLabelColor]))
            }
            // 泡泡寬度＝文字自然寬度（最多 maxText）；短訊息的泡泡貼著字，長訊息換行後每行都對齊泡泡左緣
            let natural = ceil(body.boundingRect(with: NSSize(width: maxText, height: .greatestFiniteMagnitude),
                                                 options: [.usesLineFragmentOrigin, .usesFontLeading]).width) + 1
            let w = min(maxText, natural)
            let left = right ? cw - Self.sideMargin - Self.padX - w : Self.sideMargin + Self.padX
            if m.showName {
                let np = NSMutableParagraphStyle()
                np.alignment = right ? .right : .left
                np.firstLineHeadIndent = Self.sideMargin + 4; np.headIndent = Self.sideMargin + 4
                np.tailIndent = -(Self.sideMargin + 4)
                np.paragraphSpacingBefore = Self.gap
                np.paragraphSpacing = Self.padY + 2
                out.append(NSAttributedString(string: speakerLabel(e.role) + "\n",
                    attributes: [.font: st.bold, .foregroundColor: NSColor.secondaryLabelColor,
                                 .paragraphStyle: np, .shadow: st.shadow]))  // 名字只是字、不墊霧：墊了會跟下面的泡泡黏成一團
            }
            let bp = NSMutableParagraphStyle()
            bp.alignment = .left
            bp.firstLineHeadIndent = left; bp.headIndent = left
            bp.tailIndent = -(cw - left - w)   // 從右邊往內：泡泡右緣
            bp.lineBreakMode = .byWordWrapping
            bp.paragraphSpacingBefore = m.showName ? 0 : Self.gap + Self.padY
            bp.paragraphSpacing = Self.padY
            body.addAttributes([.paragraphStyle: bp, .bubble: right],
                               range: NSRange(location: 0, length: body.length))
            if !last { body.append(NSAttributedString(string: "\n", attributes: [.paragraphStyle: bp])) }
            out.append(body)
        }
        return out
    }

    // MARK: 對話紀錄：版面與捲動

    /// 文字高度 → 文件高度（至少一個視窗高）→ 文字貼底 → 跟隨中就捲到底。
    private func layoutDocument() {
        let was = programmaticScroll
        programmaticScroll = true
        defer { programmaticScroll = was }
        // 捲動區是整個視窗寬（捲軸在視窗邊、滑鼠在哪都能捲）；裡面的對話欄最寬 760、置中
        let fullW = scroll.contentSize.width
        let col = conversationColumn(available: Double(fullW))
        let w = CGFloat(col.width), x0 = CGFloat(col.x)
        let vh = scroll.contentSize.height
        guard let lm = text.layoutManager, let tc = text.textContainer else { return }
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        topFade.frame = scroll.bounds
        topFade.startPoint = CGPoint(x: 0.5, y: 0)
        topFade.endPoint = CGPoint(x: 0.5, y: 18 / max(18, scroll.bounds.height))
        CATransaction.commit()
        let tw = max(10, w - 2 * text.textContainerInset.width)
        if tc.containerSize.width != tw {  // 寬度沒變就不要重設（重設會讓整份重新排版）
            tc.containerSize = NSSize(width: tw, height: .greatestFiniteMagnitude)
            bubblesDirtyFrom = 0
        }
        if abs(w - renderedWidth) > 0.5 {  // 泡泡位置依寬度算：寬度變了整份重畫；拖拉視窗中只重畫一次（放開時）
            renderedWidth = w
            if renderedCount > 0 && !window.inLiveResize && !reflowing { DispatchQueue.main.async { [weak self] in self?.rerenderAll() } }
        }
        lm.ensureLayout(for: tc)
        let usedH = lm.usedRect(for: tc).height
        let textH = ceil(usedH + 2 * text.textContainerInset.height)
        // 「小妹正在想」佔的高度＝她的名字＋一行字的泡泡會佔的高度：她的第一個字出現時，版面不會動
        let st = currentStyle()
        let nameH = ceil(lm.defaultLineHeight(for: st.bold)), bodyH = ceil(lm.defaultLineHeight(for: st.body))
        let typingH = typingShown ? Self.padY + Self.gap + nameH + Self.padY + 2 + bodyH : 0
        let contentH = textH + typingH
        let docH = max(contentH, vh)
        doc.frame = NSRect(x: 0, y: 0, width: fullW, height: docH)
        let top = bottomAlignedOffset(contentHeight: contentH, viewportHeight: vh)
        text.frame = NSRect(x: x0, y: top, width: w, height: textH)
        if typingShown {
            let usedBottom = top + text.textContainerInset.height + usedH
            let x = x0 + text.textContainerInset.width + Self.sideMargin
            let nameY = usedBottom + (renderedCount > 0 ? Self.padY + Self.gap : 0)
            typingName.frame = NSRect(x: x + 4, y: nameY, width: 120, height: nameH)
            typingPane.frame = NSRect(x: x, y: nameY + nameH + 2, width: 2 * Self.padX + typingDots.intrinsicContentSize.width + 4, height: bodyH + 2 * Self.padY)
        }
        if let d = bubblesDirtyFrom {  // 只重算改過的那則以後
            bubblesDirtyFrom = nil
            let o = text.textContainerOrigin
            bubbles.removeAll { $0.location >= d }
            pads.removeAll { $0.location >= d }
            let len = text.textStorage?.length ?? 0
            if d < len {
                pads += bubbleLM.pads(in: NSRange(location: d, length: len - d)).map {
                    BubbleLayoutManager.Bubble(location: $0.location, length: $0.length, rect: $0.rect.offsetBy(dx: o.x, dy: o.y), right: false)
                }
                bubbles += bubbleLM.bubbles(in: NSRange(location: d, length: len - d)).map {
                    BubbleLayoutManager.Bubble(location: $0.location, length: $0.length, rect: $0.rect.offsetBy(dx: o.x, dy: o.y), right: $0.right)
                }
            }
        }
        if follow.following { scrollTo(y: docH - vh) }
        lastVisibleMaxY = scroll.contentView.bounds.maxY  // 縮放、貼底位移後更新基準，下次判斷往上／往下捲才準
        updateJump()
        updateSelectionTint(place: false)
        placeGlass()
    }

    /// 把玻璃片擺到畫面附近的泡泡後面；捲出去的回收再用（歷史很長時也只有十幾片）。
    private func placeGlass() {
        let dark = isDark
        if bubbleHost.frame != text.frame { bubbleHost.frame = text.frame }
        let near = scroll.contentView.bounds.offsetBy(dx: 0, dy: -text.frame.minY).insetBy(dx: 0, dy: -240)
        var next: [Int: GlassPane] = [:]
        var wanted: [(key: Int, rect: NSRect)] = []
        for b in bubbles where b.rect.maxY >= near.minY && b.rect.minY <= near.maxY {
            let key = b.location * 2 + (b.right ? 1 : 0)
            wanted.append((key, b.rect))
            if let v = liveGlass.removeValue(forKey: key) { next[key] = v }
        }
        for (_, v) in liveGlass { v.isHidden = true; spareGlass.append(v) }
        for w in wanted {
            let v: GlassPane
            var isNew = false
            if let have = next[w.key] { v = have }
            else if let reuse = spareGlass.popLast() { v = reuse; v.isHidden = false; v.frame = .zero; isNew = true }
            else {
                isNew = true
                v = GlassPane(cornerRadius: BubbleLayoutManager.radius)
                bubbleHost.addSubview(v)
            }
            if v.frame != w.rect {
                // 逐字顯示：一次多一個字的寬度直接到位（泡泡永遠包住字，不會慢半拍）；換行長高、或一次多一大段才用滑的
                let jump = abs(w.rect.height - v.frame.height) > 1 || abs(w.rect.width - v.frame.width) > 40
                v.setFrame(w.rect, animated: growGlass && jump && next[w.key] != nil)
            }
            next[w.key] = v
            v.solid = solidBubbles
            v.apply(fill: fill(forBubble: w.key), dark: dark, animated: tintChanging && !isNew)
        }
        liveGlass = next
        // 小字後面的霧：只有新風格有
        var nextPads: [Int: GlassPane] = [:]
        let padAlpha = CGFloat(nameplatePadAlpha(opacity: opacity))  // 霧度高時整片已經糊了，墊子淡掉、到 50% 拿掉
        for p in pads where newLook && padAlpha > 0 && p.rect.maxY >= near.minY && p.rect.minY <= near.maxY {
            let v: GlassPane
            if let have = livePads.removeValue(forKey: p.location) { v = have }
            else if let reuse = sparePads.popLast() { v = reuse; v.isHidden = false }
            else { v = GlassPane(cornerRadius: 9, pad: true); bubbleHost.addSubview(v) }
            if v.frame != p.rect { v.frame = p.rect }
            v.apply(fill: .clear, dark: dark)
            v.alphaValue = padAlpha
            nextPads[p.location] = v
        }
        for (_, v) in livePads { v.isHidden = true; sparePads.append(v) }
        livePads = nextPads
    }

    private var tintChanging = false

    private func fill(forBubble key: Int) -> NSColor {
        if selectedBubbles.contains(key) { return selectedFill }
        return key & 1 == 1 ? youFill : herFill
    }

    /// 選取的樣子：跨兩個以上的泡泡（或整個泡泡都選到）→ 碰到的每個泡泡整個變色，不畫逐行的反白，泡泡外的名字不框；
    /// 只在一個泡泡裡選一段 → 貼著字的淡淡反白。⌘C 複製的內容不受影響（選取範圍還是同一個）。
    private func updateSelectionTint(place: Bool = true) {
        let sel = text.selectedRange()
        guard sel.length > 0 || !selectedBubbles.isEmpty || bubbleLM.suppressSelectionFill else { return }
        var touched: Set<Int> = []
        var whole = false
        if sel.length > 0 {
            for b in bubbles where b.location < NSMaxRange(sel) && b.location + b.length > sel.location {
                touched.insert(b.location * 2 + (b.right ? 1 : 0))
                if sel.location <= b.location && NSMaxRange(sel) >= b.location + b.length { whole = true }
            }
        }
        let tint = touched.count >= 2 || whole
        if bubbleLM.suppressSelectionFill != tint {
            bubbleLM.suppressSelectionFill = tint
            text.needsDisplay = true
        }
        let now = tint ? touched : []
        guard now != selectedBubbles else { return }
        selectedBubbles = now
        if place {
            tintChanging = canAnimate
            placeGlass()
            tintChanging = false
        }
    }

    func textViewDidChangeSelection(_ n: Notification) {
        if (n.object as? NSTextView) === text { updateSelectionTint() }
    }

    private func scrollTo(y: Double) {
        let was = programmaticScroll
        programmaticScroll = true
        let maxY = max(0, doc.frame.height - scroll.contentSize.height)
        scroll.contentView.scroll(to: NSPoint(x: 0, y: min(max(0, y), maxY)))
        scroll.reflectScrolledClipView(scroll.contentView)
        lastVisibleMaxY = scroll.contentView.bounds.maxY
        programmaticScroll = was
    }

    private static let userScrollEvents: Set<NSEvent.EventType> = [.scrollWheel, .leftMouseDragged, .leftMouseDown, .keyDown]

    @objc private func clipBoundsChanged() {
        guard !programmaticScroll else { return }
        // 只有使用者自己捲（滾輪、觸控板、拖捲軸、鍵盤翻頁）才算；調整視窗大小、全螢幕切換造成的位移不算，否則會誤判成「往上捲」。
        // 「目前的事件」可能是很久以前的一次點擊（之後視窗自己變了大小）：要是剛剛發生、而且是這個視窗的才算。
        guard let e = NSApp.currentEvent, Self.userScrollEvents.contains(e.type), e.window == nil || e.window === window,
              ProcessInfo.processInfo.systemUptime - e.timestamp < 0.5, !window.inLiveResize, !inScreenTransition else { layoutDocument(); return }
        let b = scroll.contentView.bounds
        follow.userScrolled(visibleMaxY: b.maxY, documentHeight: doc.frame.height, previousVisibleMaxY: lastVisibleMaxY)
        lastVisibleMaxY = b.maxY
        updateJump()
        placeGlass()
        if isNearTop(visibleMinY: b.minY), doc.frame.height > b.height + 1 { onNearTop?() }
    }

    @objc private func clipFrameChanged() { layoutDocument() }

    /// 「↓ 最新」：彈出來、縮回去。
    private func updateJump() {
        let show = follow.showsJumpButton || previewAccents
        guard show != jumpShown else { return }
        jumpShown = show
        jumpStrip?.constant = show ? 38 : 0
        guard canAnimate else { Motion.reset(jump); jump.isHidden = !show; return }
        if show {
            Motion.reset(jump)
            jump.isHidden = false
            Motion.popIn(jump, from: 0.7)
        } else {
            Motion.popOut(jump, to: 0.7) { [weak self] in
                guard let self, !self.jumpShown else { return }
                self.jump.isHidden = true
                Motion.reset(self.jump)
            }
        }
    }

    @objc private func jumpTapped() {
        gliding {
            follow.jumpToLatest()
            layoutDocument()
        }
    }

    // MARK: 動態

    private var canAnimate: Bool { !Motion.reduce && window.isVisible && !window.inLiveResize && !window.isMiniaturized }

    /// 對話內容最上緣在視窗裡的高度（視窗座標，往上為正）：排版前後各量一次，差多少就是畫面跳了多少。
    private func anchorY() -> CGFloat { text.convert(NSPoint.zero, to: nil).y }

    /// 排版讓內容位移了（多一則、多一行、附件列出現）：內容已經在新位置，畫面上從舊位置用彈簧滑過來。
    /// 只加一個 CoreAnimation 的位移動畫在整份對話的圖層上：不動捲動位置，所以不影響「跟隨最新／往上捲就暫停」的判斷。
    private func glide(from before: CGFloat) {
        guard canAnimate, let layer = doc.layer else { return }
        let moved = anchorY() - before  // 正的：往上移了
        guard abs(moved) >= 0.5 else { return }
        let start = glideStart(delta: Double(moved), viewport: Double(scroll.contentSize.height))
        let a = Motion.spring("transform.translation.y", from: start, to: 0, stiffness: 300, damping: 30)
        a.isAdditive = true  // 逐字顯示時一行接一行：前一次還沒滑完，新的疊上去
        layer.add(a, forKey: nil)
    }

    private func gliding(_ change: () -> Void) {
        let before = anchorY()
        change()
        glide(from: before)
    }

    /// 新的一則出現：泡泡從自己那一側彈出來，字淡入（遮罩只蓋新的那一段，舊的字不受影響）。
    private func appear(fromCharacter c: Int) {
        guard canAnimate, let lm = text.layoutManager, let storage = text.textStorage, c < storage.length else { return }
        for b in bubbles where b.location >= c {
            if let v = liveGlass[b.location * 2 + (b.right ? 1 : 0)] { Motion.popIn(v, from: 0.9, ax: b.right ? 1 : 0) }
        }
        guard let layer = text.layer else { return }
        let g = lm.glyphIndexForCharacter(at: c)
        let y = lm.lineFragmentRect(forGlyphAt: g, effectiveRange: nil).minY + text.textContainerOrigin.y - 2
        let far: CGFloat = 100_000  // 遮罩開很大：動畫中內容再長高（逐字顯示換行）也不會被切掉
        let old = text.convertToLayer(NSRect(x: -far, y: -far, width: 2 * far, height: far + y))
        let new = text.convertToLayer(NSRect(x: -far, y: y, width: 2 * far, height: far))
        let mask = CALayer(), keep = CALayer(), fresh = CALayer()
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        keep.frame = old; fresh.frame = new
        keep.backgroundColor = NSColor.black.cgColor; fresh.backgroundColor = NSColor.black.cgColor
        mask.sublayers = [keep, fresh]
        layer.mask = mask
        CATransaction.commit()
        fresh.add(Motion.ease("opacity", from: 0, to: 1, 0.24), forKey: "fade")
        fadeMask = mask
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.3) { [weak self] in
            guard let self, self.fadeMask === mask else { return }
            self.text.layer?.mask = nil
            self.fadeMask = nil
        }
    }

    /// 「小妹正在想」的 •••。`layout: false`：緊接著就要 `update`（她的第一個字來了），版面留給那一次排，免得跳兩下。
    func setTyping(_ on: Bool, layout: Bool = true) {
        guard on != typingShown else { return }
        typingShown = on
        let relayout = { [self] in if canAnimate && follow.following { gliding { layoutDocument() } } else { layoutDocument() } }
        if on {
            let st = currentStyle()
            typingName.attributedStringValue = NSAttributedString(string: speakerLabel(.her), attributes: [
                .font: st.bold, .foregroundColor: NSColor.secondaryLabelColor, .shadow: st.shadow])
            typingPane.apply(fill: herFill, dark: isDark)
            relayout()
            Motion.reset(typingPane)
            typingPane.alphaValue = 1; typingName.alphaValue = 1
            typingPane.isHidden = false; typingName.isHidden = false
            typingDots.start()
            if canAnimate {
                Motion.popIn(typingPane, from: 0.6, ax: 0)
                typingName.alphaValue = 0
                Motion.setShown(typingName, true)
            }
        } else {
            let done = { [weak self] in
                guard let self, !self.typingShown else { return }
                self.typingPane.isHidden = true
                self.typingDots.stop()
                Motion.reset(self.typingPane)
            }
            if canAnimate { Motion.popOut(typingPane, to: 0.9, ax: 0, done: done) } else { done() }
            // 接著是她的泡泡時，名字就在同一個位置：直接藏，不閃一下
            if layout { Motion.setShown(typingName, false); relayout() } else { typingName.isHidden = true }
        }
    }

    /// 驗證用：寫進 log 的視窗狀態。
    func stateDescription() -> String {
        let b = scroll.contentView.bounds
        let d = usage.detail
        return "frame=\(window.frame) style=\(window.styleMask.rawValue) level=\(window.level.rawValue) mini=\(window.isMiniaturized) " +
            "visible=\(window.isVisible) key=\(window.isKeyWindow) title=\(window.title) look=\(newLook ? LookStyle.glass.rawValue : LookStyle.classic.rawValue) material=\(bubbleMaterial.rawValue) appearance=\(appearance.rawValue) opacity=\(clampOpacity(opacity)) glass=\(liveGlass.count)/\(bubbles.count) bubbleColor=\(bubbleColor.id) dark=\(isDark) font=\(fontSize) " +
            "fps=\(Motion.maxFPS) following=\(follow.following) jumpShown=\(jumpShown) typing=\(typingShown) meter=\(meterOn) doc=\(Int(doc.frame.height)) clipY=\(Int(b.minY))-\(Int(b.maxY)) " +
            "textY=\(Int(text.frame.minY)) textH=\(Int(text.frame.height)) entries=\(renderedCount) background=\(type(of: background)) " +
            "inputBox=\(inputBox.frame) input=\(input.frame) inputEditable=\(input.isEditable) inputLen=\(typedLength(input.string)) hint=\(inputHint.stringValue) send=\(sendButton.frame) " +
            "topLine=\(readingAnchor().map { "char\($0.character)@\(Int($0.offset))" } ?? "-") " +
            "column=\(Int(column.frame.width)) titleBar=\(Int(titleBar.frame.width)) voiceLabelHidden=\(trailingLabels.first?.isHidden ?? true) " +
            "usage=\(usage.pane.isHidden ? "hidden" : "shown")(wanted=\(usageWanted) popover=\(usage.popoverShown)) usageDetail=[\(d.tokens)|\(d.percent)|\(d.duration)] " +
            "work=\(workShown ? "shown" : "hidden")(setting=\(showsWorkPanel) menu=\(workPanelMenu)) \(work.stateDescription)"
    }
}

final class FlippedView: NSView {
    override var isFlipped: Bool { true }
}

/// 驗證用的假桌面（COUNTER_FAKE_DESKTOP）：彩色漸層＋一個有字的白色視窗＋幾塊色塊，位置跟著視窗大小。
private final class FakeDesktop: NSView {
    override var isFlipped: Bool { true }
    override func draw(_ dirty: NSRect) {
        let w = bounds.width, h = bounds.height
        NSGradient(colors: [NSColor(srgbRed: 0.20, green: 0.16, blue: 0.48, alpha: 1), NSColor(srgbRed: 0.86, green: 0.30, blue: 0.46, alpha: 1),
                            NSColor(srgbRed: 0.98, green: 0.66, blue: 0.28, alpha: 1)])?.draw(in: bounds, angle: -55)
        let card = NSRect(x: w * 0.21, y: h * 0.21, width: w * 0.59, height: h * 0.46)
        NSColor.white.setFill()
        NSBezierPath(roundedRect: card, xRadius: 12, yRadius: 12).fill()
        let attrs: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 17, weight: .semibold), .foregroundColor: NSColor.black]
        for i in 0..<Int(card.height / 34) {
            ("Outgoing audio call · 2 mins 11 sec · Call back" as NSString).draw(at: NSPoint(x: card.minX + 18, y: card.minY + 18 + CGFloat(i) * 34), withAttributes: attrs)
        }
        for (x, y, c) in [(0.06, 0.72, NSColor.systemTeal), (0.42, 0.78, NSColor.systemGreen), (0.78, 0.12, NSColor.systemYellow), (0.06, 0.08, NSColor.systemBlue)] {
            c.setFill()
            NSBezierPath(roundedRect: NSRect(x: w * x, y: h * y, width: 150, height: 110), xRadius: 22, yRadius: 22).fill()
        }
    }
}

/// 系統切換淺色／深色時通知重畫（字的陰影顏色跟著換）。
private final class AppearanceView: NSView {
    var onAppearanceChange: (() -> Void)?
    /// 拖進視窗的圖片／檔案（回傳是否收下）。
    var onDrop: ((NSPasteboard) -> Bool)?
    override func draggingEntered(_ sender: NSDraggingInfo) -> NSDragOperation { onDrop == nil ? [] : .copy }
    override func performDragOperation(_ sender: NSDraggingInfo) -> Bool { onDrop?(sender.draggingPasteboard) ?? false }
    override func viewDidChangeEffectiveAppearance() {
        super.viewDidChangeEffectiveAppearance()
        onAppearanceChange?()
    }
}

extension NSAttributedString.Key {
    /// 這段文字是一個泡泡；值是 Bool：true = 右邊（你）、false = 左邊（小妹）。
    static let bubble = NSAttributedString.Key("CounterBubble")
    /// 沒有泡泡的小字（名字、日期、系統訊息）：後面墊一小塊霧。
    static let pad = NSAttributedString.Key("CounterPad")
}

/// 算出帶 `.bubble` 的每一段文字的泡泡位置：這段所有行的實際文字框聯集，再往外加內距。
/// 視窗在這些位置放玻璃片（GlassPane）。
private final class BubbleLayoutManager: NSLayoutManager {
    static let padX: CGFloat = 11, padY: CGFloat = 7, radius: CGFloat = 18
    struct Bubble { let location: Int; var length = 0; let rect: NSRect; let right: Bool }
    /// 選取跨了好幾個泡泡時由視窗把整個泡泡變色，這裡就不畫逐行的反白。
    var suppressSelectionFill = false

    /// `range` 裡每個泡泡的位置（文字容器座標）。
    func bubbles(in range: NSRange) -> [Bubble] {
        guard let storage = textStorage, let tc = textContainers.first else { return [] }
        var out: [Bubble] = []
        storage.enumerateAttribute(.bubble, in: range) { value, r, _ in
            guard let right = value as? Bool else { return }
            var full = NSRange()  // 整個泡泡（range 可能只切到一半）；不含段尾換行，換行的字框會延伸到行尾
            _ = storage.attribute(.bubble, at: r.location, longestEffectiveRange: &full,
                                  in: storage.mutableString.paragraphRange(for: r))
            let glyphs = glyphRange(forCharacterRange: full, actualCharacterRange: nil)
            var box = NSRect.null
            enumerateLineFragments(forGlyphRange: glyphs) { _, used, _, lineGlyphs, _ in
                let b = self.boundingRect(forGlyphRange: NSIntersectionRange(lineGlyphs, glyphs), in: tc)
                // 行尾的行分隔（U+2028：圖片下面接文字、訊息裡的換行）字框會一路延伸到容器右緣；
                // 這一行真正畫了東西的範圍是 used，所以右緣取兩者較小的：泡泡貼著圖片／文字，不會衝出視窗
                let maxX = max(b.minX, min(b.maxX, used.maxX))
                box = box.union(NSRect(x: b.minX, y: used.minY, width: maxX - b.minX, height: used.height))
            }
            guard !box.isNull else { return }
            out.append(Bubble(location: full.location, length: full.length, rect: box.insetBy(dx: -Self.padX, dy: -Self.padY), right: right))
        }
        return out
    }

    /// `range` 裡帶 `.pad` 的小字，每一行一塊（文字容器座標）：貼著字、左右多 7 點、上下多 2 點。
    func pads(in range: NSRange) -> [Bubble] {
        guard let storage = textStorage, let tc = textContainers.first else { return [] }
        let ns = storage.string as NSString
        var out: [Bubble] = []
        storage.enumerateAttribute(.pad, in: range) { value, r, _ in
            guard value as? Bool == true else { return }
            let glyphs = glyphRange(forCharacterRange: r, actualCharacterRange: nil)
            enumerateLineFragments(forGlyphRange: glyphs) { _, _, _, lineGlyphs, _ in
                var chars = self.characterRange(forGlyphRange: NSIntersectionRange(lineGlyphs, glyphs), actualGlyphRange: nil)
                while chars.length > 0, ns.character(at: NSMaxRange(chars) - 1) == 10 { chars.length -= 1 }  // 行尾的換行不算
                guard chars.length > 0, let font = storage.attribute(.font, at: chars.location, effectiveRange: nil) as? NSFont else { return }
                let g = self.glyphRange(forCharacterRange: chars, actualCharacterRange: nil)
                let b = self.boundingRect(forGlyphRange: g, in: tc)
                let baseline = self.lineFragmentRect(forGlyphAt: g.location, effectiveRange: nil).minY + self.location(forGlyphAt: g.location).y
                let rect = NSRect(x: b.minX - 7, y: baseline - font.ascender - 2, width: b.width + 14, height: font.ascender - font.descender + 4)
                out.append(Bubble(location: chars.location, length: chars.length, rect: rect, right: false))
            }
        }
        return out
    }

    /// 選取的反白（只選一個泡泡裡的一段時）：系統給的是「整行到容器右緣」的大方塊（跨幾則訊息時會蓋住泡泡、名字跟兩邊的留白）。
    /// 改成每一行只蓋選到的字：左右貼著字、上下貼著字高，圓角；留白、行尾換行、段落間距都不塗。
    override func fillBackgroundRectArray(_ rectArray: UnsafePointer<NSRect>, count rectCount: Int,
                                          forCharacterRange charRange: NSRange, color: NSColor) {
        guard !suppressSelectionFill, let storage = textStorage, let tc = textContainers.first, let tv = firstTextView, charRange.length > 0 else { return }
        let o = tv.textContainerOrigin
        let glyphs = glyphRange(forCharacterRange: charRange, actualCharacterRange: nil)
        let ns = storage.string as NSString
        color.setFill()
        enumerateLineFragments(forGlyphRange: glyphs) { line, used, _, lineGlyphs, _ in
            let g = NSIntersectionRange(lineGlyphs, glyphs)
            var chars = self.characterRange(forGlyphRange: g, actualGlyphRange: nil)
            while chars.length > 0, let u = Unicode.Scalar(ns.character(at: NSMaxRange(chars) - 1)),
                  u == "\n" || u == "\u{2028}" { chars.length -= 1 }  // 行尾的換行不算選到的字
            guard chars.length > 0 else { return }
            let b = self.boundingRect(forGlyphRange: self.glyphRange(forCharacterRange: chars, actualCharacterRange: nil), in: tc)
            let minX = b.minX, maxX = min(b.maxX, used.maxX)
            guard maxX > minX else { return }
            // 上下：這一行的基線往上一個字高、往下一個字深（圖片就是圖片的高度）
            let first = self.glyphIndexForCharacter(at: chars.location)
            let baseline = line.minY + self.location(forGlyphAt: first).y
            var up: CGFloat = 0, down: CGFloat = 0
            storage.enumerateAttributes(in: chars) { attrs, _, _ in
                if let att = attrs[.attachment] as? NSTextAttachment { up = max(up, att.bounds.height) }
                else if let f = attrs[.font] as? NSFont { up = max(up, f.ascender); down = max(down, -f.descender) }
            }
            let r = NSRect(x: minX - 1.5, y: baseline - up - 1, width: maxX - minX + 3, height: up + down + 2).offsetBy(dx: o.x, dy: o.y)
            NSBezierPath(roundedRect: r, xRadius: 4, yRadius: 4).fill()
        }
    }
}


/// 輸入框：⌘V 貼的是圖片或檔案時交給附件，其餘照一般貼上。
final class AttachTextView: NSTextView {
    var onPasteAttachments: ((NSPasteboard) -> Bool)?
    override func paste(_ sender: Any?) {
        if onPasteAttachments?(NSPasteboard.general) == true { return }
        super.paste(sender)
    }
}

/// 對話視窗。新風格時，人在別的 App 也維持「在最前面」的外觀：系統玻璃在不是最前面的視窗會自己變成一片厚霧
/// （實測 macOS 26.7：clear 玻璃後面的字完全糊掉），霧度拉到 0 也看不到後面，使用者要的透明玻璃就沒了——
/// 而這個視窗多半就是放在旁邊、人在別的 App 時看的。系統沒有公開的開關（`NSVisualEffectView.state` 那種），
/// 玻璃問的是視窗的這兩個（沒公開的）屬性，所以在這裡回答。哪天系統改了名字，就只是退回系統原本的樣子。
private final class GlassWindow: NSWindow {
    @objc func hasKeyAppearance() -> Bool { GlassPane.usesSystemLook || isKeyWindow }
    @objc func hasMainAppearance() -> Bool { GlassPane.usesSystemLook || isMainWindow }
}
