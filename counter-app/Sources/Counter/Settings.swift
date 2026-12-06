import AppKit
import Security
import CounterCore

/// 連線設定：網址存 UserDefaults，金鑰存鑰匙圈。沒設定就連本機（主機 自己用）。
/// 網址與金鑰在儲存前、讀出時都拿掉所有空白與換行（貼上時常被折行）。
enum Settings {
    static let defaultURL = "ws://127.0.0.1:7870/ws"
    private static let service = "com.example.counter"
    /// 鑰匙圈項目的帳號名稱；`COUNTER_KEYCHAIN_ACCOUNT` 可改（測試用，不碰使用者真正的那一筆）。
    private static var account: String {
        ProcessInfo.processInfo.environment["COUNTER_KEYCHAIN_ACCOUNT"].flatMap { $0.isEmpty ? nil : $0 } ?? "voice-gateway-key"
    }
    private static var warnedBadStoredURL = false

    static var serverURL: URL {
        if let env = ProcessInfo.processInfo.environment["COUNTER_SERVER"], let u = sanitizeServerURL(env) { return u }
        if let s = UserDefaults.standard.string(forKey: "serverURL"), !stripAllWhitespace(s).isEmpty {
            if let u = sanitizeServerURL(s) { return u }  // 先前存了帶換行的網址也能自動恢復
            if !warnedBadStoredURL {
                warnedBadStoredURL = true
                logLine("stored serverURL is not a valid ws/wss URL (\(s.count) chars); falling back to \(defaultURL)")
            }
        }
        return URL(string: defaultURL)!
    }

    static var key: String? {
        if let env = ProcessInfo.processInfo.environment["COUNTER_KEY"], !stripAllWhitespace(env).isEmpty { return stripAllWhitespace(env) }
        var out: CFTypeRef?
        let q: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                kSecAttrAccount as String: account, kSecReturnData as String: true]
        guard SecItemCopyMatching(q as CFDictionary, &out) == errSecSuccess, let d = out as? Data,
              let k = String(data: d, encoding: .utf8) else { return nil }
        let clean = stripAllWhitespace(k)
        return clean.isEmpty ? nil : clean
    }

    /// 存的一定是清理過的網址與金鑰。
    static func save(url: String, key: String) {
        let u = stripAllWhitespace(url), k = stripAllWhitespace(key)
        UserDefaults.standard.set(u, forKey: "serverURL")
        let base: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrService as String: service,
                                   kSecAttrAccount as String: account]
        SecItemDelete(base as CFDictionary)
        if !k.isEmpty {
            var add = base; add[kSecValueData as String] = Data(k.utf8)
            SecItemAdd(add as CFDictionary, nil)
        }
    }

    static let wrongKeyMessage = "金鑰錯誤（401）：選單列 → 連線設定… 貼上 主機 的金鑰"

    /// 接通時保存整句錄音（給斷句研究）：預設關閉，App 同意後才送 `record_turns` 給服務。
    static var saveTurnAudio: Bool {
        get { UserDefaults.standard.bool(forKey: "saveTurnAudio") }
        set { UserDefaults.standard.set(newValue, forKey: "saveTurnAudio") }
    }

    /// 有金鑰就帶 X-Counter-Key（Cloudflare 入口用）；明文 ws:// 到外部主機不送金鑰。WebSocket 與紀錄都走這裡。
    static func authorize(_ r: inout URLRequest) {
        if let k = key, isSecure(serverURL) { r.setValue(k, forHTTPHeaderField: "X-Counter-Key") }
    }

    /// 建 WebSocket 請求。`resume`：App 因斷線自己重連（這次啟用之前連上過）時為 true，網址帶 `resume=1`，
    /// 服務就接續同一次啟用；第一次連、使用者停用再啟用時不帶。
    static func request(resume: Bool) -> URLRequest {
        var r = URLRequest(url: webSocketURL(serverURL, resume: resume))
        authorize(&r)
        return r
    }

    /// 金鑰只能走加密連線（wss），或本機 loopback。
    static func isSecure(_ u: URL) -> Bool {
        if u.scheme == "wss" { return true }
        return u.scheme == "ws" && isLoopbackURL(u)
    }

    /// 跳出設定視窗；回傳是否有儲存。只從主執行緒的選單動作呼叫。
    static func prompt() -> Bool {
        var urlText = UserDefaults.standard.string(forKey: "serverURL") ?? ""
        var keyText = key ?? ""
        while true {
            let d = SettingsDialog(url: urlText, key: keyText, saveTurnAudio: saveTurnAudio)
            guard d.run() else { return false }
            urlText = d.urlText; keyText = d.keyText
            let u = stripAllWhitespace(urlText), k = stripAllWhitespace(keyText)
            // 網址有填但不是有效的 ws/wss：說清楚，不儲存。
            if !u.isEmpty, sanitizeServerURL(u) == nil {
                note("網址格式不對，沒有儲存", "網址要長得像 wss://counter-voice-gateway.….workers.dev/ws（必須以 wss:// 或 ws:// 開頭、有主機名）。目前內容是：\n\(u)")
                continue
            }
            // 有金鑰時網址必須是 wss://（或本機）。
            if !k.isEmpty, let parsed = sanitizeServerURL(u), !isSecure(parsed) {
                note("沒有儲存", "有金鑰時網址必須是 wss://（加密）。請改成 wss://…")
                continue
            }
            // 網址空白但有金鑰：多半是忘了貼網址。
            if u.isEmpty, !k.isEmpty {
                let a = NSAlert()
                a.messageText = "網址是空的"
                a.informativeText = "網址留空會連「這台電腦自己」（127.0.0.1），在 遠端機 上通常不是你要的；遠端機 要填 wss://…workers.dev/ws。"
                a.addButton(withTitle: "回去修改"); a.addButton(withTitle: "還是儲存")
                if runAlert(a) == .alertFirstButtonReturn { continue }
            }
            save(url: u, key: k)
            saveTurnAudio = d.saveTurnAudio
            let target = serverURL
            let where_ = isLoopbackURL(target) ? "目前連的是這台本機（\(target.host ?? "127.0.0.1")）" : "連到 \(target.host ?? "?")"
            note("已儲存", "\(where_)，" + (k.isEmpty ? "沒有金鑰。" : "金鑰 \(k.count) 字元。"))
            logLine("settings saved: host=\(target.host ?? "?") loopback=\(isLoopbackURL(target)) keyLength=\(k.count)")
            return true
        }
    }

    private static func note(_ title: String, _ body: String) {
        let a = NSAlert(); a.messageText = title; a.informativeText = body; _ = runAlert(a)
    }
}

