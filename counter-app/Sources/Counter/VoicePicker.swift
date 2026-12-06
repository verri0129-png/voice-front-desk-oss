import AppKit
import CounterCore

/// 標題列右側的「人聲」：點了彈出小面板（VoiceQuickPanel），選人聲，點外面才收。
/// 選了就存起來；連上服務時與每次改選時送 {"type":"voice"}。
/// 清單先用內建的，再從服務的 GET /voices 讀最新的（主機 本機與經 Cloudflare 的 遠端機 都讀得到）。
final class VoicePicker: NSObject {
    private let button = NSButton(title: "", target: nil, action: nil)
    private let popover = NSPopover()
    private var voices = builtinVoices
    private var defaultName = builtinDefaultVoice
    private static let key = "voice"
    /// 使用者改選（已存好），App 把它送給服務。
    var onChange: ((String) -> Void)?

    /// 目前選的人聲（存過的，沒存過就用預設）。
    var selected: String {
        let saved = UserDefaults.standard.string(forKey: Self.key)
        return voices.contains { $0.name == saved } ? saved! : defaultName
    }

    /// 放進對話視窗的標題列右側（版面由視窗管：窄時會先藏「人聲」兩字）；面板的內容由 App 給。
    func install(in conversation: ConversationWindow, panel: NSViewController) {
        button.controlSize = .small
        button.font = .systemFont(ofSize: 12)
        button.bezelStyle = .inline
        button.target = self
        button.action = #selector(toggle)
        button.toolTip = "小妹的聲音"
        popover.behavior = .transient  // 點外面才收
        popover.contentViewController = panel
        let label = NSTextField(labelWithString: "人聲")
        label.font = .systemFont(ofSize: 12)
        label.textColor = .secondaryLabelColor
        conversation.setTitlebarTrailing(label: label, control: button)
        retitle()
        load()
    }

    private func retitle() {
        button.title = (voices.first { $0.name == selected }?.label ?? selected) + " ▾"
    }

    @objc private func toggle() {
        if popover.isShown { popover.performClose(nil) } else {
            popover.show(relativeTo: button.bounds, of: button, preferredEdge: .maxY)
        }
    }

    /// 讀服務的最新清單；讀不到就維持內建的。
    func load() {
        guard let url = voicesURL(from: Settings.serverURL) else { return }
        var r = URLRequest(url: url, timeoutInterval: 8)
        r.cachePolicy = .reloadIgnoringLocalAndRemoteCacheData
        Settings.authorize(&r)
        URLSession.shared.dataTask(with: r) { [weak self] data, resp, _ in
            guard let data, (resp as? HTTPURLResponse)?.statusCode == 200, let parsed = parseVoices(data) else { return }
            DispatchQueue.main.async {
                guard let self else { return }
                self.voices = parsed.voices
                self.defaultName = parsed.defaultName
                self.retitle()
                self.onList?()
            }
        }.resume()
    }

    /// 目前的清單（面板的人聲用同一份）。
    var options: [VoiceOption] { voices }
    /// 有了最新清單（GET /voices 讀到）時通知。
    var onList: (() -> Void)?
    /// 在面板選人聲：存起來、送服務。
    func select(_ name: String) {
        guard voices.contains(where: { $0.name == name }) else { return }
        UserDefaults.standard.set(name, forKey: Self.key)
        logLine("voice picked: \(name)")
        retitle()
        onChange?(name)
    }
}


/// 標題列的一個選單（目前是「大腦」組合）：選了存 UserDefaults、交給 onChange 送服務；
/// show(_:) 只改顯示成服務實際在跑的值（不存，下次連上仍送使用者選的）。
final class ChoicePicker<C: ViewChoice> {
    private let popup = NSPopUpButton(frame: NSRect(x: 0, y: 0, width: 110, height: 24), pullsDown: false)
    private let key: String, title: String, tip: String
    private let target = PopupTarget()
    var onChange: (() -> Void)?

    init(key: String, title: String, tip: String) { self.key = key; self.title = title; self.tip = tip }

    var selected: C { C.saved(UserDefaults.standard.string(forKey: key)) }

    func install(in conversation: ConversationWindow) {
        popup.controlSize = .small
        popup.font = .systemFont(ofSize: 12)
        popup.toolTip = tip
        for c in C.allCases {
            popup.addItem(withTitle: c.label)
            popup.lastItem?.representedObject = c.rawValue
        }
        show(selected)
        target.action = { [weak self] in self?.picked() }
        popup.target = target
        popup.action = #selector(PopupTarget.fire)
        let label = NSTextField(labelWithString: title)
        label.font = .systemFont(ofSize: 12)
        label.textColor = .secondaryLabelColor
        conversation.setTitlebarTrailing(label: label, control: popup)
    }

    /// 顯示服務實際在跑的值；跟使用者存的不同就記 log（例如大腦服務沒照選的換）。
    func show(_ c: C) {
        popup.selectItem(at: popup.indexOfItem(withRepresentedObject: c.rawValue))
        if c != selected { logLine("\(key): server runs \(c.rawValue), saved \(selected.rawValue)") }
    }

    /// 改某一項的字（大腦「本機」→「本機（e128-ha）」）。
    func retitle(_ c: C, _ text: String) {
        let i = popup.indexOfItem(withRepresentedObject: c.rawValue)
        if i >= 0, popup.item(at: i)?.title != text { popup.item(at: i)?.title = text }
    }

    private func picked() {
        let v = C.saved(popup.selectedItem?.representedObject as? String)
        UserDefaults.standard.set(v.rawValue, forKey: key)
        logLine("\(key) picked: \(v.rawValue)")
        onChange?()
    }
}

private final class PopupTarget: NSObject {
    var action: (() -> Void)?
    @objc func fire() { action?() }
}
