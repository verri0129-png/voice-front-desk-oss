import AppKit
import CounterCore

/// 小圓環：佔用比例（從 12 點鐘方向順時針）。一般是字的顏色；超過 80% 橘、超過 95% 紅。
final class UsageRing: NSView {
    var fraction: CGFloat = 0 { didSet { if fraction != oldValue { needsDisplay = true } } }
    var level = UsageLevel.normal { didSet { if level != oldValue { needsDisplay = true } } }

    override var intrinsicContentSize: NSSize { NSSize(width: 16, height: 16) }

    override func draw(_ dirty: NSRect) {
        let c = NSPoint(x: bounds.midX, y: bounds.midY), w: CGFloat = 2.6
        let rad = min(bounds.width, bounds.height) / 2 - w / 2 - 0.4
        let track = NSBezierPath()
        track.appendArc(withCenter: c, radius: rad, startAngle: 0, endAngle: 360)
        track.lineWidth = w
        NSColor.labelColor.withAlphaComponent(0.22).setStroke()
        track.stroke()
        guard fraction > 0 else { return }
        let arc = NSBezierPath()
        if fraction >= 0.999 {
            arc.appendArc(withCenter: c, radius: rad, startAngle: 0, endAngle: 360)
        } else {
            arc.appendArc(withCenter: c, radius: rad, startAngle: 90, endAngle: 90 - 360 * fraction, clockwise: true)
        }
        arc.lineWidth = w
        arc.lineCapStyle = .round
        switch level {
        case .normal: NSColor.labelColor.setStroke()
        case .high: NSColor.systemOrange.setStroke()
        case .critical: NSColor.systemRed.setStroke()
        }
        arc.stroke()
    }
}

/// 標題列的 context 用量：一個小玻璃膠囊（圓環＋百分比）。還沒收到數字時是「—」。
/// 點它出現小視窗：已用／上限 token、百分比（估算會註明）、這次啟用連了多久、一句白話說明。
final class UsageChip: NSObject, NSPopoverDelegate {
    let pane: GlassPane
    private let ring = UsageRing()
    private let label = NSTextField(labelWithString: "—")
    private let button = PressButton(title: "", target: nil, action: nil)
    private var usage: ServerMessage.Usage?
    private var receivedAt: Date?    // 這個數字是什麼時候收到的（連了多久＝服務給的秒數＋之後過的時間）
    private var connectedAt: Date?   // 這次啟用第一次連上的時間（還沒有數字時用它算）
    private var popover: NSPopover?
    private var tick: Timer?
    private var closedAt = Date.distantPast  // 點膠囊時 transient 小視窗會先因「點到外面」關掉；剛關的那一下不要又打開
    private let lines = (0..<4).map { _ in NSTextField(wrappingLabelWithString: "") }

    override init() {
        label.font = .monospacedDigitSystemFont(ofSize: 12, weight: .medium)
        label.textColor = .labelColor
        for v in [ring, label] as [NSView] {
            v.setContentHuggingPriority(.required, for: .horizontal)
            v.setContentCompressionResistancePriority(ConversationWindow.titlebarKeep, for: .horizontal)
        }
        let stack = NSStackView(views: [ring, label])
        stack.orientation = .horizontal
        stack.spacing = 5
        stack.alignment = .centerY
        pane = ConversationWindow.capsule(stack, pad: 9)
        super.init()
        button.isBordered = false
        button.pressTarget = pane
        button.target = self
        button.action = #selector(tapped)
        button.toolTip = "小妹這次啟用記得的內容佔了多少（點開看細節）"
        pane.fill(with: button)  // 整個膠囊都能按（透明的按鈕蓋在圓環與數字上面）
        pane.setContentCompressionResistancePriority(ConversationWindow.titlebarKeep, for: .horizontal)
        pane.isHidden = true
        show()
    }