/// 有對話視窗時掛在它上面（sheet，跟著視窗、不會被螢幕中央的其他系統視窗擋住），否則用一般的置中視窗；都等使用者按完才回來。
func runAlert(_ a: NSAlert) -> NSApplication.ModalResponse {
    NSApp.activate(ignoringOtherApps: true)
    guard let w = NSApp.windows.first(where: { $0.isVisible && !$0.isMiniaturized && $0.styleMask.contains(.titled) && $0.attachedSheet == nil
                                                && $0.title.hasPrefix("櫃檯小妹") }) else { return a.runModal() }
    var result = NSApplication.ModalResponse.cancel
    a.beginSheetModal(for: w) { r in result = r; NSApp.stopModal() }
    NSApp.runModal(for: a.window)
    return result
}

/// 連線設定的視窗：網址與金鑰都看得到完整內容（多行自動換行），金鑰旁即時顯示字元數與開頭結尾。
/// 金鑰預設遮住（只顯示「48 字元，開頭 ab12…結尾 9f0e」），勾「顯示金鑰」才看全文，也是可換行的多行欄。
private final class SettingsDialog: NSObject, NSTextFieldDelegate {
    private let urlField = NSTextField(wrappingLabelWithString: "")
    private let keyPlain = NSTextField(wrappingLabelWithString: "")
    private let keySecure = NSSecureTextField(frame: .zero)
    private let keyInfo = NSTextField(wrappingLabelWithString: "")
    private let urlInfo = NSTextField(wrappingLabelWithString: "")
    private let show = NSButton(checkboxWithTitle: "顯示金鑰", target: nil, action: nil)
    private let audio = NSButton(checkboxWithTitle: "接通時保存整句錄音（給斷句研究）", target: nil, action: nil)

