import AppKit
import QuartzCore
import CounterCore

/// 整個 App 的動態：出現／消失、按下回饋、滑動。全部是 CoreAnimation（在繪圖伺服器跑，不佔主執行緒，逐字顯示不會被拖慢）。
/// 系統開了「減少動態效果」就一律不動（直接到位）。
enum Motion {
    static var reduce: Bool { forceReduce || NSWorkspace.shared.accessibilityDisplayShouldReduceMotion }
    /// 驗證用（只在 COUNTER_TEST_HOOKS=1 時）：COUNTER_REDUCE_MOTION=1 當作系統開了「減少動態效果」（不用去改系統設定）。
    private static let forceReduce: Bool = {
        let env = ProcessInfo.processInfo.environment
        return env["COUNTER_TEST_HOOKS"] == "1" && env["COUNTER_REDUCE_MOTION"] == "1"
    }()

    /// 視窗所在螢幕的最高更新率（視窗換螢幕、螢幕換模式時由對話視窗更新；不寫死：遠端機 是 100、主機 是 240）。
    static var maxFPS: Float = Float(NSScreen.main?.maximumFramesPerSecond ?? 0)
    /// 動畫與逐格更新要的更新率：跑滿螢幕的最高更新率。動畫長度都用秒算，所以哪台螢幕上都一樣久。
    static var frameRate: CAFrameRateRange {
        let r = frameRateRange(screenMaxFPS: Double(maxFPS))
        return CAFrameRateRange(minimum: Float(r.minimum), maximum: Float(r.maximum), preferred: Float(r.preferred))
    }

    static func spring(_ keyPath: String, from: Any?, to: Any?, stiffness: CGFloat = 320, damping: CGFloat = 24) -> CASpringAnimation {
        let a = CASpringAnimation(keyPath: keyPath)
        a.fromValue = from
        a.toValue = to
        a.stiffness = stiffness
        a.damping = damping
        a.duration = a.settlingDuration
        a.preferredFrameRateRange = frameRate
        return a
    }

    static func ease(_ keyPath: String, from: Any?, to: Any?, _ duration: CFTimeInterval) -> CABasicAnimation {
        let a = CABasicAnimation(keyPath: keyPath)
        a.fromValue = from
        a.toValue = to
        a.duration = duration
        a.timingFunction = CAMediaTimingFunction(name: .easeOut)
        a.preferredFrameRateRange = frameRate
        return a
    }

    /// 以圖層裡的某一點為中心縮放（ax／ay：0…1，0.5 是正中間）。
    static func scale(_ s: CGFloat, of layer: CALayer, ax: CGFloat = 0.5, ay: CGFloat = 0.5) -> CATransform3D {
        let cx = (ax - layer.anchorPoint.x) * layer.bounds.width, cy = (ay - layer.anchorPoint.y) * layer.bounds.height
        return CATransform3DTranslate(CATransform3DScale(CATransform3DMakeTranslation(cx, cy, 0), s, s, 1), -cx, -cy, 0)
    }

    /// 出現：淡入＋從小一點彈到原本大小。`ax`：從哪一側長出來（右邊的泡泡是 1）。
    static func popIn(_ v: NSView, from s: CGFloat = 0.86, ax: CGFloat = 0.5, delay: CFTimeInterval = 0) {
        guard !reduce, let l = v.layer else { return }
        let t = spring("transform", from: scale(s, of: l, ax: ax), to: CATransform3DIdentity, stiffness: 340, damping: 22)
        let o = ease("opacity", from: 0, to: l.opacity, 0.18)
        for a in [t, o] as [CABasicAnimation] {
            a.beginTime = CACurrentMediaTime() + delay
            a.fillMode = .backwards  // 還沒輪到它之前維持起始的樣子
        }
        l.add(t, forKey: "pop")
        l.add(o, forKey: "popFade")
    }

    /// 消失：淡出＋縮小，結束後呼叫 `done`（在那裡真的拿掉）。
    static func popOut(_ v: NSView, to s: CGFloat = 0.8, ax: CGFloat = 0.5, done: @escaping () -> Void) {
        guard !reduce, let l = v.layer else { done(); return }
        CATransaction.begin()
        CATransaction.setCompletionBlock(done)
        let t = ease("transform", from: (l.presentation() ?? l).transform, to: scale(s, of: l, ax: ax), 0.16)
        let o = ease("opacity", from: (l.presentation() ?? l).opacity, to: 0, 0.16)
        for a in [t, o] { a.fillMode = .forwards; a.isRemovedOnCompletion = false }
        l.add(t, forKey: "pop")
        l.add(o, forKey: "popFade")
        CATransaction.commit()
    }