    /// 換成新的數字；畫面上的字有變回傳 true（膠囊寬度可能變了，標題列要重排）。
    @discardableResult
    func set(_ u: ServerMessage.Usage?, receivedAt: Date?, connectedAt: Date?) -> Bool {
        guard u != usage || receivedAt != self.receivedAt || connectedAt != self.connectedAt else { return false }
        usage = u; self.receivedAt = receivedAt; self.connectedAt = connectedAt
        let before = label.stringValue
        show()
        return label.stringValue != before
    }

    private func show() {
        ring.fraction = CGFloat(usage?.fraction ?? 0)
        ring.level = usage?.level ?? .normal
        label.stringValue = usage?.percentText ?? "—"
        button.setAccessibilityLabel("context 用量 " + (usage?.percentText ?? "還沒有數字"))
        fillPopover()
    }

    /// 這次啟用連了幾秒：服務給的秒數加上收到之後過的時間；還沒有數字就從這台第一次連上算起；還沒連上是 nil。
    private var sessionSeconds: Double? {
        if let u = usage, let at = receivedAt { return u.sessionSeconds + max(0, Date().timeIntervalSince(at)) }
        return connectedAt.map { max(0, Date().timeIntervalSince($0)) }
    }

    /// 小視窗裡現在的幾行字（驗證用）。
    var detail: UsageDetail { usageDetail(usage, sessionSeconds: sessionSeconds) }
    var popoverShown: Bool { popover?.isShown == true }

    private func fillPopover() {
        guard popover != nil else { return }
        let d = detail
        for (l, s) in zip(lines, [d.tokens, d.percent, d.duration, d.explanation]) where l.stringValue != s { l.stringValue = s }
    }

    @objc private func tapped() {
        if let p = popover, p.isShown { p.close(); return }
        if Date().timeIntervalSince(closedAt) < 0.3 { return }  // 這一按就是要關：小視窗剛被同一次按下收掉
        guard pane.window != nil, !pane.isHidden else { return }
        let p = NSPopover()
        p.behavior = .transient  // 點別的地方就收起來
        p.delegate = self
        p.appearance = pane.window?.effectiveAppearance  // 跟視窗同一個淺／深色（檢視 → 外觀）
        let width: CGFloat = 250
        lines[0].font = .monospacedDigitSystemFont(ofSize: 13, weight: .semibold)
        lines[1].font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
        lines[2].font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
        lines[3].font = .systemFont(ofSize: 11)
        for (i, l) in lines.enumerated() {
            l.textColor = i == 0 ? .labelColor : .secondaryLabelColor
            l.isSelectable = false
            l.preferredMaxLayoutWidth = width
        }
        let stack = NSStackView(views: lines)
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 4
        stack.setCustomSpacing(8, after: lines[2])
        stack.edgeInsets = NSEdgeInsets(top: 12, left: 14, bottom: 12, right: 14)
        stack.translatesAutoresizingMaskIntoConstraints = false
        // 維持系統 popover 的透明玻璃，不墊霧化：的（後面的字透上來沒關係，透明度用拉桿自己調）
        let box = NSView()
        box.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: box.leadingAnchor), stack.trailingAnchor.constraint(equalTo: box.trailingAnchor),
            stack.topAnchor.constraint(equalTo: box.topAnchor), stack.bottomAnchor.constraint(equalTo: box.bottomAnchor),
            stack.widthAnchor.constraint(equalToConstant: width + 28),
        ])
        let vc = NSViewController()
        vc.view = box
        p.contentViewController = vc
        popover = p
        fillPopover()
        p.show(relativeTo: pane.bounds, of: pane, preferredEdge: .maxY)  // 膠囊的座標從左上角算：maxY 是下緣
        // 開著的時候「連了多久」每秒更新
        tick = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in self?.fillPopover() }
        tick?.tolerance = 0.2
    }

    /// 膠囊要藏起來了（停用、視窗太窄）：小視窗一起收。
    func closePopover() { popover?.close() }

    func popoverDidClose(_ n: Notification) {
        tick?.invalidate(); tick = nil
        popover = nil
        closedAt = Date()
    }
}
