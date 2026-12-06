import AppKit
import CounterCore

/// 讀 主機 的工作清單（`GET /work`）。唯讀 HTTP、跟 WebSocket 分開，所以沒啟用也能看；
/// 網址與金鑰跟連線設定同一組、不寫磁碟快取（跟 `History` 同一個做法）。
/// 輪詢：開著的時候平常每 5 秒一次（這台沒有這條路時每分鐘一次）；一次只有一個請求在路上。
final class WorkFeed {
    private(set) var board = WorkBoard()
    /// 收到一次結果（成功或失敗）。
    var onChange: (() -> Void)?
    private var polling = false
    private var timer: Timer?
    private var inFlight = false
    private var gen = 0            // 換連線設定時加一：之前送出、還在路上的請求回來就丟掉
    private var lastKind = ""      // 上一次結果的種類（log 只在種類變了才寫一行）

    private static let session: URLSession = {
        let c = URLSessionConfiguration.ephemeral
        c.urlCache = nil
        return URLSession(configuration: c)
    }()

    /// 開始／停止輪詢。開始時立刻抓一次。
    func setPolling(_ on: Bool) {
        guard on != polling else { return }
        polling = on
        timer?.invalidate(); timer = nil
        if on { fetch() }
    }

    /// 現在就再抓一次（剛啟用）。沒在輪詢（工作欄沒開）就不抓；已經有請求在路上就等它。
    func refreshNow() {
        guard polling else { return }
        timer?.invalidate(); timer = nil
        fetch()
    }

    /// 換了連線設定：那台的清單不留，在路上的請求作廢，重新抓。
    func reset() {
        gen += 1
        inFlight = false
        timer?.invalidate(); timer = nil
        board.reset()
        lastKind = ""
        onChange?()
        if polling { fetch() }
    }

    private func fetch() {
        guard !inFlight else { return }
        let mine = gen
        guard let url = workURL(from: Settings.serverURL) else { finish(.failed("連線設定的網址不是 ws:// 或 wss://"), mine); return }
        inFlight = true
        var r = URLRequest(url: url, timeoutInterval: 8)
        r.cachePolicy = .reloadIgnoringLocalAndRemoteCacheData
        Settings.authorize(&r)
        Self.session.dataTask(with: r) { [weak self] data, resp, err in
            let result = workFetch(status: err == nil ? (resp as? HTTPURLResponse)?.statusCode : nil, data: data)
            DispatchQueue.main.async { self?.finish(result, mine) }
        }.resume()
    }

    private func finish(_ r: WorkFetch, _ mine: Int) {
        guard mine == gen else { return }
        inFlight = false
        board.apply(r, at: Date().timeIntervalSince1970)
        let kind: String
        switch r {
        case .ok(let s): kind = "ok sessions=\(s.sessions.count) sessions_ok=\(s.sessionsOK) github=\(s.github.map { $0.ok ? "ok" : "failed" } ?? "none")"
        case .unavailable: kind = "unavailable (404)"
        case .failed(let why): kind = "failed: \(why)"
        }
        if kind != lastKind { lastKind = kind; logLine("work: \(kind)") }  // 只寫數量與狀態，不寫工作的名字
        onChange?()
        guard polling else { return }
        let t = Timer.scheduledTimer(withTimeInterval: workPollDelay(after: r), repeats: false) { [weak self] _ in self?.fetch() }
        t.tolerance = 0.5
        timer = t
    }
}

