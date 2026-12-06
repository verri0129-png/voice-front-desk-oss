import AppKit
import UserNotifications
import CounterCore

/// 系統通知：只有「連不上／斷線／出錯」三類，而且只在視窗最小化或 App 在背景時發。
/// 一次斷線只通知一次（連上後才重新計算）。使用者沒允許通知時什麼都不做（視窗內訊息與標題照樣有）。
final class Notifier {
    enum Kind: String { case unreachable = "連不上 主機", disconnected = "斷線了", error = "出錯了" }

    private var notifiedThisOutage = false
    private var asked = false
    private let available = Bundle.main.bundleIdentifier != nil && Bundle.main.bundleURL.pathExtension == "app"

    /// 連上了：下次斷線可以再通知。
    func connected() { notifiedThisOutage = false }

    func notify(_ kind: Kind, _ body: String, inBackground: Bool) {
        logLine("notify? kind=\(kind.rawValue) background=\(inBackground) already=\(notifiedThisOutage) available=\(available)")
        guard available, inBackground, !notifiedThisOutage else { return }
        notifiedThisOutage = true
        let center = UNUserNotificationCenter.current()
        let post = {
            let c = UNMutableNotificationContent()
            c.title = "櫃檯小妹：" + kind.rawValue
            c.body = body
            center.add(UNNotificationRequest(identifier: "counter-\(kind)", content: c, trigger: nil)) { err in
                logLine("notification posted kind=\(kind.rawValue) error=\(err.map { describe($0) } ?? "none")")
            }
        }
        if asked { post(); return }
        asked = true
        center.requestAuthorization(options: [.alert, .sound]) { ok, err in  // 第一次需要時才問
            logLine("notification permission granted=\(ok) error=\(err.map { describe($0) } ?? "none")")
            if ok { post() }
        }
    }
}
