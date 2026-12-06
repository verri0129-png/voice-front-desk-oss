// 工作欄的狀態圖示。的：
//   在跑＝橘色會走路的小人（行人號誌那種）；等你回答＝橘色舉手（只有外框）；做完＝綠色比讚（系統的 SF Symbols）；
//   閒置＝灰色 ZZZ；GitHub 有問題＝紅色舉手外框；GitHub 還沒合併／沒關＝橘色舉手外框。
// 從原型 tools/glass-proto/StatusIcons.swift 原樣搬來（圖怎麼畫沒動）；App 這份只多了走路小人的三件事：
// `paused`（面板藏起來、視窗最小化、捲出畫面時不動，不白白耗電）、「…」改問 `Motion.reduce`、顏色跟著淺／深色換。
import AppKit

enum WorkStatus { case running, waiting, done, idle, githubProblem, githubOpen }

// MARK: - 會走路的小人（原創的程序式走路循環）。單位方框 18×18，y 向上，面向右。

struct WalkPose { let body: CGPath, legs: CGPath, arms: CGPath, head: CGPath }

func walkPose(phase p: CGFloat, unit u: CGFloat) -> WalkPose {
    func rad(_ d: CGFloat) -> CGFloat { d * .pi / 180 }
    func dir(_ a: CGFloat) -> CGPoint { CGPoint(x: sin(a), y: -cos(a)) }      // 角度從「正下方」算，正的往前（右）
    func pt(_ x: CGFloat, _ y: CGFloat) -> CGPoint { CGPoint(x: x * u, y: y * u) }
    let bob = 0.3 * abs(cos(p))
    let hip = CGPoint(x: 8.6, y: 8.5 + bob), shoulder = CGPoint(x: 9.4, y: 12.8 + bob)
    func limb(_ path: CGMutablePath, from o: CGPoint, _ a1: CGFloat, _ l1: CGFloat, _ a2: CGFloat, _ l2: CGFloat) {
        let j = CGPoint(x: o.x + dir(a1).x * l1, y: o.y + dir(a1).y * l1)
        let e = CGPoint(x: j.x + dir(a2).x * l2, y: j.y + dir(a2).y * l2)
        path.move(to: pt(o.x, o.y)); path.addLine(to: pt(j.x, j.y)); path.addLine(to: pt(e.x, e.y))
    }
    let legs = CGMutablePath(), arms = CGMutablePath()
    for q in [p, p + .pi] {
        let thigh = rad(30) * sin(q), bend = rad(5) + rad(40) * max(0, cos(q))   // 往前擺的那隻腳膝蓋彎起來
        limb(legs, from: hip, thigh, 3.7, thigh - bend, 3.9)
        let upper = -rad(28) * sin(q)                                           // 手跟同側的腳反向擺
        limb(arms, from: shoulder, upper, 2.9, upper + rad(32), 2.6)
    }
    let body = CGMutablePath()
    body.move(to: pt(shoulder.x, shoulder.y)); body.addLine(to: pt(hip.x, hip.y))
    let head = CGPath(ellipseIn: CGRect(x: (10.0 - 1.85) * u, y: (15.6 + bob - 1.85) * u, width: 3.7 * u, height: 3.7 * u), transform: nil)
    return WalkPose(body: body, legs: legs, arms: arms, head: head)
}

final class WalkingFigureView: NSView {
    var color: NSColor = .systemOrange { didSet { rebuild() } }
    /// 暫停：停在跨步的姿勢、不掛動畫（看不到它的時候）。
    var paused = false { didSet { if paused != oldValue { rebuild() } } }
    /// 這個小人現在有沒有在走（驗證用）。
    var isWalking: Bool { legs.animation(forKey: "walk") != nil }
    private let body = CAShapeLayer(), legs = CAShapeLayer(), arms = CAShapeLayer(), head = CAShapeLayer()