/// 右邊的「工作」欄：一整片玻璃，裡面是分段的清單（對話照資料夾排、GitHub）。
/// 每列＝狀態圖示＋名字（右邊可能有清理標籤）＋一行灰色說明；點分段標題展開／收合；內容超過高度可以捲。
/// 有網址的列可以點：對話在 Claude App 打開（可封存的開網頁版），PR／issue 開 github.com。
/// 右鍵：問小妹（把這一列放進輸入框）、複製、打開。
/// 左緣可以拖，調整欄寬。
final class WorkPanel: NSObject {
    let pane = GlassPane(cornerRadius: 22, sheet: true)
    let feed = WorkFeed()
    private let title = NSTextField(labelWithString: "工作")
    private let refresh = NSButton()
    private let grip = WorkGripView()
    /// 右鍵「問小妹」：把這段字放進輸入框。
    var onAsk: ((String) -> Void)?
    /// 點一下 can_send 的對話列：接通它（不經模型）。
    var onConnect: ((WorkRow) -> Void)?
    /// 拖左緣：想要的新寬度（由視窗限制範圍、存起來、再叫 `setWidth`）。
    var onResize: ((CGFloat) -> Void)?
    private let scroll = NSScrollView()
    private let list = FlippedView()
    private let message = NSTextField(wrappingLabelWithString: "")
    private let footnote = NSTextField(labelWithString: "")
    private var footHeight: NSLayoutConstraint!
    private var collapsed = workCollapsedByDefault
    private var headers: [WorkSectionID: WorkHeaderView] = [:]
    private var groupHeads: [String: WorkHeaderView] = [:]
    private var groupFlipped: Set<String> = []  // 使用者按過、跟預設相反的專案組
    private var notes: [WorkSectionID: NSTextField] = [:]
    private var rows: [String: WorkRowView] = [:]
    private var live = false  // 看得到這一欄：走路的小人才動

    /// 畫面上是哪一份（沒變就不重排）。
    private struct Drawn: Equatable {
        let sections: [WorkSection]; let message: String?; let footnote: String?; let collapsed: Set<WorkSectionID>; let flipped: Set<String>
    }
    private var drawn: Drawn?

    private var width = CGFloat(workPanelWidth), dragStartWidth = CGFloat(workPanelWidth)
    private static let rowHeight: CGFloat = 40, headHeight: CGFloat = 22, groupHeight: CGFloat = 24, side: CGFloat = 16
    private static let clock: DateFormatter = { let f = DateFormatter(); f.dateFormat = "HH:mm"; return f }()

