import AppKit
import CounterCore

/// 整片視窗的玻璃（新風格）：把視窗後面的畫面照 `GlassRefraction` 折過再畫出來——整片都折，不只邊緣那一圈。
/// 系統公開的玻璃（`NSGlassEffectView`）只折邊緣，所以這裡直接用系統玻璃底下那兩樣沒公開的東西：
/// `CABackdropLayer`（拿到視窗後面的畫面）＋ `displacementMap` 濾鏡（照一張圖把畫面挪位置；實測 macOS 26.7）。
/// 哪天系統把它們改掉，`make` 回 nil、在 log 寫一行 `window-glass: FALLBACK …`，視窗退回 clear 的系統玻璃（只折邊緣）。
/// 上面再疊兩樣自己畫的：一圈高光的邊、一抹從左上斜下來的反光。
final class WindowRefraction: NSView {
    private let backdrop: CALayer
    private let displacement: NSObject
    private let softening: NSObject?  // 很淺的模糊：後面的字還讀得出來，但不會跟視窗裡的字搶（厚玻璃本來就不是全清的）
    private let rim = CAGradientLayer()
    private let rimShape = CAShapeLayer()
    private let glare = CAGradientLayer()
    private let tintLayer = CALayer()
    private var mappedSize = CGSize.zero
    private var mappedSpace: CGColorSpace?
    private var mappedSoftness: CGFloat = -1
    private var mappedPill = false
    private var mappedAt = 0.0             // 上次重做折射圖的時間
    private var settle: DispatchWorkItem?  // 拖拉改大小停下來以後補做的那一次
    private var logsTiming = false  // 驗證用：視窗那片每次重做折射圖花多久（拖拉改大小順不順）
    private var screenObservers: [NSObjectProtocol] = []
    /// 圓角（全螢幕時是 0）。
    var cornerRadius: CGFloat = 16 { didSet { if cornerRadius != oldValue { needsLayout = true } } }
    var dark = true { didSet { if dark != oldValue { needsLayout = true } } }
    /// 淺模糊的半徑（點）。視窗那片 0.6：後面的字還讀得出來。工作欄那片厚一點，上面的小字才不會跟後面的東西打架。
    var softness: CGFloat = 0.6 { didSet { if softness != oldValue { needsLayout = true } } }
    /// 玻璃本身的一點顏色（疊在折過的畫面上面）。視窗那片不上色；工作欄那片用它跟視窗分出層次。
    var tint = NSColor.clear { didSet { if tint != oldValue { needsLayout = true } } }
    /// 小片的玻璃（泡泡、輸入列、膠囊）：折射用 `GlassRefraction` 的小片形狀，邊和反光由玻璃片自己畫（`GlassRim`）。
    var pill = false { didSet { if pill != oldValue { needsLayout = true } } }

    /// 換顏色；`animated` 時從畫面上現在的顏色淡過去。
    func setTint(_ c: NSColor, animated: Bool) {
        let old = (tintLayer.presentation() ?? tintLayer).backgroundColor
        tint = c
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        tintLayer.backgroundColor = c.cgColor
        CATransaction.commit()
        if animated, let old { tintLayer.add(Motion.ease("backgroundColor", from: old, to: c.cgColor, 0.28), forKey: "backgroundColor") }
    }

    /// 做得出來就回這片玻璃；做不出來回 nil（呼叫端退回只折邊緣的系統玻璃）。兩種結果都在 log 留一行：
    /// `grep "window-glass: FALLBACK" ~/Library/Logs/CounterApp.log` 有東西＝這台已經退回邊緣玻璃，後面寫著卡在哪一步。
    /// `quiet`：不寫 log（視窗那片已經寫過了，工作欄那片不用再寫一次）。
    static func make(quiet: Bool = false) -> WindowRefraction? {
        let v = ProcessInfo.processInfo.operatingSystemVersion
        let os = "macOS \(v.majorVersion).\(v.minorVersion).\(v.patchVersion)"
        switch parts {
        case .success(let p):
            guard let filter = p.newFilter("displacementMap") else { return nil }
            if !quiet { logLine("window-glass: full-surface refraction on (\(os))") }
            let view = WindowRefraction(backdrop: p.layerClass.init(), displacement: filter, softening: p.hasBlur ? p.newFilter("gaussianBlur") : nil)
            view.logsTiming = !quiet && ProcessInfo.processInfo.environment["COUNTER_TEST_HOOKS"] == "1"
            return view
        case .failure(let problem):
            if !quiet { logLine("\(windowGlassFallbackTag) to rim-only system glass: \(problem.reason) (\(os))") }
            return nil
        }
    }

    /// 系統那兩樣沒公開的東西：整個 App 只檢查一次（每個泡泡、膠囊都要一片，不用每片重查）。
    private struct Parts {
        let layerClass: CALayer.Type
        let filterClass: NSObject.Type
        let hasBlur: Bool
        func newFilter(_ type: String) -> NSObject? {
            filterClass.perform(NSSelectorFromString("filterWithType:"), with: type)?.takeUnretainedValue() as? NSObject
        }
    }
    private struct Missing: Error { let reason: String }
    private static let parts: Result<Parts, Missing> = probe()

