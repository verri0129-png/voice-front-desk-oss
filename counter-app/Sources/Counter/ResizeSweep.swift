import AppKit
import CounterCore

/// 驗證用（只在 COUNTER_TEST_HOOKS=1、COUNTER_RESIZE_SWEEP=1 時）：拖拉改大小順不順。
/// 每一格（螢幕更新一次）改一次視窗大小，4 秒內拉大再縮回來，量主執行緒兩格之間隔多久，結果在 log 寫一行 `resize-sweep:`。
final class ResizeSweep: NSObject {
    private static var running: ResizeSweep?  // 跑完前留著自己
    private let window: NSWindow
    private let from: NSRect
    private var link: CADisplayLink?
    private var start = 0.0, last = 0.0
    private var gaps: [Double] = []

    /// `makeLink`：用視窗那一套 display link（跟著螢幕的更新率）。
    static func start(window: NSWindow, makeLink: (Any, Selector) -> CADisplayLink?) {
        let s = ResizeSweep(window: window)
        guard let link = makeLink(s, #selector(tick)) else { return }
        s.start = CACurrentMediaTime(); s.last = s.start
        link.add(to: .main, forMode: .common)
        s.link = link
        running = s
    }

    private init(window: NSWindow) {
        self.window = window
        from = window.frame
    }

    @objc private func tick() {
        let now = CACurrentMediaTime(), secs = 4.0
        gaps.append((now - last) * 1000); last = now
        let t = min(1, (now - start) / secs), k = CGFloat(sin(t * .pi))  // 拉大再縮回來
        var f = from
        f.size.width += 600 * k; f.size.height += 300 * k; f.origin.x -= 600 * k; f.origin.y -= 300 * k
        window.setFrame(f, display: true)
        guard t >= 1 else { return }
        link?.invalidate(); link = nil
        Self.running = nil
        let g = gaps.dropFirst().sorted(), budget = 1000 / Double(max(1, Motion.maxFPS))
        guard !g.isEmpty else { return }
        logLine(String(format: "resize-sweep: frames=%d refresh=%.0fHz budget=%.2fms median=%.2fms p95=%.2fms worst=%.2fms late(>1.5x)=%d late(>2.5x)=%d",
                       g.count, Double(Motion.maxFPS), budget, g[g.count / 2], g[min(g.count - 1, g.count * 95 / 100)], g.last!,
                       g.filter { $0 > budget * 1.5 }.count, g.filter { $0 > budget * 2.5 }.count))
    }
}