    override init() {
        super.init()
        let body = FlippedView()
        pane.fill(with: body)
        title.font = .systemFont(ofSize: 15, weight: .bold)
        title.textColor = .labelColor
        scroll.hasVerticalScroller = true
        scroll.autohidesScrollers = true
        scroll.scrollerStyle = .overlay  // 捲軸浮在內容上：不佔寬度，玻璃上也不會多一條底色
        scroll.drawsBackground = false
        scroll.contentView.drawsBackground = false
        scroll.borderType = .noBorder
        list.frame = NSRect(x: 0, y: 0, width: width, height: 10)  // 寬度固定：不跟著捲動區縮放（面板還沒排版時捲動區是 0 寬）
        scroll.documentView = list
        message.font = .systemFont(ofSize: 12)
        message.textColor = .secondaryLabelColor
        message.isSelectable = false
        list.addSubview(message)
        footnote.font = .systemFont(ofSize: 10.5)
        footnote.textColor = .secondaryLabelColor
        footnote.lineBreakMode = .byTruncatingTail
        refresh.image = NSImage(systemSymbolName: "arrow.clockwise", accessibilityDescription: "更新")?
            .withSymbolConfiguration(.init(pointSize: 12, weight: .semibold))
        refresh.isBordered = false
        refresh.contentTintColor = .secondaryLabelColor
        refresh.toolTip = "現在更新工作清單"
        refresh.target = self
        refresh.action = #selector(refreshClicked)
        grip.onStart = { [weak self] in guard let self else { return }; self.dragStartWidth = self.width }
        grip.onDrag = { [weak self] dx in guard let self else { return }; self.onResize?(self.dragStartWidth - dx) }
        for v in [title, refresh, scroll, footnote, grip] as [NSView] { v.translatesAutoresizingMaskIntoConstraints = false; body.addSubview(v) }
        footHeight = footnote.heightAnchor.constraint(equalToConstant: 0)
        NSLayoutConstraint.activate([
            title.leadingAnchor.constraint(equalTo: body.leadingAnchor, constant: Self.side),
            title.topAnchor.constraint(equalTo: body.topAnchor, constant: 16),
            refresh.centerYAnchor.constraint(equalTo: title.centerYAnchor),
            refresh.trailingAnchor.constraint(equalTo: body.trailingAnchor, constant: -14),
            refresh.widthAnchor.constraint(equalToConstant: 22),
            refresh.heightAnchor.constraint(equalToConstant: 22),
            grip.leadingAnchor.constraint(equalTo: body.leadingAnchor),
            grip.topAnchor.constraint(equalTo: body.topAnchor),
            grip.bottomAnchor.constraint(equalTo: body.bottomAnchor),
            grip.widthAnchor.constraint(equalToConstant: 6),
            scroll.topAnchor.constraint(equalTo: body.topAnchor, constant: 46),
            scroll.leadingAnchor.constraint(equalTo: body.leadingAnchor),
            scroll.trailingAnchor.constraint(equalTo: body.trailingAnchor),
            scroll.bottomAnchor.constraint(equalTo: footnote.topAnchor, constant: -2),
            footnote.leadingAnchor.constraint(equalTo: body.leadingAnchor, constant: Self.side),
            footnote.trailingAnchor.constraint(equalTo: body.trailingAnchor, constant: -12),
            footnote.bottomAnchor.constraint(equalTo: body.bottomAnchor, constant: -10),
            footHeight,
        ])
        pane.setAccessibilityElement(true)
        pane.setAccessibilityRole(.group)
        pane.setAccessibilityLabel("工作")
        feed.onChange = { [weak self] in self?.render() }
        scroll.contentView.postsBoundsChangedNotifications = true
        NotificationCenter.default.addObserver(forName: NSView.boundsDidChangeNotification, object: scroll.contentView, queue: .main) { [weak self] _ in
            self?.syncFigures()  // 捲出畫面的小人不走
        }
        // 系統的「減少動態效果」改了：小人馬上停／開始走
        NSWorkspace.shared.notificationCenter.addObserver(forName: NSWorkspace.accessibilityDisplayOptionsDidChangeNotification, object: nil, queue: .main) { [weak self] _ in
            self?.rows.values.forEach { $0.figure?.refresh() }
        }
        render()
    }

    /// `polling`：這一欄在畫面上、視窗沒有最小化 → 輪詢。`live`：而且真的看得到（沒被完全蓋住）→ 小人才走。
    func set(polling: Bool, live: Bool) {
        feed.setPolling(polling)
        guard live != self.live else { return }
        self.live = live
        syncFigures()
    }

    private func syncFigures() {
        let visible = scroll.contentView.bounds
        for r in rows.values { r.figure?.paused = !(live && r.frame.intersects(visible)) }
    }

    /// 欄寬改了：清單照新寬度重排。
    func setWidth(_ w: CGFloat) {
        guard abs(w - width) > 0.5 else { return }
        width = w
        drawn = nil
        render()
    }

    @objc private func refreshClicked() {
        logLine("work: refresh clicked")
        feed.refreshNow()
    }

    private func toggle(_ id: WorkSectionID) {
        if collapsed.contains(id) { collapsed.remove(id) } else { collapsed.insert(id) }
        render()
    }

    private func toggleGroup(_ key: String) {
        if groupFlipped.contains(key) { groupFlipped.remove(key) } else { groupFlipped.insert(key) }
        render()
    }

    private func groupFolded(_ g: WorkFolderGroup) -> Bool { g.foldedByDefault != groupFlipped.contains(g.key) }

