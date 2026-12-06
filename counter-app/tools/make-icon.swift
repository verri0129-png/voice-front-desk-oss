// 產生櫃檯小妹的 App 圖示（寫著「小妹」）：macOS 圓角方形、粉紫漸層、上半玻璃高光。
// 用法：swift tools/make-icon.swift <輸出.iconset 資料夾>   之後 iconutil -c icns <資料夾>
import AppKit

let out = URL(fileURLWithPath: CommandLine.arguments[1])
try? FileManager.default.createDirectory(at: out, withIntermediateDirectories: true)

func draw(_ px: Int) -> Data {
    let s = CGFloat(px)
    let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: px, pixelsHigh: px, bitsPerSample: 8, samplesPerPixel: 4,
                               hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    // macOS 圖示格線：內容約佔 824/1024，四周留透明邊
    let inset = s * 100 / 1024
    let box = NSRect(x: inset, y: inset, width: s - 2 * inset, height: s - 2 * inset)
    let radius = box.width * 0.225
    let shape = NSBezierPath(roundedRect: box, xRadius: radius, yRadius: radius)

    // 陰影
    let shadow = NSShadow()
    shadow.shadowColor = NSColor.black.withAlphaComponent(0.28)
    shadow.shadowBlurRadius = s * 0.025
    shadow.shadowOffset = NSSize(width: 0, height: -s * 0.012)
    NSGraphicsContext.saveGraphicsState()
    shadow.set()
    NSColor.white.setFill()
    shape.fill()
    NSGraphicsContext.restoreGraphicsState()

    // 底色漸層
    NSGraphicsContext.saveGraphicsState()
    shape.addClip()
    NSGradient(colors: [NSColor(calibratedRed: 1.00, green: 0.47, blue: 0.66, alpha: 1),
                        NSColor(calibratedRed: 0.62, green: 0.38, blue: 0.98, alpha: 1)])!.draw(in: box, angle: -60)
    // 上半玻璃高光
    let gloss = NSBezierPath(ovalIn: NSRect(x: box.minX - box.width * 0.25, y: box.midY - box.height * 0.02,
                                            width: box.width * 1.5, height: box.height * 0.95))
    NSGradient(colors: [NSColor.white.withAlphaComponent(0.42), NSColor.white.withAlphaComponent(0.04)])!.draw(in: gloss, angle: -90)
    NSGraphicsContext.restoreGraphicsState()

    // 玻璃邊緣亮線
    NSColor.white.withAlphaComponent(0.55).setStroke()
    let rim = NSBezierPath(roundedRect: box.insetBy(dx: s * 0.004, dy: s * 0.004), xRadius: radius, yRadius: radius)
    rim.lineWidth = max(1, s * 0.006)
    rim.stroke()

    // 「小妹」
    let font = NSFont(name: "PingFangTC-Semibold", size: box.width * 0.36) ?? .boldSystemFont(ofSize: box.width * 0.36)
    let textShadow = NSShadow()
    textShadow.shadowColor = NSColor(calibratedRed: 0.35, green: 0.10, blue: 0.45, alpha: 0.45)
    textShadow.shadowBlurRadius = s * 0.012
    textShadow.shadowOffset = NSSize(width: 0, height: -s * 0.006)
    let attrs: [NSAttributedString.Key: Any] = [.font: font, .foregroundColor: NSColor.white, .shadow: textShadow, .kern: box.width * 0.01]
    let str = NSAttributedString(string: "小妹", attributes: attrs)
    let sz = str.size()
    str.draw(at: NSPoint(x: box.midX - sz.width / 2, y: box.midY - sz.height / 2 - box.height * 0.01))

    NSGraphicsContext.restoreGraphicsState()
    return rep.representation(using: .png, properties: [:])!
}

for (base, scales) in [(16, [1, 2]), (32, [1, 2]), (128, [1, 2]), (256, [1, 2]), (512, [1, 2])] {
    for sc in scales {
        let name = sc == 1 ? "icon_\(base)x\(base).png" : "icon_\(base)x\(base)@2x.png"
        try draw(base * sc).write(to: out.appendingPathComponent(name))
    }
}
print("wrote", out.path)
