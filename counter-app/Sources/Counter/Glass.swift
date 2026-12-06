import AppKit
import CounterCore

extension RGBA {
    var color: NSColor { NSColor(srgbRed: r, green: g, blue: b, alpha: a) }
}

/// 一片玻璃（泡泡、輸入膠囊、送出鍵、標題列的膠囊都用它）。控制項放 `content`；玻璃本身怎麼畫由「皮」決定：
/// 新風格 `SystemSkin`＝系統玻璃，顏色放在玻璃後面並設成 `tintColor`，上面只有一圈高光；舊風格 `ClassicSkin`＝自己畫的立體玻璃。
/// 兩套各自一個類別，換風格時控制項不動；之後拿掉舊風格就是刪 `ClassicSkin` 與 `GlassChrome`。
final class GlassPane: NSView {
    /// 外觀風格（檢視 → 外觀風格）。換了以後所有玻璃片一起換皮。
    static var look = LookStyle.fallback {
        didSet { if look != oldValue { all.allObjects.forEach { $0.installSkin() } } }
    }
    /// 新風格要有系統玻璃（macOS 26）；舊系統只有舊風格。
    static let systemGlassAvailable: Bool = { if #available(macOS 26.0, *) { return true } else { return false } }()
    static var usesSystemLook: Bool { look == .glass && systemGlassAvailable }
    private static let all = NSHashTable<GlassPane>.weakObjects()

    /// 放在玻璃上的控制項加到這裡。
    let content = NSView()
    private var skin: GlassSkin!
    private var fill = NSColor.clear
    private var dark = true
    private var growFrom: CGRect?   // 下一次排版時，外框從這個位置（新座標）滑到新的大小
    private var fadeFill = false    // 下一次排版時，底色用淡入淡出換

    /// 圓角；超過高度一半時就是膠囊。
    var cornerRadius: CGFloat = 18 { didSet { if cornerRadius != oldValue { needsLayout = true } } }
    /// 立體感的強度（只有舊風格用）：泡泡 1，小控制項 0.7 左右。
    var depth: CGFloat = 1
    /// 實色（只有新風格用）：只留那塊半透明的色，不放玻璃——泡泡材質選「實色」時的泡泡。
    var solid = false { didSet { if solid != oldValue, Self.usesSystemLook { installSkin() } } }
    /// 整片的面板（工作欄）。新風格：跟視窗同一種整片折射的玻璃（`WindowRefraction`，要的；霧度吃的是視窗底下那層，所以跟著同一支滑桿），
    /// 做不出來才用 regular 的系統玻璃；舊風格跟其他玻璃片一樣畫。
    private let sheet: Bool
    /// 墊在沒有泡泡的小字（名字、日期、系統訊息）後面的一小塊霧：沒有邊、沒有顏色，只把後面糊掉、壓一點點深／淺色，
    /// 後面是一頁字的時候小字才讀得到。只有折射玻璃做得出來時才有東西；其他情況是空的。
    private let pad: Bool

    override var isFlipped: Bool { true }  // 外框的座標從左上角算（泡泡往下、往旁邊長大）

    init(cornerRadius: CGFloat = 18, depth: CGFloat = 1, sheet: Bool = false, pad: Bool = false) {
        self.sheet = sheet
        self.pad = pad
        super.init(frame: NSRect(x: 0, y: 0, width: 100, height: 100))  // 先有大小：鋪滿的控制項才能跟著縮放
        wantsLayer = true  // 按下縮放、出現／消失的動畫都加在這一層
        layer?.masksToBounds = false
        self.cornerRadius = cornerRadius
        self.depth = depth
        content.frame = bounds
        content.autoresizingMask = [.width, .height]
        addSubview(content)
        installSkin()
        Self.all.add(self)
    }
    required init?(coder: NSCoder) { fatalError() }

    private func installSkin() {
        skin?.view.removeFromSuperview()
        if Self.usesSystemLook, #available(macOS 26.0, *) { skin = SystemSkin(glass: !solid, sheet: sheet, pad: pad) }
        else if pad { skin = EmptySkin() } else { skin = ClassicSkin() }
        skin.view.frame = bounds
        skin.view.autoresizingMask = [.width, .height]
        addSubview(skin.view, positioned: .below, relativeTo: content)
        needsLayout = true
    }

    /// 把控制項鋪滿這片玻璃。
    func fill(with v: NSView) {
        v.frame = content.bounds
        v.autoresizingMask = [.width, .height]
        content.addSubview(v)
    }

    /// 顏色與淺／深色。新風格：玻璃後面那塊色，同時是玻璃的 `tintColor`；舊風格：塗在玻璃上的底色。
    /// `animated`：顏色淡入淡出地換（啟用↔停用、送出鍵能不能按）。
    func apply(fill: NSColor, dark: Bool, animated: Bool = false) {
        guard fill != self.fill || dark != self.dark else { return }
        self.fill = fill
        self.dark = dark
        fadeFill = animated && !Motion.reduce
        needsLayout = true
    }

    /// 換位置大小；`animated` 時玻璃的外框從目前畫面上的樣子滑到新的大小（逐字長大的泡泡）。
    func setFrame(_ r: NSRect, animated: Bool) {
        if animated, !Motion.reduce, !isHidden, frame.width > 1, let shown = skin.shownRect {
            growFrom = shown.offsetBy(dx: frame.minX - r.minX, dy: frame.minY - r.minY)
        }
        frame = r
    }

    override func setFrameSize(_ s: NSSize) {
        super.setFrameSize(s)
        needsLayout = true
    }

    override func layout() {
        super.layout()
        let r = min(cornerRadius, bounds.height / 2, bounds.width / 2)
        skin.update(radius: r, fill: fill, dark: dark, depth: depth, scale: window?.backingScaleFactor ?? 2,
                    from: growFrom, fadeFill: fadeFill)
        growFrom = nil
        fadeFill = false
    }
}

/// 玻璃片的畫法。`view` 鋪滿玻璃片、墊在控制項底下；外框的座標從左上角算。
private protocol GlassSkin: AnyObject {
    var view: NSView { get }
    /// 玻璃目前在畫面上的外框（動畫進行中就是動到一半的位置）；還沒畫過是 nil。
    var shownRect: CGRect? { get }
    /// `old`：上一個外框（新座標），有給就從它滑到新的大小；`fadeFill`：顏色淡入淡出。
    func update(radius: CGFloat, fill: NSColor, dark: Bool, depth: CGFloat, scale: CGFloat, from old: CGRect?, fadeFill: Bool)
}

/// 什麼都不畫（舊風格沒有墊小字的霧）。
private final class EmptySkin: GlassSkin {
    let view = NSView(frame: NSRect(x: 0, y: 0, width: 100, height: 100))
    var shownRect: CGRect? { nil }
    func update(radius: CGFloat, fill: NSColor, dark: Bool, depth: CGFloat, scale: CGFloat, from old: CGRect?, fadeFill: Bool) {}
}

// MARK: - 新風格：系統玻璃

/// 平常：整片折射的玻璃（`WindowRefraction`，跟視窗同一種；顏色疊在它上面）→ 一圈高光。要整個視窗都是同一種玻璃。
/// 做不出來（系統把那兩樣沒公開的東西改掉）才是下面這套系統玻璃，只折邊緣：
/// 由下到上：一塊半透明的色（`view` 自己的背景色）→ 系統玻璃（`tintColor` 設同一個色）→ 一圈高光。
/// 其他什麼都不畫：底色、漸層、內陰影、落影都會把系統玻璃的折射蓋掉。
/// 同一個色放兩個地方，是因為系統玻璃在視窗是不是 key 時畫法不同（實測）：
/// - 不是 key（人在別的 App 打字）：系統把 `tintColor` 拿掉，只剩後面那塊色透過玻璃看得到；
/// - 是 key：玻璃整片變亮，後面那塊色被沖淡成灰白，要靠 `tintColor` 才有飽和的顏色。
/// 兩個都給，兩種狀態的顏色才接近。
/// 不放進 `NSGlassEffectContainerView`：實測容器會把玻璃抽到最上層，外層的縮放／淡入動畫跟捲動區的裁切都管不到它。
@available(macOS 26.0, *)
private final class SystemSkin: GlassSkin {
    let view: NSView = FlippedView(frame: NSRect(x: 0, y: 0, width: 100, height: 100))
    private let glass: NSGlassEffectView?
    private let lens: WindowRefraction?  // 跟視窗同一種整片折射的玻璃（做不出來才用系統玻璃）
    private let rim: GlassRim?
    private let reveal = CAShapeLayer()  // 長大的那 0.2 秒掛在 `view` 上的遮罩（從舊外框長到新外框）
    private var drawn: [AnyHashable] = []
    /// 長大的動畫多長。驗證用（只在 COUNTER_TEST_HOOKS=1 時）：COUNTER_GROW_SECS 把它放慢，截圖才截得到長到一半的樣子。
    private static let growDuration: CFTimeInterval = {
        let env = ProcessInfo.processInfo.environment
        return env["COUNTER_TEST_HOOKS"] == "1" ? env["COUNTER_GROW_SECS"].flatMap(Double.init) ?? 0.2 : 0.2
    }()