    /// 照最新的清單重排。同一列（同一個 key）沿用原本的畫面元件：走路的小人不會每 5 秒重頭走一次。
    private func render() {
        let board = feed.board
        let state = Drawn(sections: board.sections, message: board.message,
                          footnote: board.footnote { Self.clock.string(from: Date(timeIntervalSince1970: $0)) }, collapsed: collapsed,
                          flipped: groupFlipped)
        guard state != drawn else { return }
        drawn = state
        let w = width
        var y: CGFloat = 0
        var keepRows: Set<String> = [], keepHeads: Set<WorkSectionID> = [], keepNotes: Set<WorkSectionID> = [], keepGroups: Set<String> = []
        for s in state.sections {
            let folded = collapsed.contains(s.id)
            let head = headers[s.id] ?? {
                let h = WorkHeaderView()
                h.onToggle = { [weak self] in self?.toggle(s.id) }
                headers[s.id] = h
                list.addSubview(h)
                return h
            }()
            head.show(heading: s.heading, collapsed: folded)
            head.frame = NSRect(x: 0, y: y, width: w, height: Self.headHeight)
            keepHeads.insert(s.id)
            y += Self.headHeight
            guard !folded else { continue }
            if let note = s.note {
                let l = notes[s.id] ?? {
                    let l = NSTextField(labelWithString: "")
                    l.font = .systemFont(ofSize: 11)
                    l.textColor = .secondaryLabelColor
                    l.lineBreakMode = .byTruncatingTail
                    notes[s.id] = l
                    list.addSubview(l)
                    return l
                }()
                l.stringValue = note
                l.toolTip = note
                l.frame = NSRect(x: Self.side, y: y, width: w - 2 * Self.side, height: 15)
                keepNotes.insert(s.id)
                y += Self.headHeight
            }
            func draw(_ r: WorkRow, indent: CGFloat) {
                let v = rows[r.key] ?? {
                    let v = WorkRowView(frame: NSRect(x: 0, y: 0, width: w, height: Self.rowHeight))
                    v.onAsk = { [weak self] row in self?.onAsk?(row.ask) }
                    v.onConnect = { [weak self] row in self?.onConnect?(row) }
                    rows[r.key] = v
                    list.addSubview(v)
                    return v
                }()
                v.show(r)
                v.frame = NSRect(x: indent, y: y, width: w - indent, height: Self.rowHeight)
                keepRows.insert(r.key)
                y += Self.rowHeight
            }
            for e in s.entries {
                switch e {
                case .row(let r): draw(r, indent: 0)
                case .group(let g):
                    let folded = groupFolded(g)
                    let head = groupHeads[g.key] ?? {
                        let h = WorkHeaderView(indent: 24, symbol: "folder")
                        h.onToggle = { [weak self] in self?.toggleGroup(g.key) }
                        groupHeads[g.key] = h
                        list.addSubview(h)
                        return h
                    }()
                    head.show(heading: g.heading, collapsed: folded)
                    head.frame = NSRect(x: 0, y: y, width: w, height: Self.groupHeight)
                    keepGroups.insert(g.key)
                    y += Self.groupHeight
                    if !folded { for r in g.rows { draw(r, indent: 10) } }
                }
            }
        }
        for (k, v) in groupHeads where !keepGroups.contains(k) { v.removeFromSuperview(); groupHeads[k] = nil }
        for (k, v) in rows where !keepRows.contains(k) { v.removeFromSuperview(); rows[k] = nil }
        for (k, v) in headers where !keepHeads.contains(k) { v.removeFromSuperview(); headers[k] = nil }
        for (k, v) in notes where !keepNotes.contains(k) { v.removeFromSuperview(); notes[k] = nil }
        message.isHidden = state.message == nil
        if let m = state.message {
            message.stringValue = m
            message.preferredMaxLayoutWidth = w - 2 * Self.side
            let h = ceil(message.sizeThatFits(NSSize(width: w - 2 * Self.side, height: 400)).height)
            message.frame = NSRect(x: Self.side, y: 2, width: w - 2 * Self.side, height: h)
            y = h + 2
        }
        footnote.stringValue = state.footnote ?? ""
        footnote.toolTip = state.footnote
        footnote.isHidden = state.footnote == nil
        footHeight.constant = state.footnote == nil ? 0 : 14
        list.setFrameSize(NSSize(width: w, height: y + 6))
        syncFigures()
    }