    /// 一步一步檢查系統那兩樣沒公開的東西還在不在、設進去的值讀不讀得回來；哪一步不行就回那一步的說明。
    /// 檢查不到的只有一種：東西都在、值也收了，但畫出來沒效果（要看畫面才知道）。
    private static func probe() -> Result<Parts, Missing> {
        func fail(_ r: String) -> Result<Parts, Missing> { .failure(Missing(reason: r)) }
        guard #available(macOS 26.0, *) else { return fail("needs macOS 26") }
        let env = ProcessInfo.processInfo.environment  // 驗證用：強迫走退路，看邊緣玻璃跟 log 那一行
        if env["COUNTER_TEST_HOOKS"] == "1", env["COUNTER_NO_REFRACTION"] == "1" { return fail("forced by COUNTER_NO_REFRACTION") }
        guard let layerClass = NSClassFromString("CABackdropLayer") as? CALayer.Type else { return fail("class CABackdropLayer is gone") }
        guard layerClass.instancesRespond(to: NSSelectorFromString("setWindowServerAware:")) else { return fail("CABackdropLayer no longer has windowServerAware") }
        guard let filterClass = NSClassFromString("CAFilter") as? NSObject.Type,
              filterClass.responds(to: NSSelectorFromString("filterTypes")), filterClass.responds(to: NSSelectorFromString("filterWithType:")),
              let types = filterClass.perform(NSSelectorFromString("filterTypes"))?.takeUnretainedValue() as? [String]
        else { return fail("class CAFilter is gone or changed") }
        let p = Parts(layerClass: layerClass, filterClass: filterClass, hasBlur: types.contains("gaussianBlur"))
        guard types.contains("displacementMap"), let filter = p.newFilter("displacementMap") else { return fail("CAFilter has no displacementMap filter") }
        let keys = filter.value(forKey: "inputKeys") as? [String] ?? []
        let missing = ["inputMaskImage", "inputAmount", "inputOffset"].filter { !keys.contains($0) }
        guard missing.isEmpty else { return fail("displacementMap lost its inputs: \(missing.joined(separator: ","))") }
        // 設進去的值要讀得回來（系統把鍵留著但不收值，也算壞了）
        configure(filter)
        guard (filter.value(forKey: "inputAmount") as? Double) == GlassRefraction.maxOffset * 2, (filter.value(forKey: "inputOffset") as? Double) == 0.5
        else { return fail("displacementMap does not keep the values set on it") }
        let layer = layerClass.init()
        layer.filters = [filter]
        guard layer.filters?.count == 1 else { return fail("CABackdropLayer does not keep its filters") }
        return .success(p)
    }

    private static func configure(_ displacement: NSObject) {
        displacement.setValue(GlassRefraction.maxOffset * 2, forKey: "inputAmount")  // 圖上 0…1 對到 ±maxOffset
        displacement.setValue(0.5, forKey: "inputOffset")                            // 圖上的 0.5＝不動
    }

    private init(backdrop: CALayer, displacement: NSObject, softening: NSObject?) {
        self.backdrop = backdrop
        self.displacement = displacement
        self.softening = (softening?.value(forKey: "inputKeys") as? [String])?.contains("inputRadius") == true ? softening : nil
        self.softening?.setValue(true, forKey: "inputNormalizeEdges")  // 不然邊緣會淡成透明，折射再把那圈透明拉進來
        self.softening?.setValue("soften", forKey: "name")  // 有名字才能在圖層上直接改它的半徑（見 layout）
        super.init(frame: .zero)
        wantsLayer = true
        backdrop.setValue(true, forKey: "windowServerAware")  // 要的是視窗「後面」的畫面，不只是這個視窗裡的
        backdrop.masksToBounds = true
        Self.configure(displacement)
        layer?.addSublayer(backdrop)
        tintLayer.masksToBounds = true
        layer?.addSublayer(tintLayer)
        glare.startPoint = CGPoint(x: 0, y: 1); glare.endPoint = CGPoint(x: 0.55, y: 0.25)  // 左上往右下
        glare.locations = [0, 0.3, 1]
        glare.masksToBounds = true
        layer?.addSublayer(glare)
        rim.startPoint = CGPoint(x: 0.2, y: 1); rim.endPoint = CGPoint(x: 0.8, y: 0)
        rimShape.fillColor = nil; rimShape.strokeColor = NSColor.white.cgColor; rimShape.lineWidth = 1.5
        rim.mask = rimShape
        layer?.addSublayer(rim)
    }
    required init?(coder: NSCoder) { fatalError("init(coder:) is not used") }
    override func hitTest(_ point: NSPoint) -> NSView? { nil }
    deinit { screenObservers.forEach(NotificationCenter.default.removeObserver) }