    /// 取消 popOut 留在圖層上的結束狀態（同一片玻璃要再拿來用）。
    static func reset(_ v: NSView) {
        v.layer?.removeAnimation(forKey: "pop")
        v.layer?.removeAnimation(forKey: "popFade")
    }

    /// 按下去縮一點、放開彈回來。
    static func press(_ v: NSView, down: Bool) {
        guard !reduce, let l = v.layer else { return }
        let now = (l.presentation() ?? l).transform
        let a = down ? spring("transform", from: now, to: scale(0.9, of: l), stiffness: 700, damping: 34)
                     : spring("transform", from: now, to: CATransform3DIdentity, stiffness: 420, damping: 15)
        if down { a.fillMode = .forwards; a.isRemovedOnCompletion = false }
        l.add(a, forKey: "press")
    }

    /// 不是用滑鼠按的（Enter 送出、輔助使用）：一下「按－放」。
    static func tap(_ v: NSView) {
        guard !reduce, let l = v.layer else { return }
        let a = CAKeyframeAnimation(keyPath: "transform")
        a.values = [CATransform3DIdentity, scale(0.86, of: l), scale(1.05, of: l), CATransform3DIdentity]
        a.keyTimes = [0, 0.3, 0.7, 1]
        a.timingFunctions = [CAMediaTimingFunction(name: .easeOut), CAMediaTimingFunction(name: .easeInEaseOut), CAMediaTimingFunction(name: .easeOut)]
        a.duration = 0.34
        a.preferredFrameRateRange = frameRate
        l.add(a, forKey: "press")
    }

    /// 文字換了：舊字淡出、新字淡入。
    static func crossfade(_ v: NSView, _ duration: CFTimeInterval = 0.22) {
        guard !reduce, let l = v.layer else { return }
        let t = CATransition()
        t.type = .fade
        t.duration = duration
        t.preferredFrameRateRange = frameRate
        l.add(t, forKey: "crossfade")
    }

    /// 淡入／淡出顯示或隱藏（淡出完才真的 isHidden；中途又要顯示就不藏）。
    static func setShown(_ v: NSView, _ shown: Bool, duration: TimeInterval = 0.16) {
        if reduce || v.window == nil {
            v.alphaValue = 1
            v.isHidden = !shown
            return
        }
        if shown {
            if v.isHidden { v.alphaValue = 0; v.isHidden = false }
            NSAnimationContext.runAnimationGroup { ctx in ctx.duration = duration; v.animator().alphaValue = 1 }
        } else {
            guard !v.isHidden else { return }
            NSAnimationContext.runAnimationGroup({ ctx in ctx.duration = duration; v.animator().alphaValue = 0 },
                                                 completionHandler: { if v.alphaValue == 0 { v.isHidden = true } })
        }
    }
}

/// 有按下回饋的按鈕：按住時外面那片玻璃（`pressTarget`）縮一點，放開彈回來。
final class PressButton: NSButton {
    weak var pressTarget: NSView?

    override func mouseDown(with event: NSEvent) {
        guard isEnabled else { super.mouseDown(with: event); return }
        let v = pressTarget ?? self
        Motion.press(v, down: true)
        CATransaction.flush()            // super.mouseDown 會卡在追蹤迴圈裡直到放開：先把「按下」送出去
        super.mouseDown(with: event)
        Motion.press(v, down: false)
    }

    override func accessibilityPerformPress() -> Bool {
        if isEnabled { Motion.tap(pressTarget ?? self) }
        return super.accessibilityPerformPress()
    }
}

/// 「小妹正在想」的三個點：一個接一個浮起來、變亮。
final class TypingDots: NSView {
    private let dots = (0..<3).map { _ in CALayer() }
    private static let size: CGFloat = 6, gap: CGFloat = 5
    var color = NSColor.secondaryLabelColor { didSet { paint() } }

    override init(frame: NSRect) {
        super.init(frame: frame)
        wantsLayer = true
        for d in dots {
            d.cornerRadius = Self.size / 2
            d.opacity = 0.45
            layer?.addSublayer(d)
        }
    }
    required init?(coder: NSCoder) { fatalError() }

    override var intrinsicContentSize: NSSize { NSSize(width: 3 * Self.size + 2 * Self.gap, height: Self.size + 8) }

    override func layout() {
        super.layout()
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        let w = intrinsicContentSize.width
        let x0 = (bounds.width - w) / 2, y = (bounds.height - Self.size) / 2
        for (i, d) in dots.enumerated() {
            d.frame = CGRect(x: x0 + CGFloat(i) * (Self.size + Self.gap), y: y, width: Self.size, height: Self.size)
        }
        CATransaction.commit()
        paint()
    }