    init(url: String, key: String, saveTurnAudio: Bool) {
        super.init()
        for f in [urlField, keyPlain] {
            f.isEditable = true; f.isSelectable = true; f.isBezeled = true; f.bezelStyle = .squareBezel
            f.drawsBackground = true; f.backgroundColor = .textBackgroundColor
            f.cell?.wraps = true; f.cell?.isScrollable = false; f.usesSingleLineMode = false
            f.maximumNumberOfLines = 0; f.lineBreakMode = .byCharWrapping
            f.font = .monospacedSystemFont(ofSize: 12, weight: .regular)
            f.delegate = self
        }
        urlField.placeholderString = Settings.defaultURL + "（留空＝連這台本機）"
        urlField.stringValue = url
        keyPlain.stringValue = key
        keySecure.stringValue = key
        keySecure.placeholderString = "金鑰（留空＝不用金鑰）"
        keySecure.delegate = self
        keyPlain.isHidden = true
        for l in [keyInfo, urlInfo] { l.font = .systemFont(ofSize: 11); l.textColor = .secondaryLabelColor }
        show.target = self; show.action = #selector(toggleShow)
        audio.state = saveTurnAudio ? .on : .off
        refresh()
    }

    var urlText: String { urlField.stringValue }
    var keyText: String { show.state == .on ? keyPlain.stringValue : keySecure.stringValue }
    var saveTurnAudio: Bool { audio.state == .on }

    func run() -> Bool {
        let a = NSAlert()
        a.messageText = "連線設定"
        a.informativeText = "在 主機 本機用：兩格都留空。在 遠端機：網址填 wss://…workers.dev/ws，金鑰貼 主機 產生的那串（48 個字元）。貼上時夾帶的空白與換行會自動拿掉。"
        let w: CGFloat = 520
        let box = NSView(frame: NSRect(x: 0, y: 0, width: w, height: 266))
        func label(_ t: String, y: CGFloat) { let l = NSTextField(labelWithString: t); l.font = .boldSystemFont(ofSize: 12); l.frame = NSRect(x: 0, y: y, width: w, height: 16); box.addSubview(l) }
        label("網址", y: 248)
        urlField.frame = NSRect(x: 0, y: 190, width: w, height: 56)      // 約 3 行，長網址會換行，不會被切掉
        urlInfo.frame = NSRect(x: 0, y: 158, width: w, height: 30)
        label("金鑰", y: 140)
        keySecure.frame = NSRect(x: 0, y: 114, width: w - 100, height: 24)
        keyPlain.frame = NSRect(x: 0, y: 82, width: w, height: 56)       // 勾「顯示金鑰」時：多行、全文看得到
        show.frame = NSRect(x: w - 92, y: 116, width: 92, height: 20)
        keyInfo.frame = NSRect(x: 0, y: 30, width: w, height: 46)
        audio.frame = NSRect(x: 0, y: 0, width: w, height: 20)
        for v in [urlField, urlInfo, keySecure, keyPlain, show, keyInfo, audio] as [NSView] { box.addSubview(v) }
        a.accessoryView = box
        a.addButton(withTitle: "儲存"); a.addButton(withTitle: "取消")
        a.window.initialFirstResponder = urlField
        return runAlert(a) == .alertFirstButtonReturn
    }

    @objc private func toggleShow() {
        if show.state == .on { keyPlain.stringValue = keySecure.stringValue } else { keySecure.stringValue = keyPlain.stringValue }
        keyPlain.isHidden = show.state != .on
        keySecure.isHidden = show.state == .on
        refresh()
    }

    func controlTextDidChange(_ n: Notification) { refresh() }

    /// 即時說明：網址清理後長什麼樣、有沒有效；金鑰字元數與開頭結尾（不顯示全文）。
    private func refresh() {
        let u = stripAllWhitespace(urlField.stringValue)
        if u.isEmpty {
            urlInfo.stringValue = "留空：連這台電腦自己（\(Settings.defaultURL)）"
            urlInfo.textColor = .secondaryLabelColor
        } else if let parsed = sanitizeServerURL(u) {
            urlInfo.stringValue = "會連到：\(parsed.host ?? "?")" + (u != urlField.stringValue ? "（已拿掉空白／換行）" : "")
            urlInfo.textColor = .secondaryLabelColor
        } else {
            urlInfo.stringValue = "格式不對：要以 wss:// 或 ws:// 開頭、有主機名"
            urlInfo.textColor = .systemOrange
        }
        let s = keySummary(keyText)
        keyInfo.stringValue = s
        keyInfo.textColor = s.contains("提示") ? .systemOrange : .secondaryLabelColor
    }
}