    private let sheet: Bool  // 整片的面板：regular 玻璃，後面不放色、不設 tintColor、不加高光（照原型的工作欄）
    private let pad: Bool    // 墊小字的霧：沒有邊；折射玻璃做不出來就什麼都沒有

    /// `glass: false`＝實色：只有那塊色。
    init(glass on: Bool, sheet: Bool = false, pad: Bool = false) {
        self.sheet = sheet
        self.pad = pad
        view.wantsLayer = true
        view.layer?.cornerCurve = .continuous
        guard on else { glass = nil; lens = nil; rim = nil; return }
        // 跟視窗同一種整片折射的玻璃。上面有字，所以比視窗那片厚（多一點模糊）：後面的字糊成色塊，不會跟上面的字打架。
        if let l = WindowRefraction.make(quiet: true) {
            l.pill = !sheet
            l.softness = sheet ? 3 : 7
            let r = sheet || pad ? nil : GlassRim(frame: view.bounds)
            for v in ([l, r] as [NSView?]).compactMap({ $0 }) {
                v.frame = view.bounds
                v.autoresizingMask = [.width, .height]
                view.addSubview(v)
            }
            glass = nil; lens = l; rim = r
            return
        }
        lens = nil
        guard !pad else { glass = nil; rim = nil; return }
        let g = NSGlassEffectView(frame: view.bounds)
        g.style = sheet ? .regular : .clear  // clear 最接近控制中心的半透明膠囊；regular 在深色很暗、淺色很白，留給整片的面板
        g.contentView = NSView()
        let r = sheet ? nil : GlassRim(frame: view.bounds)
        for v in ([g, r] as [NSView?]).compactMap({ $0 }) {
            v.autoresizingMask = [.width, .height]
            view.addSubview(v)
        }
        glass = g
        rim = r
    }