    override func viewDidChangeEffectiveAppearance() { super.viewDidChangeEffectiveAppearance(); paint() }

    private func paint() {
        var c = color.cgColor
        effectiveAppearance.performAsCurrentDrawingAppearance { c = color.cgColor }
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        dots.forEach { $0.backgroundColor = c }
        CATransaction.commit()
    }

    func start() {
        stop()
        guard !Motion.reduce else { return }
        let up: CGFloat = isFlipped ? -3 : 3
        let t0 = CACurrentMediaTime()
        for (i, d) in dots.enumerated() {
            let hop = CAKeyframeAnimation(keyPath: "transform.translation.y")
            hop.values = [0, up, 0, 0]
            let glow = CAKeyframeAnimation(keyPath: "opacity")
            glow.values = [0.45, 1, 0.45, 0.45]
            for a in [hop, glow] {
                a.keyTimes = [0, 0.22, 0.48, 1]
                a.timingFunctions = [CAMediaTimingFunction(name: .easeOut), CAMediaTimingFunction(name: .easeIn), CAMediaTimingFunction(name: .linear)]
                a.duration = 1.15
                a.repeatCount = .infinity
                a.preferredFrameRateRange = Motion.frameRate
                a.beginTime = t0 + Double(i) * 0.16
                d.add(a, forKey: a.keyPath)
            }
        }
    }

    func stop() { dots.forEach { $0.removeAllAnimations() } }
}

/// 麥克風音量：五根小條，跟著你的聲音跳（最新的音量從右邊流進來）。沒聲音時是五個靜止的小點。
final class MicMeter: NSView {
    private let bars = (0..<5).map { _ in CALayer() }
    private var history: [Double] = []
    private static let barW: CGFloat = 2.5, gap: CGFloat = 2, minH: CGFloat = 2.5, maxH: CGFloat = 14
    var color = NSColor.labelColor { didSet { paint() } }

    override init(frame: NSRect) {
        super.init(frame: frame)
        wantsLayer = true
        for b in bars {
            b.cornerRadius = Self.barW / 2
            b.opacity = 0.4
            layer?.addSublayer(b)
        }
        setAccessibilityElement(true)
        setAccessibilityRole(.levelIndicator)
        setAccessibilityLabel("麥克風音量")
    }
    required init?(coder: NSCoder) { fatalError() }

    override var intrinsicContentSize: NSSize {
        NSSize(width: CGFloat(bars.count) * Self.barW + CGFloat(bars.count - 1) * Self.gap, height: Self.maxH)
    }

    override func layout() {
        super.layout()
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        let x0 = (bounds.width - intrinsicContentSize.width) / 2
        for (i, b) in bars.enumerated() {
            b.position = CGPoint(x: x0 + CGFloat(i) * (Self.barW + Self.gap) + Self.barW / 2, y: bounds.midY)
            if b.bounds.height == 0 { b.bounds = CGRect(x: 0, y: 0, width: Self.barW, height: Self.minH) }
        }
        CATransaction.commit()
        paint()
    }

    override func viewDidChangeEffectiveAppearance() { super.viewDidChangeEffectiveAppearance(); paint() }

    private func paint() {
        var c = color.cgColor
        effectiveAppearance.performAsCurrentDrawingAppearance { c = color.cgColor }
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        bars.forEach { $0.backgroundColor = c }
        CATransaction.commit()
    }

    /// 每個音框（100 ms）餵一次音量（0…1）。
    func push(_ level: Double) {
        history.append(level)
        if history.count > bars.count { history.removeFirst(history.count - bars.count) }
        show(meterBars(history: history, count: bars.count))
        setAccessibilityValue(level)
    }

    /// 回到靜止（停用時）。
    func rest() {
        history = []
        show(meterBars(history: [], count: bars.count))
    }

    private func show(_ levels: [Double]) {
        // 音量每 100 ms 來一次；兩次之間由 CoreAnimation 照螢幕的更新率補滿（從畫面上目前的高度滑到新的高度）
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        for (b, v) in zip(bars, levels) {
            let h = Self.minH + (Self.maxH - Self.minH) * CGFloat(v), o = Float(0.4 + 0.6 * min(1, v * 3))
            if !Motion.reduce {
                let now = b.presentation() ?? b
                b.add(Motion.ease("bounds.size.height", from: now.bounds.height, to: h, 0.13), forKey: "h")  // 比音框間隔長一點：一格接一格，不會頓
                b.add(Motion.ease("opacity", from: now.opacity, to: o, 0.13), forKey: "o")
            }
            b.bounds = CGRect(x: 0, y: 0, width: Self.barW, height: h)
            b.opacity = o
        }
        CATransaction.commit()
    }
}
