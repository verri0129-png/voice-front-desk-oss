import Foundation
import CounterCore

/// 讀 主機 存的對話紀錄（唯讀 HTTP，跟 WebSocket 分開，所以只看紀錄不會變成作用中的裝置）。
/// 網址與金鑰跟連線設定同一組：本機 http://127.0.0.1:7870/history；遠端機 經 Cloudflare https://…/history。
enum History {
    struct Failure: Error, CustomStringConvertible {
        let description: String
    }

    private static func request(_ url: URL, method: String = "GET") -> URLRequest {
        var r = URLRequest(url: url, timeoutInterval: 15)
        r.httpMethod = method
        r.cachePolicy = .reloadIgnoringLocalAndRemoteCacheData  // 遠端機 不留任何對話文字在硬碟（含 URL 快取）
        Settings.authorize(&r)
        return r
    }

    /// 不寫磁碟快取的 session。
    private static let session: URLSession = {
        let c = URLSessionConfiguration.ephemeral
        c.urlCache = nil
        return URLSession(configuration: c)
    }()

    private static func explain(_ status: Int) -> String {
        switch status {
        case 401: return Settings.wrongKeyMessage
        case 404: return "主機 的語音服務還不支援讀紀錄（404）：需要更新並重啟 主機 的服務"
        default: return "主機 回應 \(status)"
        }
    }

    /// 連線錯誤或非 200 → 說明；成功回 nil。
    private static func failure(_ err: Error?, _ resp: URLResponse?) -> Failure? {
        if let err { return Failure(description: "連不上 主機（\(err.localizedDescription)）") }
        if let h = resp as? HTTPURLResponse, h.statusCode != 200 { return Failure(description: explain(h.statusCode)) }
        return nil
    }

    /// 取一段：`before` = nil 取最近的；結果在主執行緒回呼。
    static func fetch(before: Int?, limit: Int = 100, done: @escaping (Result<HistoryPage, Failure>) -> Void) {
        guard let url = historyURL(from: Settings.serverURL, before: before, limit: limit) else {
            done(.failure(Failure(description: "連線設定的網址不是 ws:// 或 wss://"))); return
        }
        session.dataTask(with: request(url)) { data, resp, err in
            let r: Result<HistoryPage, Failure>
            if let f = failure(err, resp) { r = .failure(f) }
            else if let data, let page = parseHistoryPage(data) { r = .success(page) }
            else { r = .failure(Failure(description: "主機 回的紀錄格式看不懂")) }
            DispatchQueue.main.async { done(r) }
        }.resume()
    }

    /// 清除 主機 上的全部紀錄。
    static func clear(done: @escaping (Failure?) -> Void) {
        guard let url = historyClearURL(from: Settings.serverURL) else { done(Failure(description: "網址不對")); return }
        var r = request(url, method: "POST")
        r.setValue("1", forHTTPHeaderField: "X-Counter-Clear")  // 主機 擋掉沒有這個標頭的清除（防跨站請求）
        session.dataTask(with: r) { _, resp, err in
            let f = failure(err, resp)
            DispatchQueue.main.async { done(f) }
        }.resume()
    }
}