    /// 驗證用：寫進 log 的狀態（只有數量，不寫名字）。
    var stateDescription: String {
        let b = feed.board
        let walkers = rows.values.compactMap(\.figure)
        return "sections=[\(b.sections.map { "\($0.id.rawValue):\($0.rows.count)\(collapsed.contains($0.id) ? "(收合)" : "")" }.joined(separator: ","))] " +
            "rowViews=\(rows.count) walking=\(walkers.filter(\.isWalking).count)/\(walkers.count) live=\(live) " +
            "message=\(b.message ?? "-") footnote=\(drawn?.footnote ?? "-") listH=\(Int(list.frame.height)) viewH=\(Int(scroll.contentSize.height))"
    }
}

/// 分段標題（「在跑  2」）：整條都能按，按了展開／收合；右邊一個小箭頭表示現在是哪一種。
private final class WorkHeaderView: NSView {
    private let label = NSTextField(labelWithString: "")
    private let chevron = NSImageView()
    private let icon = NSImageView()
    private let indent: CGFloat
    private var folded = false
    var onToggle: (() -> Void)?

    override var isFlipped: Bool { true }

    /// 分段標題用預設值；專案組標題縮排並在前面放資料夾圖示。
    init(indent: CGFloat = 16, symbol: String? = nil) {
        self.indent = indent
        super.init(frame: .zero)
        label.font = .systemFont(ofSize: 11, weight: symbol == nil ? .semibold : .medium)
        label.textColor = .secondaryLabelColor
        label.lineBreakMode = .byTruncatingMiddle
        if let symbol {
            icon.image = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)?.withSymbolConfiguration(.init(pointSize: 10, weight: .regular))
            icon.contentTintColor = .tertiaryLabelColor
            addSubview(icon)
        }
        chevron.contentTintColor = .tertiaryLabelColor
        chevron.imageScaling = .scaleNone
        addSubview(label)
        addSubview(chevron)
        setAccessibilityElement(true)
        setAccessibilityRole(.button)
    }
    required init?(coder: NSCoder) { fatalError() }

    func show(heading: String, collapsed: Bool) {
        folded = collapsed
        if label.stringValue != heading { label.stringValue = heading; needsLayout = true }
        chevron.image = NSImage(systemSymbolName: collapsed ? "chevron.right" : "chevron.down", accessibilityDescription: nil)?
            .withSymbolConfiguration(.init(pointSize: 8, weight: .bold))
        setAccessibilityLabel(heading.replacingOccurrences(of: "  ", with: " ") + (collapsed ? "，已收合" : "，已展開"))
    }

    override func layout() {
        super.layout()
        label.sizeToFit()
        let x = icon.image == nil ? indent : indent + 16
        icon.frame = NSRect(x: indent, y: 1, width: 14, height: 13)
        label.frame = NSRect(x: x, y: icon.image == nil ? 0 : 2, width: min(label.frame.width, bounds.width - x - 30), height: label.frame.height)
        chevron.frame = NSRect(x: bounds.width - 16 - 10, y: icon.image == nil ? 1 : 3, width: 10, height: 12)
    }

    override func hitTest(_ point: NSPoint) -> NSView? { super.hitTest(point) == nil ? nil : self }  // 按到字或箭頭也算按這一條
    override func mouseDown(with event: NSEvent) {}
    override func mouseUp(with event: NSEvent) {
        if bounds.contains(convert(event.locationInWindow, from: nil)) { onToggle?() }
    }
    override func accessibilityPerformPress() -> Bool { onToggle?(); return true }
}

/// 左緣的拖拉條：游標變左右箭頭，拖動回報水平位移（往左是負）。
private final class WorkGripView: NSView {
    var onStart: (() -> Void)?
    var onDrag: ((CGFloat) -> Void)?
    private var startX: CGFloat = 0
    override func resetCursorRects() { addCursorRect(bounds, cursor: .resizeLeftRight) }
    override func mouseDown(with event: NSEvent) { startX = event.locationInWindow.x; onStart?() }
    // 從按下那點算總位移（視窗座標，面板變寬時視窗不動）：撞到上下限再拉回來，邊緣仍跟著滑鼠
    override func mouseDragged(with event: NSEvent) { onDrag?(event.locationInWindow.x - startX) }
    override func mouseUp(with event: NSEvent) { logLine("work: panel width dragged") }
}