    /// 換螢幕或螢幕換色彩描述檔，折射圖要重做（見 `layout` 裡色彩空間那段）。
    override func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        screenObservers.forEach(NotificationCenter.default.removeObserver)
        screenObservers = []
        guard let window else { return }
        for name in [NSWindow.didChangeScreenNotification, NSWindow.didChangeScreenProfileNotification] {
            screenObservers.append(NotificationCenter.default.addObserver(forName: name, object: window, queue: .main) { [weak self] _ in self?.needsLayout = true })
        }
    }

    override func layout() {
        super.layout()
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        for l in [backdrop, tintLayer, glare, rim, rimShape] { l.frame = bounds }
        backdrop.cornerRadius = cornerRadius
        tintLayer.cornerRadius = cornerRadius
        tintLayer.backgroundColor = tint.cgColor
        glare.cornerRadius = cornerRadius
        glare.isHidden = pill
        rim.isHidden = pill
        for l in [backdrop, tintLayer] { l.cornerCurve = pill ? .continuous : .circular }
        let r = max(0, cornerRadius - 0.75)
        rimShape.path = CGPath(roundedRect: bounds.insetBy(dx: 0.75, dy: 0.75), cornerWidth: r, cornerHeight: r, transform: nil)
        // 邊：左上亮、右下也有一點（光從左上來，對角是透過玻璃反回來的）；深色模式淡一點
        rim.colors = (dark ? [0.45, 0.10, 0.28] : [0.9, 0.3, 0.6]).map { NSColor.white.withAlphaComponent($0).cgColor }
        glare.colors = (dark ? [0.10, 0.03, 0] : [0.28, 0.08, 0]).map { NSColor.white.withAlphaComponent($0).cgColor }
        CATransaction.commit()
        // 折射圖的色彩空間要跟螢幕一樣：系統合成時會把圖換算到螢幕的色彩空間，數值一被換算，
        // 整片就會偏移，還會透出一層沒折過的殘影（實測：標 sRGB 放在廣色域螢幕上就是這樣）。
        let space = window?.screen?.colorSpace?.cgColorSpace ?? CGColorSpace(name: CGColorSpace.sRGB)
        if softness != mappedSoftness {  // 只換模糊半徑：折射圖不用重做（拉霧度滑桿時每一格都會來）
            mappedSoftness = softness
            softening?.setValue(Double(softness), forKey: "inputRadius")
            // 圖層收下濾鏡時存的是一份複本：改上面那個物件、再把同一組設回去，畫面不會變（霧度從高拉回 0 還是糊的）。
            // 要改圖層上那份：用濾鏡的名字走 filters.<名字>.inputRadius。
            if softening != nil, backdrop.filters != nil { backdrop.setValue(Double(softness), forKeyPath: "filters.soften.inputRadius") }
        }
        guard let space, space.model == .rgb, bounds.width >= 1, bounds.height >= 1, bounds.size != mappedSize || space != mappedSpace || pill != mappedPill else { return }
        let began = CACurrentMediaTime()
        // 整片的玻璃在拖拉改大小時不每一格重做（一次 2 毫秒多，240Hz 一格才 4 毫秒）：舊的圖會被拉到新的大小，折射的樣子幾乎一樣；
        // 停下來 80 毫秒後補做一次正確的。小片的不等（逐字長大的泡泡要一直是對的，而且小）。
        settle?.cancel()
        if !pill, mappedSize != .zero, space == mappedSpace, pill == mappedPill, began - mappedAt < 0.1 {
            let work = DispatchWorkItem { [weak self] in self?.mappedAt = 0; self?.needsLayout = true }
            settle = work
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.08, execute: work)
            return
        }
        mappedAt = began
        mappedSize = bounds.size
        mappedSpace = space
        mappedPill = pill
        // 折射圖比畫面粗（偏移很平滑，系統會內插）：整片的 3 點一格，小片的邊只有幾點寬、1 點一格（大一點的泡泡 2 點）。圖會被拉到整層那麼大
        let cell: CGFloat = pill ? (min(bounds.width, bounds.height) <= 40 ? 1 : 2) : 3
        let cols = max(2, Int(bounds.width / cell)), rows = max(2, Int(bounds.height / cell))
        let px = GlassRefraction.map(width: bounds.width, height: bounds.height, cols: cols, rows: rows, pill: pill)
        let data = px.withUnsafeBufferPointer { Data(buffer: $0) }
        guard let provider = CGDataProvider(data: data as CFData),
              let map = CGImage(width: cols, height: rows, bitsPerComponent: 16, bitsPerPixel: 64, bytesPerRow: cols * 8, space: space,
                                bitmapInfo: CGBitmapInfo(rawValue: CGImageAlphaInfo.premultipliedLast.rawValue | CGBitmapInfo.byteOrder16Little.rawValue),
                                provider: provider, decode: nil, shouldInterpolate: true, intent: .defaultIntent) else { return }
        displacement.setValue(map, forKey: "inputMaskImage")
        backdrop.filters = [softening, displacement].compactMap { $0 }
        if logsTiming { logLine(String(format: "window-glass: map %dx%d rebuilt in %.2f ms", cols, rows, (CACurrentMediaTime() - began) * 1000)) }
    }
}