    /// `top` 疊在 `under` 上面合成一個色。
    private static func over(_ top: NSColor, _ under: NSColor) -> NSColor {
        guard let t = top.usingColorSpace(.sRGB), let u = under.usingColorSpace(.sRGB) else { return top }
        let ta = t.alphaComponent, ua = u.alphaComponent * (1 - ta), a = ta + ua
        guard a > 0 else { return .clear }
        return NSColor(srgbRed: (t.redComponent * ta + u.redComponent * ua) / a, green: (t.greenComponent * ta + u.greenComponent * ua) / a,
                       blue: (t.blueComponent * ta + u.blueComponent * ua) / a, alpha: a)
    }

    var shownRect: CGRect? {
        guard !drawn.isEmpty, let layer = view.layer else { return nil }
        if layer.mask != nil, let p = (reveal.presentation() ?? reveal).path { return p.boundingBoxOfPath }
        return layer.bounds
    }

    func update(radius r: CGFloat, fill: NSColor, dark: Bool, depth: CGFloat, scale: CGFloat, from old: CGRect?, fadeFill: Bool) {
        guard let layer = view.layer, let full = view.superview?.bounds, full.width > 1, full.height > 1 else { return }
        // 折射的玻璃：顏色疊在折過的畫面上面（放後面會被整片蓋掉）。面板不吃外面給的色，自己壓一層薄的深／淺色
        // 小片的上面是字：折射玻璃自己不帶深淺（系統玻璃會），所以先墊一層深／淺色、再疊外面給的色——後面是白紙或黑底，字都讀得到
        let tint = sheet ? (dark ? NSColor(white: 0, alpha: 0.40) : NSColor(white: 1, alpha: 0.38))
            : pad ? (dark ? NSColor(white: 0, alpha: 0.55) : NSColor(white: 1, alpha: 0.65))  // 全透明時橘色通知看不到，墊深一點
            : Self.over(fill, dark ? NSColor(white: 0, alpha: 0.46) : NSColor(white: 1, alpha: 0.46))
        let fill = sheet || lens != nil ? NSColor.clear : fill
        let key: [AnyHashable] = [full.width, full.height, r, fill, tint, dark]
        guard key != drawn else { return }
        let hadDrawn = !drawn.isEmpty
        if let lens { lens.cornerRadius = r; lens.dark = dark; lens.setTint(tint, animated: fadeFill && hadDrawn) }
        let oldFill = (layer.presentation() ?? layer).backgroundColor
        drawn = key
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        layer.cornerRadius = r
        layer.backgroundColor = fill.cgColor
        reveal.frame = full
        reveal.path = CGPath(roundedRect: full, cornerWidth: r, cornerHeight: r, transform: nil)
        CATransaction.commit()
        if let g = glass {
            if g.cornerRadius != r { g.cornerRadius = r }
            if !sheet, g.tintColor != fill { g.tintColor = fill }
        }
        rim?.update(size: full.size, radius: r, dark: dark)
        if fadeFill, hadDrawn, let c = oldFill { layer.add(Motion.ease("backgroundColor", from: c, to: fill.cgColor, 0.28), forKey: "backgroundColor") }
        // 長大：位置大小直接到位，外面掛一個從舊外框長到新外框的遮罩（色、玻璃、高光一起被它裁），高光那一圈跟著遮罩的邊走。
        // 全部交給 CoreAnimation。系統玻璃的大小不能用 AppKit 的隱含動畫帶：實測動畫中間再改一次大小（逐字顯示每一格都在改），
        // 玻璃會停在舊的大小；直接在它的圖層上加 bounds 動畫則會糊掉。
        if let o = old, o.width > 1, o.height > 1, o != full {
            let ro = min(r, o.width / 2, o.height / 2)
            CATransaction.begin()
            CATransaction.setCompletionBlock { [weak self] in
                guard let self, self.reveal.animation(forKey: "grow") == nil else { return }  // 中途又長了一次：留給那一次收
                self.view.layer?.mask = nil
            }
            layer.mask = reveal
            reveal.add(Motion.ease("path", from: CGPath(roundedRect: o, cornerWidth: ro, cornerHeight: ro, transform: nil), to: nil, Self.growDuration), forKey: "grow")
            rim?.grow(from: o, radius: ro, Self.growDuration)
            CATransaction.commit()
        }
    }
}

/// 玻璃邊緣的一圈 1 點高光（新風格唯一自己畫的東西）：左上亮、中段淡、右下再亮一點。不接滑鼠事件。
private final class GlassRim: NSView {
    private let gradient = CAGradientLayer(), stroke = CAShapeLayer()