/// 一列：狀態圖示＋名字（一行、過長截尾）＋清理標籤＋一行灰色說明。有網址就能點（對話開 Claude App）。
/// 右鍵：問小妹、複製、打開。
private final class WorkRowView: NSView {
    var onAsk: ((WorkRow) -> Void)?
    var onConnect: ((WorkRow) -> Void)?
    private var row: WorkRow?
    private let name = NSTextField(labelWithString: ""), detail = NSTextField(labelWithString: "")
    private let badge = NSTextField(labelWithString: "")
    private var icon: NSView?
    private var kind: WorkKind?
    private var url: URL?
    private var pressed = false { didSet { layer?.backgroundColor = pressed ? NSColor.labelColor.withAlphaComponent(0.08).cgColor : nil } }

    override var isFlipped: Bool { true }

    override init(frame: NSRect) {
        super.init(frame: frame)
        name.font = .systemFont(ofSize: 13, weight: .medium)
        name.textColor = .labelColor
        detail.font = .systemFont(ofSize: 11)
        detail.textColor = .secondaryLabelColor
        for (l, y, h) in [(name, 0, 17), (detail, 17, 15)] as [(NSTextField, CGFloat, CGFloat)] {
            l.lineBreakMode = .byTruncatingTail
            l.frame = NSRect(x: 34, y: y, width: frame.width - 34 - 16, height: h)
            l.autoresizingMask = [.width]
            addSubview(l)
        }
        badge.font = .systemFont(ofSize: 10, weight: .semibold)
        badge.alignment = .center
        badge.wantsLayer = true
        badge.layer?.cornerRadius = 4
        badge.isHidden = true
        addSubview(badge)
        wantsLayer = true
        layer?.cornerRadius = 8
    }
    required init?(coder: NSCoder) { fatalError() }

    /// 走路的小人（在跑的列才有）。
    var figure: WalkingFigureView? { icon as? WalkingFigureView }

    func show(_ r: WorkRow) {
        row = r
        if kind != r.kind {  // 狀態換了才換圖示
            icon?.removeFromSuperview()
            let v = statusIconView(Self.status(r.kind), size: 18)
            v.setFrameOrigin(NSPoint(x: 10, y: 1))
            addSubview(v)
            icon = v
            kind = r.kind
        }
        let shown = r.labelPrefix.isEmpty ? r.name : r.labelPrefix + "  " + r.name
        if name.stringValue != shown {  // 名字前的小字：編號、Claude／Orca、「只能念」（通訊錄）
            let s = NSMutableAttributedString(string: shown, attributes: [.font: name.font as Any, .foregroundColor: NSColor.labelColor])
            if !r.labelPrefix.isEmpty {
                s.addAttributes([.font: NSFont.systemFont(ofSize: 10.5, weight: .medium),
                                 .foregroundColor: r.canSend ? NSColor.secondaryLabelColor : NSColor.systemOrange],
                                range: NSRange(location: 0, length: (r.labelPrefix as NSString).length))
            }
            name.attributedStringValue = s
        }
        if detail.stringValue != r.detail { detail.stringValue = r.detail }
        if badge.stringValue != r.tag || badge.isHidden != r.tag.isEmpty {
            badge.stringValue = r.tag
            badge.isHidden = r.tag.isEmpty
            let c: NSColor = r.tag == "重複" ? .systemOrange : r.tag == "可關掉" ? .systemGray : .systemGreen
            badge.textColor = c
            badge.layer?.backgroundColor = c.withAlphaComponent(0.16).cgColor
            needsLayout = true
        }
        if url != r.openURL { url = r.openURL; window?.invalidateCursorRects(for: self) }
        var tip = r.detail.isEmpty ? r.name : r.name + "\n" + r.detail  // 截尾的字，滑鼠停一下看得到全文
        if !r.labelPrefix.isEmpty { tip = r.labelPrefix + "・" + tip }
        if connectable { tip += "\n（點一下接通）" } else if r.url != nil { tip += "\n（點一下打開）" }
        tip += "\n（右鍵：複製）"
        toolTip = tip
        setAccessibilityElement(true)
        setAccessibilityRole(.button)
        setAccessibilityLabel([r.labelPrefix, r.name, r.tag, r.detail].filter { !$0.isEmpty }.joined(separator: "，"))
    }

