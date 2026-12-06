// 選單列語音燈：🟢 在聽（講話會送進 Claude）、🟡 啟動中、⚪ 沒在聽。
// 每秒讀 ~/.local/state/voice-front-desk/edge-status.json（listener.py 寫的 state＋pid），pid 不在就當沒在聽。
// 編譯與安裝見 install.sh；launchd 開機自動啟動。
import AppKit

final class App: NSObject, NSApplicationDelegate {
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    let stateLine = NSMenuItem(title: "", action: nil, keyEquivalent: "")
    let path = (NSHomeDirectory() as NSString).appendingPathComponent(".local/state/voice-front-desk/edge-status.json")

    func applicationDidFinishLaunching(_ n: Notification) {
        let menu = NSMenu()
        menu.addItem(stateLine)
        menu.addItem(.separator())
        let show = NSMenuItem(title: "打開紀錄視窗", action: #selector(showLog), keyEquivalent: "")
        show.target = self
        menu.addItem(show)
        item.menu = menu
        refresh()
        Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in self?.refresh() }
    }

    func current() -> String {
        guard let d = FileManager.default.contents(atPath: path),
              let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
              let state = j["state"] as? String, let pid = j["pid"] as? Int,
              state != "off", kill(pid_t(pid), 0) == 0 else { return "off" }
        return state
    }

    func refresh() {
        let s = current()
        let (dot, text): (String, String) = s == "on" ? ("🟢", "語音開啟中：講話會送進 Claude")
            : s == "starting" ? ("🟡", "語音啟動中…") : ("⚪", "語音沒開")
        item.button?.title = dot
        item.button?.toolTip = text
        stateLine.title = text
    }

    @objc func showLog() {
        NSWorkspace.shared.open(URL(fileURLWithPath: "/System/Applications/Utilities/Terminal.app"))
    }
}

let app = NSApplication.shared
let delegate = App()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