    override var isFlipped: Bool { true }
    override func hitTest(_ point: NSPoint) -> NSView? { nil }

    override init(frame: NSRect) {
        super.init(frame: frame)
        wantsLayer = true
        gradient.startPoint = CGPoint(x: 0, y: 0); gradient.endPoint = CGPoint(x: 1, y: 1)
        gradient.locations = [0, 0.35, 0.65, 1]
        stroke.fillColor = nil
        stroke.strokeColor = NSColor.black.cgColor
        stroke.lineWidth = 1
        gradient.mask = stroke
        layer?.addSublayer(gradient)
    }
    required init?(coder: NSCoder) { fatalError() }

    private static func outline(_ rect: CGRect, _ r: CGFloat) -> CGPath {
        CGPath(roundedRect: rect.insetBy(dx: 0.5, dy: 0.5), cornerWidth: max(0, r - 0.5), cornerHeight: max(0, r - 0.5), transform: nil)
    }

    func update(size: CGSize, radius: CGFloat, dark: Bool) {
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        gradient.frame = CGRect(origin: .zero, size: size)
        stroke.frame = gradient.bounds
        stroke.path = Self.outline(gradient.bounds, radius)
        gradient.colors = (dark ? [0.55, 0.10, 0.06, 0.30] : [0.95, 0.45, 0.30, 0.80]).map { NSColor.white.withAlphaComponent($0).cgColor }
        CATransaction.commit()
    }

    /// 外框從 `old` 長到現在的大小時，高光跟著一起長（只給起點：中途外框又變了，終點跟著新的走）。
    func grow(from old: CGRect, radius: CGFloat, _ duration: CFTimeInterval) {
        stroke.add(Motion.ease("path", from: Self.outline(old, radius), to: nil, duration), forKey: "path")
    }
}

// MARK: - 舊風格：自己畫的立體玻璃（保留到使用者說可以拿掉）

/// 由下到上：外圍的落影 → 系統玻璃（macOS 26，霧面）→ 底色＋上亮下暗的厚度＋邊緣往內的光暈＋高光描邊。
/// 系統玻璃只給「材質」；厚度、高光都是自己畫的，所以視窗不在最前面、或沒有系統玻璃時看起來一樣。
private final class ClassicSkin: GlassSkin {
    let view = NSView(frame: NSRect(x: 0, y: 0, width: 100, height: 100))
    private let chrome = GlassChrome()
    private var glass: NSView?