    override init(frame: NSRect) {
        super.init(frame: frame)
        wantsLayer = true
        for l in [arms, legs, body, head] { l.lineCap = .round; l.lineJoin = .round; l.fillColor = nil; layer?.addSublayer(l) }
        rebuild()
    }
    required init?(coder: NSCoder) { fatalError() }
    override func setFrameSize(_ s: NSSize) {  // 大小沒變（版面重排時常見）就不重建：重建會讓正在走的小人從頭開始
        let changed = s != frame.size
        super.setFrameSize(s)
        if changed { rebuild() }
    }
    override func viewDidMoveToWindow() { super.viewDidMoveToWindow(); rebuild() }   // 離開再回到視窗時動畫要重掛
    override func viewDidChangeEffectiveAppearance() { super.viewDidChangeEffectiveAppearance(); rebuild() }

    /// 重新決定要不要走（系統的「減少動態效果」改了之後叫）。
    func refresh() { rebuild() }

    private func rebuild() {
        let u = min(bounds.width, bounds.height) / 18
        guard u > 0 else { return }
        var c = color.cgColor
        effectiveAppearance.performAsCurrentDrawingAppearance { c = color.cgColor }  // 橘色在淺色、深色模式是不同的值
        body.strokeColor = c; body.lineWidth = 2.6 * u; head.fillColor = c
        legs.strokeColor = c; legs.lineWidth = 2.0 * u
        arms.strokeColor = c; arms.lineWidth = 1.6 * u
        for l in [body, legs, arms, head] { l.frame = bounds; l.removeAllAnimations() }
        let rest = walkPose(phase: 0.9, unit: u)
        body.path = rest.body; legs.path = rest.legs; arms.path = rest.arms; head.path = rest.head
        guard window != nil, !paused, !Motion.reduce else { return }   // 減少動態、暫停：停在跨步的樣子
        let n = 16
        let poses = (0...n).map { walkPose(phase: CGFloat($0) / CGFloat(n) * 2 * .pi, unit: u) }
        func run(_ l: CAShapeLayer, _ paths: [CGPath]) {
            let a = CAKeyframeAnimation(keyPath: "path")
            a.values = paths; a.duration = 0.9; a.repeatCount = .infinity; a.calculationMode = .linear
            a.isRemovedOnCompletion = false
            a.preferredFrameRateRange = Motion.frameRate   // 跟 App 其他動畫一樣跟著螢幕的更新率
            l.add(a, forKey: "walk")
        }
        run(body, poses.map(\.body)); run(legs, poses.map(\.legs)); run(arms, poses.map(\.arms)); run(head, poses.map(\.head))
    }
}

// MARK: - 依狀態給圖示

/// 工作欄的圖示色：淺色模式壓深一點。工作欄是半透明玻璃，霧度低時後面的粉紅、橘色會透上來，原本的系統橙、綠在上面幾乎看不見。
private func iconColor(_ c: NSColor) -> NSColor {
    NSColor(name: nil) { a in
        a.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua ? c : (c.blended(withFraction: 0.28, of: .black) ?? c)
    }
}

func statusIconView(_ st: WorkStatus, size: CGFloat = 18) -> NSView {
    func symbol(_ name: String, _ color: NSColor, _ pt: CGFloat) -> NSView {
        let v = NSImageView(image: NSImage(systemSymbolName: name, accessibilityDescription: nil)!
            .withSymbolConfiguration(.init(pointSize: pt, weight: .semibold))!)
        v.contentTintColor = color; v.frame = NSRect(x: 0, y: 0, width: size, height: size); v.imageScaling = .scaleProportionallyDown
        return v
    }
    switch st {
    case .running: let v = WalkingFigureView(frame: NSRect(x: 0, y: 0, width: size, height: size)); v.color = iconColor(.systemOrange); return v
    case .done: return symbol("hand.thumbsup", iconColor(.systemGreen), size * 0.72)
    case .waiting, .githubOpen: return symbol("hand.raised", iconColor(.systemOrange), size * 0.72)
    case .githubProblem: return symbol("hand.raised", iconColor(.systemRed), size * 0.72)
    case .idle: return symbol("zzz", iconColor(.systemGray), size * 0.62)
    }
}