    override func layout() {
        super.layout()
        let right: CGFloat = 16
        if badge.isHidden {
            name.frame.size.width = bounds.width - 34 - right
        } else {
            let w = ceil(badge.attributedStringValue.size().width) + 10
            badge.frame = NSRect(x: bounds.width - right - w, y: 1, width: w, height: 15)
            name.frame.size.width = badge.frame.minX - 6 - 34
        }
    }

    // 按到字也算按這一列（右鍵選單每一列都有；左鍵只有有網址的才打開）
    override func hitTest(_ point: NSPoint) -> NSView? { super.hitTest(point) == nil ? nil : self }

    override func menu(for event: NSEvent) -> NSMenu? {
        guard row != nil else { return nil }
        let m = NSMenu()
        m.autoenablesItems = false
        m.addItem(withTitle: "問小妹…", action: #selector(askClicked), keyEquivalent: "").target = self
        m.addItem(withTitle: "複製", action: #selector(copyClicked), keyEquivalent: "").target = self
        if connectable { m.addItem(withTitle: "接通", action: #selector(connectClicked), keyEquivalent: "").target = self }
        if url != nil { m.addItem(withTitle: "打開", action: #selector(openClicked), keyEquivalent: "").target = self }
        return m
    }
    @objc private func askClicked() { if let row { onAsk?(row) } }
    @objc private func connectClicked() { if connectable, let row { onConnect?(row) } }
    @objc private func openClicked() { openLink() }
    @objc private func copyClicked() {
        guard let row else { return }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(row.copyText, forType: .string)
    }
    /// 只有真的對話列（有 id）且 can_send 為真才接通；GitHub 列與舊伺服器沒 id 的列照舊打開網址。
    private var connectable: Bool { (row?.canSend ?? false) && !(row?.sessionID.isEmpty ?? true) }
    override func resetCursorRects() { if connectable || url != nil { addCursorRect(bounds, cursor: .pointingHand) } }
    private var actionable: Bool { connectable || url != nil }
    override func mouseDown(with event: NSEvent) { if actionable { pressed = true } else { super.mouseDown(with: event) } }
    override func mouseDragged(with event: NSEvent) {
        if actionable { pressed = bounds.contains(convert(event.locationInWindow, from: nil)) } else { super.mouseDragged(with: event) }
    }
    override func mouseUp(with event: NSEvent) {
        guard actionable else { super.mouseUp(with: event); return }
        let inside = pressed && bounds.contains(convert(event.locationInWindow, from: nil))
        pressed = false
        guard inside else { return }
        if connectable, let row { onConnect?(row) } else { openLink() }
    }
    override func accessibilityPerformPress() -> Bool {
        if connectable, let row { onConnect?(row); return true }
        return openLink()
    }

    @discardableResult private func openLink() -> Bool {
        guard let url else { return false }
        logLine("work: open row link host=\(url.host ?? "-")")  // 只寫主機，不寫對話或 PR 的網址
        return NSWorkspace.shared.open(url)
    }

    private static func status(_ k: WorkKind) -> WorkStatus {
        switch k {
        case .running: return .running
        case .waiting: return .waiting
        case .done: return .done
        case .idle: return .idle
        case .githubProblem: return .githubProblem
        case .githubOpen: return .githubOpen
        }
    }
}