    init() {
        view.wantsLayer = true
        view.layer?.masksToBounds = false  // 落影畫在外框外面
        if #available(macOS 26.0, *) {
            let g = NSGlassEffectView(frame: view.bounds)
            g.style = .regular  // 霧面：後面的東西糊掉，字才清楚
            g.contentView = NSView()
            glass = g
        }
        for v in [glass, chrome].compactMap({ $0 }) {
            v.frame = view.bounds
            v.autoresizingMask = [.width, .height]
            view.addSubview(v)
        }
    }

    var shownRect: CGRect? { chrome.shownRect }

    func update(radius r: CGFloat, fill: NSColor, dark: Bool, depth: CGFloat, scale: CGFloat, from old: CGRect?, fadeFill: Bool) {
        if #available(macOS 26.0, *), let g = glass as? NSGlassEffectView, g.cornerRadius != r { g.cornerRadius = r }
        chrome.update(radius: r, fill: fill, dark: dark, depth: depth, scale: scale, from: old, fadeFill: fadeFill)
    }
}

/// 玻璃片上自己畫的那幾層（不接滑鼠事件，點擊會穿過去給後面的文字或上面的控制項）。
private final class GlassChrome: NSView {
    private let drop = CAShapeLayer(), shadowMask = CAShapeLayer()
    private let body = CALayer(), volume = CAGradientLayer(), glow = CAShapeLayer(), shade = CAShapeLayer()
    private let rim = CAGradientLayer(), rimMask = CAShapeLayer()
    private var drawn: [AnyHashable] = []

    override var isFlipped: Bool { true }
    override func hitTest(_ point: NSPoint) -> NSView? { nil }

    override init(frame: NSRect) {
        super.init(frame: frame)
        wantsLayer = true
        layer?.masksToBounds = false
        // 落影只留在玻璃外面（遮掉裡面那塊，半透明的玻璃才不會被自己的影子弄髒）
        drop.fillColor = NSColor.black.cgColor
        drop.shadowColor = NSColor.black.cgColor
        shadowMask.fillRule = .evenOdd
        drop.mask = shadowMask
        body.masksToBounds = true
        body.cornerCurve = .continuous
        volume.startPoint = CGPoint(x: 0.5, y: 0); volume.endPoint = CGPoint(x: 0.5, y: 1)
        for l in [glow, shade] {  // 形狀在玻璃外面一圈，只有它的「影子」落進玻璃裡：邊緣往內暈開的光／暗
            l.fillRule = .evenOdd
            l.fillColor = NSColor.black.cgColor
        }
        glow.shadowColor = NSColor.white.cgColor
        shade.shadowColor = NSColor.black.cgColor
        body.sublayers = [volume, shade, glow]
        // 高光描邊：左上最亮、中段淡、右下再亮一點（光從左上來，在對角折回來）
        rim.startPoint = CGPoint(x: 0, y: 0); rim.endPoint = CGPoint(x: 1, y: 1)
        rim.locations = [0, 0.32, 0.68, 1]
        rimMask.fillColor = nil
        rimMask.strokeColor = NSColor.black.cgColor
        rim.mask = rimMask
        layer?.sublayers = [drop, body, rim]
    }
    required init?(coder: NSCoder) { fatalError() }

    /// 玻璃目前在畫面上的外框（動畫進行中就是動到一半的位置）；還沒畫過是 nil。
    var shownRect: CGRect? { drawn.isEmpty ? nil : (body.presentation() ?? body).frame }

    private static func outside(_ rect: CGRect, _ shape: CGPath) -> CGPath {
        let p = CGMutablePath()  // 玻璃外面一圈（挖掉玻璃本身）
        p.addRect(rect.insetBy(dx: -24, dy: -24))
        p.addPath(shape)
        return p
    }

