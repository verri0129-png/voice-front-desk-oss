import AppKit
import CounterCore
import PDFKit
import UniformTypeIdentifiers

/// 待送出的附件（迴紋針、拖進視窗、⌘V 貼上）。圖片存成 JPEG；檔案存抽出的文字。
struct PendingAttachment {
    enum Kind {
        case image(Data)
        case file(name: String, text: String)
    }
    let kind: Kind
    let name: String
    let thumbnail: NSImage
}

/// 讀檔、轉檔、壓縮。Gemini Live 看得懂 JPEG（實測）；PDF 不收，所以先抽文字。
enum AttachmentLoader {
    static let maxImages = 4
    static let maxEdge: CGFloat = 1536

    /// 從檔案網址讀；回傳讀到的附件與看不懂的檔名（給提示用）。
    static func load(urls: [URL]) -> (items: [PendingAttachment], rejected: [String]) {
        var items: [PendingAttachment] = [], rejected: [String] = []
        for url in urls {
            if let a = load(url: url) { items.append(a) } else { rejected.append(url.lastPathComponent) }
        }
        return (items, rejected)
    }

    static func load(url: URL) -> PendingAttachment? {
        let type = UTType(filenameExtension: url.pathExtension) ?? .data
        let name = url.lastPathComponent
        if type.conforms(to: .image), let img = NSImage(contentsOf: url) { return image(img, name: name) }
        if type.conforms(to: .pdf), let doc = PDFDocument(url: url), let text = doc.string, !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return file(name: name, text: text, icon: NSWorkspace.shared.icon(forFile: url.path))
        }
        if type.conforms(to: .text) || type.conforms(to: .sourceCode) || type.conforms(to: .json) || type.conforms(to: .commaSeparatedText)
            || ["md", "markdown", "log", "yaml", "yml", "toml", "ini", "swift", "py", "ts", "js", "sh"].contains(url.pathExtension.lowercased()) {
            for enc in [String.Encoding.utf8, .utf16, String.Encoding(rawValue: CFStringConvertEncodingToNSStringEncoding(CFStringEncoding(CFStringEncodings.big5.rawValue))), .ascii] {
                if let text = try? String(contentsOf: url, encoding: enc), !text.isEmpty {
                    return file(name: name, text: text, icon: NSWorkspace.shared.icon(forFile: url.path))
                }
            }
        }
        return nil
    }

    static func image(_ img: NSImage, name: String = "圖片") -> PendingAttachment? {
        guard let jpg = jpeg(img, maxEdge: maxEdge, quality: 0.82) else { return nil }
        return PendingAttachment(kind: .image(jpg), name: name, thumbnail: img)
    }

    static func file(name: String, text: String, icon: NSImage) -> PendingAttachment {
        let cut = text.count > attachFileChars ? String(text.prefix(attachFileChars)) + "\n…（檔案太長，後面沒有帶）" : text
        return PendingAttachment(kind: .file(name: name, text: cut), name: name, thumbnail: icon)
    }

    /// 剪貼簿：檔案網址優先，其次是圖片資料（截圖 ⌘⇧⌃4 之後 ⌘V）。
    static func load(pasteboard pb: NSPasteboard) -> (items: [PendingAttachment], rejected: [String])? {
        if let urls = pb.readObjects(forClasses: [NSURL.self], options: [.urlReadingFileURLsOnly: true]) as? [URL], !urls.isEmpty {
            return load(urls: urls)
        }
        if let imgs = pb.readObjects(forClasses: [NSImage.self]) as? [NSImage], !imgs.isEmpty {
            return (imgs.compactMap { image($0) }, [])
        }
        return nil
    }

    /// 縮到最長邊 maxEdge 再轉 JPEG。
    static func jpeg(_ img: NSImage, maxEdge: CGFloat, quality: CGFloat) -> Data? {
        guard let cg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else { return nil }
        let w = CGFloat(cg.width), h = CGFloat(cg.height)
        let scale = min(1, maxEdge / max(w, h))
        let size = NSSize(width: max(1, (w * scale).rounded()), height: max(1, (h * scale).rounded()))
        guard let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(size.width), pixelsHigh: Int(size.height),
                                         bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
                                         colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0) else { return nil }
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
        NSColor.white.setFill(); NSRect(origin: .zero, size: size).fill()  // 透明背景（PNG 截圖）給白底，JPEG 沒有透明
        NSGraphicsContext.current?.imageInterpolation = .high
        NSImage(cgImage: cg, size: NSSize(width: w, height: h)).draw(in: NSRect(origin: .zero, size: size))
        NSGraphicsContext.restoreGraphicsState()
        return rep.representation(using: .jpeg, properties: [.compressionFactor: quality])
    }

    /// 送出前把圖片壓到總量預算內（經 Cloudflare 一則訊息上限 1 MiB；base64 會再大 1/3）。
    static func fit(images: [Data], fileBytes: Int) -> [Data]? {
        let budget = attachMessageBudget * 3 / 4 - fileBytes - 8 * 1024
        guard budget > 0, !images.isEmpty else { return images.isEmpty ? [] : nil }
        if images.reduce(0, { $0 + $1.count }) <= budget { return images }
        let each = budget / images.count
        var out: [Data] = []
        for d in images {
            guard let img = NSImage(data: d) else { return nil }
            var edge = maxEdge, q: CGFloat = 0.7, best: Data?
            for _ in 0..<8 {
                best = jpeg(img, maxEdge: edge, quality: q)
                if let b = best, b.count <= each { break }
                if q > 0.45 { q -= 0.12 } else { edge *= 0.8 }
            }
            guard let b = best, b.count <= each else { return nil }
            out.append(b)
        }
        return out
    }

    /// 迴紋針：選檔（圖片、PDF、文字檔）。
    static func pickFiles(for window: NSWindow, done: @escaping ([URL]) -> Void) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = true
        panel.canChooseDirectories = false
        panel.allowedContentTypes = [.image, .pdf, .text, .sourceCode, .json, .commaSeparatedText]
        panel.message = "選圖片、PDF 或文字檔給小妹看"
        panel.beginSheetModal(for: window) { r in if r == .OK { done(panel.urls) } }
    }
}