    /// `old`：上一個外框（新座標），有給就從它滑到新的大小；`fadeFill`：底色淡入淡出。全部交給 CoreAnimation，主執行緒不逐格算。
    func update(radius r: CGFloat, fill: NSColor, dark: Bool, depth: CGFloat, scale: CGFloat, from old: CGRect? = nil, fadeFill: Bool = false) {
        let b = bounds
        let key: [AnyHashable] = [b.width, b.height, r, fill, dark, depth, scale]
        guard key != drawn, b.width > 1, b.height > 1 else { return }
        let hadDrawn = !drawn.isEmpty
        let oldFill = (body.presentation() ?? body).backgroundColor
        drawn = key
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        let shape = CGPath(roundedRect: b, cornerWidth: r, cornerHeight: r, transform: nil)
        let outside = Self.outside(b, shape)

        drop.frame = b; shadowMask.frame = b
        drop.path = shape; drop.shadowPath = shape
        shadowMask.path = outside
        drop.shadowOpacity = Float((dark ? 0.42 : 0.16) * depth)
        drop.shadowRadius = 5 * depth
        drop.shadowOffset = CGSize(width: 0, height: 2.5 * depth)

        body.frame = b
        body.cornerRadius = r
        body.backgroundColor = fill.cgColor
        body.rasterizationScale = scale
        body.shouldRasterize = true  // 裡面的暈光是離屏算的：算一次存起來，捲動時不重算
        volume.frame = b
        volume.colors = [NSColor.white.withAlphaComponent((dark ? 0.13 : 0.34) * depth).cgColor, NSColor.white.withAlphaComponent(0).cgColor,
                         NSColor.black.withAlphaComponent((dark ? 0.16 : 0.05) * depth).cgColor]
        volume.locations = [0, 0.5, 1]
        for l in [glow, shade] { l.frame = b; l.path = outside }
        glow.shadowOpacity = Float(dark ? 0.50 : 0.95)
        glow.shadowRadius = 3.2 * depth
        glow.shadowOffset = CGSize(width: 0, height: 1.2 * depth)   // 往下：上緣的光比較厚
        shade.shadowOpacity = Float(dark ? 0.45 : 0.14)
        shade.shadowRadius = 4.5 * depth
        shade.shadowOffset = CGSize(width: 0, height: -3 * depth)   // 往上：下緣裡面一道暗，像玻璃的厚度

        rim.frame = b; rimMask.frame = b
        rimMask.path = CGPath(roundedRect: b.insetBy(dx: 0.5, dy: 0.5), cornerWidth: max(0, r - 0.5), cornerHeight: max(0, r - 0.5), transform: nil)
        rimMask.lineWidth = 1
        let w = NSColor.white
        rim.colors = (dark ? [0.62, 0.16, 0.10, 0.40] : [1.0, 0.75, 0.55, 0.95]).map { w.withAlphaComponent($0).cgColor }

        func slide(_ layer: CALayer, _ keyPath: String, from: Any, _ duration: CFTimeInterval = 0.2) {
            let a = CABasicAnimation(keyPath: keyPath)
            a.fromValue = from
            a.duration = duration
            a.timingFunction = CAMediaTimingFunction(name: .easeOut)
            a.preferredFrameRateRange = Motion.frameRate
            layer.add(a, forKey: keyPath)
        }
        if let o = old, o.width > 1, o.height > 1, o != b {
            let ro = min(r, o.width / 2, o.height / 2)
            let oShape = CGPath(roundedRect: o, cornerWidth: ro, cornerHeight: ro, transform: nil)
            let oLocal = CGRect(origin: .zero, size: o.size)  // body 自己的座標
            let oLocalShape = CGPath(roundedRect: oLocal, cornerWidth: ro, cornerHeight: ro, transform: nil)
            slide(drop, "path", from: oShape); slide(drop, "shadowPath", from: oShape)
            slide(shadowMask, "path", from: Self.outside(o, oShape))
            slide(body, "position", from: CGPoint(x: o.midX, y: o.midY)); slide(body, "bounds", from: oLocal)
            slide(volume, "position", from: CGPoint(x: oLocal.midX, y: oLocal.midY)); slide(volume, "bounds", from: oLocal)
            for l in [glow, shade] { slide(l, "path", from: Self.outside(oLocal, oLocalShape)) }
            slide(rimMask, "path", from: CGPath(roundedRect: o.insetBy(dx: 0.5, dy: 0.5), cornerWidth: max(0, ro - 0.5), cornerHeight: max(0, ro - 0.5), transform: nil))
        }
        if fadeFill, hadDrawn, let c = oldFill { slide(body, "backgroundColor", from: c, 0.28) }
        CATransaction.commit()
    }
}
