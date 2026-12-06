import Foundation

// 標題列的 context 用量、斷線重連的網址、右邊「工作」欄的純邏輯。畫面只負責畫；這裡的規則都有 CoreChecks 檢查。

// MARK: - context 用量

/// 圓環的顏色：一般；超過 80% 橘；超過 95% 紅。
public enum UsageLevel: Equatable { case normal, high, critical }

extension ServerMessage.Usage {
    /// 佔用比例（0…1）。
    public var fraction: Double { min(1, max(0, Double(contextTokens) / Double(limit))) }
    /// 「50%」。無條件捨去：還沒滿就不會寫 100%。
    /// 用整數算：浮點數 0.29×100＝28.999… 會被捨成 28%。
    public var percentText: String { "\(min(100, max(0, contextTokens) * 100 / limit))%" }
    public var level: UsageLevel { fraction > 0.95 ? .critical : (fraction > 0.80 ? .high : .normal) }
}

/// 千分位（不跟著系統的地區設定變）：131072 → 「131,072」。
public func groupedThousands(_ n: Int) -> String {
    let digits = String(abs(n))
    var out = ""
    for (i, ch) in digits.enumerated() {
        if i > 0, (digits.count - i) % 3 == 0 { out.append(",") }
        out.append(ch)
    }
    return (n < 0 ? "-" : "") + out
}

/// 「45 秒」「12 分 5 秒」「1 小時 3 分」。
public func durationText(seconds: Double) -> String {
    let s = seconds.isFinite ? Int(min(max(0, seconds), 3_153_600_000)) : 0  // 上限 100 年：服務送來超大的數也不會讓 Int 當掉
    if s < 60 { return "\(s) 秒" }
    if s < 3600 { return s % 60 == 0 ? "\(s / 60) 分" : "\(s / 60) 分 \(s % 60) 秒" }
    return (s % 3600) / 60 == 0 ? "\(s / 3600) 小時" : "\(s / 3600) 小時 \((s % 3600) / 60) 分"
}

/// 點開用量膠囊看到的幾行字。
public struct UsageDetail: Equatable {
    public let tokens: String     // 「已用 65,536／上限 131,072 token」
    public let percent: String    // 「佔 50%」「佔 50%（估算）」
    public let duration: String   // 「這次啟用連了 12 分 5 秒」
    public let explanation: String
}

public let usageExplanation = "同一次啟用內她記得的內容；停用再啟用會從頭開始。"

/// `usage` nil＝啟用了但服務還沒給數字（她回完一輪才有）；`sessionSeconds` nil＝還沒連上。
public func usageDetail(_ usage: ServerMessage.Usage?, sessionSeconds: Double?) -> UsageDetail {
    let duration = sessionSeconds.map { "這次啟用連了 " + durationText(seconds: $0) } ?? "這次啟用還沒連上"
    guard let u = usage else {
        return UsageDetail(tokens: "還沒有數字", percent: "她回完一輪才會有", duration: duration, explanation: usageExplanation)
    }
    return UsageDetail(tokens: "已用 \(groupedThousands(u.contextTokens))／上限 \(groupedThousands(u.limit)) token",
                       percent: "佔 " + u.percentText + (u.estimated ? "（估算）" : ""),
                       duration: duration, explanation: usageExplanation)
}

// MARK: - 連線網址：斷線自動重連帶 resume=1

/// App 因斷線自己重連（同一次啟用、之前連上過）時帶 `resume=1`，服務就接續同一次啟用（她不失憶）。
/// 第一次連、使用者停用再啟用時不帶，網址裡原本就有的 `resume` 也拿掉。其他 query 原樣保留（不重新編碼）。
public func webSocketURL(_ base: URL, resume: Bool) -> URL {
    guard var c = URLComponents(url: base, resolvingAgainstBaseURL: false) else { return base }
    var items = (c.percentEncodedQueryItems ?? []).filter { $0.name != "resume" }
    if resume { items.append(URLQueryItem(name: "resume", value: "1")) }
    c.percentEncodedQueryItems = items.isEmpty ? nil : items
    return c.url ?? base
}

// MARK: - 工作欄：GET /work

/// 一列的狀態圖示。
public enum WorkKind: String, Equatable {
    case running        // 在跑：橘色走路小人
    case waiting        // 等你回答：橘色舉手外框
    case done           // 做完：綠色比讚
    case idle           // 閒置：灰色 ZZZ
    case githubProblem  // GitHub 有問題（CI 沒過）：紅色舉手外框
    case githubOpen     // GitHub 只是還沒合併／沒關：橘色舉手外框
}

/// 一列的類別：Orca 工人；其餘（主機養的、RC／App 開的、終端機裡的）都是 Claude 對話；舊資料沒 host 就不標。
public func workCategory(_ host: String) -> String {
    host.isEmpty ? "" : host == "orca" ? "Orca" : "Claude"
}

public struct WorkSnapshot: Equatable {
    public struct Session: Equatable {
        public let id: String, name: String, detail: String
        public let group: WorkKind  // running／waiting／done／idle
        public let mine: Bool       // 小妹派的
        public let tag: String      // 清理標籤：「可封存」「重複」；空＝沒有
        public let url: URL?        // 點這一列打開的對話（只收 rowLink 認得的網址）
        public let folder: String   // 對話的資料夾（同一個專案的列收成一組）
        public let no: Int?         // 工作列編號；舊伺服器沒有這個欄位
        public let host: String     // session_host／orca／rc／other；舊伺服器沒有這個欄位
        public let canSend: Bool    // 可以原話直送；舊伺服器沒有這個欄位時當 true（不亂標「只能念」）
        public var category: String { workCategory(host) }
        public init(id: String, name: String, group: WorkKind, detail: String = "", mine: Bool = false, tag: String = "", url: URL? = nil,
                    folder: String = "", no: Int? = nil, host: String = "", canSend: Bool = true) {
            self.id = id; self.name = name; self.group = group; self.detail = detail; self.mine = mine; self.tag = tag; self.url = url
            self.folder = folder; self.no = no; self.host = host; self.canSend = canSend
        }
    }
    public struct Item: Equatable {  // 一個 PR 或 issue
        public let repo: String, number: Int, title: String
        public let checks: String?   // PR 才有：pass／fail／pending／none
        public init(repo: String, number: Int, title: String, checks: String? = nil) {
            self.repo = repo; self.number = number; self.title = title; self.checks = checks
        }
    }
    public struct GitHub: Equatable {
        public let ok: Bool
        public let prs: [Item], issues: [Item]
        public let error: String?
        public init(ok: Bool, prs: [Item] = [], issues: [Item] = [], error: String? = nil) {
            self.ok = ok; self.prs = prs; self.issues = issues; self.error = error
        }
    }
    public let sessions: [Session]
    public let sessionsOK: Bool    // false＝這份是舊的，或服務讀不到 `claude agents`
    public let github: GitHub?     // nil＝服務還沒查到
    public init(sessions: [Session], sessionsOK: Bool = true, github: GitHub? = nil) {
        self.sessions = sessions; self.sessionsOK = sessionsOK; self.github = github
    }
}

/// 解 `GET /work` 的回應；整包壞掉回 nil，壞掉或不認得的單列略過。
public func parseWork(_ data: Data) -> WorkSnapshot? {
    guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
          let raw = obj["sessions"] as? [Any] else { return nil }
    let groups: [String: WorkKind] = ["running": .running, "waiting": .waiting, "done": .done, "idle": .idle]
    let sessions: [WorkSnapshot.Session] = raw.compactMap { item in
        guard let o = item as? [String: Any], let g = (o["group"] as? String).flatMap({ groups[$0] }) else { return nil }
        let name = (o["name"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        return .init(id: o["id"] as? String ?? "", name: name.isEmpty ? "（沒有名字）" : name, group: g,
                     detail: oneLine(o["detail"] as? String ?? ""), mine: o["mine"] as? Bool ?? false,
                     tag: oneLine(o["cleanup"] as? String ?? ""), url: rowLink(o["url"] as? String),
                     folder: o["folder"] as? String ?? "",
                     no: o["no"] as? Int,
                     host: (o["host"] as? String ?? "").lowercased(),
                     canSend: o["can_send"] as? Bool ?? true)  // 舊伺服器：沒有 can_send 就不標「只能念」
    }
    func items(_ any: Any?, pr: Bool) -> [WorkSnapshot.Item] {
        (any as? [Any] ?? []).compactMap { item in
            guard let o = item as? [String: Any], let repo = o["repo"] as? String, let n = o["number"] as? Int else { return nil }
            return .init(repo: repo, number: n, title: oneLine(o["title"] as? String ?? ""), checks: pr ? (o["checks"] as? String ?? "none") : nil)
        }
    }
    let github = (obj["github"] as? [String: Any]).map { g in
        WorkSnapshot.GitHub(ok: g["ok"] as? Bool ?? false, prs: items(g["prs"], pr: true), issues: items(g["issues"], pr: false),
                            error: g["error"] as? String)
    }
    return WorkSnapshot(sessions: sessions, sessionsOK: obj["sessions_ok"] as? Bool ?? true, github: github)
}

/// 列上能點開的網址：只收 https 的 claude.ai（對話）與 github.com（PR、issue），其餘一律不開。
public func rowLink(_ s: String?) -> URL? {
    guard let s, let u = URL(string: s), u.scheme == "https", let h = u.host?.lowercased(),
          ["claude.ai", "github.com"].contains(h), u.user == nil, u.port == nil else { return nil }
    return u
}

/// 換行、連續空白收成一個空白（每列的名字與說明都只有一行）。
private func oneLine(_ s: String) -> String {
    s.split(whereSeparator: { $0.isWhitespace || $0.isNewline }).joined(separator: " ")
}

/// 工作清單的網址：跟 WebSocket 同一台主機，ws→http、wss→https，路徑 /ws 換成 /work。
public func workURL(from ws: URL) -> URL? {
    guard let u = historyURL(from: ws), var c = URLComponents(url: u, resolvingAgainstBaseURL: false) else { return nil }
    c.path = String(c.path.dropLast("/history".count)) + "/work"; c.queryItems = nil
    return c.url
}

// MARK: - 工作欄：分段與每一列

/// 對話一段（照資料夾排，）、GitHub 一段。
public enum WorkSectionID: String, CaseIterable, Equatable { case sessions, github }

public struct WorkRow: Equatable {
    public let key: String     // 這一列是誰（輪詢更新時同一列沿用同一個畫面元件，走路的小人不會重頭走）
    public let kind: WorkKind
    public let name: String
    public let detail: String
    public var tag: String = ""   // 名字右邊的小標籤（可封存、可關掉、重複）
    public var url: URL? = nil    // nil＝這一列不能點
    public var sessionID = ""     // 對話的短 id；GitHub 列是空的
    public var ask = ""           // 右鍵「問小妹」放進輸入框的開頭（說清楚是哪一列，她才查得到）
    public var project = ""       // 屬於哪個專案（資料夾或 repo）：同一段裡同專案兩列以上收成一組
    public var no: Int?           // 工作列編號；沒有就畫不出來（舊伺服器）
    public var host = ""          // session_host／orca／rc／other
    public var canSend = true     // false：只能念，不能接通

    /// 「Orca」「Claude」；舊伺服器沒有 host 時是空字串。
    public var category: String { workCategory(host) }
    public var numberText: String { no.map(String.init) ?? "" }
    public var sendNote: String { canSend ? "" : "只能念" }
    /// 名字前面的小字：「3 Claude 只能念」。
    public var labelPrefix: String { [numberText, category, sendNote].filter { !$0.isEmpty }.joined(separator: " ") }

    /// 點這一列實際打開的網址：對話在 Claude App 打開（claude://code/session_…）；可封存的照舊開網頁版
    /// （使用者要在網頁上封存，）；GitHub 開網頁。
    public var openURL: URL? {
        guard let url, tag != "可封存", url.host?.lowercased() == "claude.ai",
              url.path.hasPrefix("/code/session_"), url.query == nil, url.fragment == nil else { return url }
        let id = url.path.dropFirst("/code/".count)
        guard id.dropFirst("session_".count).allSatisfy({ $0.isASCII && ($0.isLetter || $0.isNumber) }), id.count > "session_".count
        else { return url }
        return URL(string: "claude://code/\(id)")
    }


    /// 右鍵「複製」：名字、說明，各一行。
    public var copyText: String { [name, detail].filter { !$0.isEmpty }.joined(separator: "\n") }

    public init(key: String, kind: WorkKind, name: String, detail: String, tag: String = "", url: URL? = nil, sessionID: String = "", ask: String = "",
                project: String = "", no: Int? = nil, host: String = "", canSend: Bool = true) {
        self.key = key; self.kind = kind; self.name = name; self.detail = detail; self.tag = tag; self.url = url; self.sessionID = sessionID
        self.ask = ask; self.project = project; self.no = no; self.host = host; self.canSend = canSend
    }
}

public struct WorkSection: Equatable {
    public let id: WorkSectionID
    public let title: String   // 「在跑」
    public let count: Int?     // 標題後面的數量；GitHub 不標
    public let rows: [WorkRow]
    public let note: String?   // 沒有列、只有一行說明（GitHub 查不到）
    /// 分段標題：「在跑  2」「GitHub」。
    public var heading: String { count.map { "\(title)  \($0)" } ?? title }

    /// 要畫的順序：有專案的列都收進該專案的組（排在該專案第一列出現的位置），只有一列也一樣——
    /// 不然單列會排在上一個收起的組底下，看起來像那組的。沒有專案的列照原順序。
    public var entries: [WorkEntry] {
        var byProject: [String: [WorkRow]] = [:]
        for r in rows where !r.project.isEmpty { byProject[r.project, default: []].append(r) }
        var seen: Set<String> = [], out: [WorkEntry] = []
        for r in rows {
            if let g = byProject[r.project] {
                if seen.insert(r.project).inserted {
                    out.append(.group(WorkFolderGroup(key: "\(id.rawValue):\(r.project)", title: r.project, rows: g)))
                }
            } else {
                out.append(.row(r))
            }
        }
        return out
    }
}

/// 一組同專案的列：標題「…」，可以展開收合。
/// 不標數量：「…」會被看成另一個叫這名字的資料夾。
public struct WorkFolderGroup: Equatable {
    public let key: String     // 「idle:my-project」：收合狀態記在這個 key 上
    public let title: String
    public let rows: [WorkRow]
    public var heading: String { title }
    /// 預設收起：裡面沒有在跑、也沒有等你回答的（要你處理的不藏起來）。
    public var foldedByDefault: Bool { !rows.contains { $0.kind == .running || $0.kind == .waiting } }
}

public enum WorkEntry: Equatable { case row(WorkRow), group(WorkFolderGroup) }

/// 預設收合的分段：沒有。服務只送有清理標籤的閒置對話（可封存／可關掉／重複），列數少，直接展開。
public let workCollapsedByDefault: Set<WorkSectionID> = []

/// 對話資料夾 → 專案名：worktree（…/<repo>/.claude/worktrees/<name>）算回它的 repo，其餘取最後一層資料夾名。
public func workProject(folder: String) -> String {
    var f = folder.trimmingCharacters(in: .whitespacesAndNewlines)
    for marker in ["/.claude/worktrees/", "/.worktrees/"] {
        if let r = f.range(of: marker) { f = String(f[..<r.lowerBound]) }
    }
    while f.hasSuffix("/") { f.removeLast() }
    let last = f.split(separator: "/").last.map(String.init) ?? ""
    return last == "~" ? "" : last
}

/// PR 的 CI 狀態 → 白話。
public func checksText(_ checks: String?) -> String {
    switch checks {
    case "fail": return "CI 沒過"
    case "pending": return "CI 還在跑"
    case "pass": return "CI 通過"
    default: return ""
    }
}

/// 一份工作清單 → 要畫的分段（對話、GitHub）。空的分段不出現；全空回 `[]`。
/// 對話照資料夾排（同一個資料夾分在「…」和「…」兩處，看不懂）：
/// 最急的資料夾在前（有等你回答的 > 在跑 > 做完 > 可清理，同級照服務給的順序），資料夾裡也照這個順序。
public func workSections(_ s: WorkSnapshot) -> [WorkSection] {
    var used: [String: Int] = [:]
    func unique(_ key: String) -> String {  // 服務沒給 id、或兩列同一個 id：加序號，不讓兩列共用一個畫面元件
        used[key, default: 0] += 1
        return used[key]! == 1 ? key : "\(key)#\(used[key]!)"
    }
    func join(_ parts: [String]) -> String { parts.filter { !$0.isEmpty }.joined(separator: "・") }
    var out: [WorkSection] = []
    let rank: [WorkKind: Int] = [.waiting: 0, .running: 1, .done: 2, .idle: 3]
    func rowRank(_ x: WorkSnapshot.Session) -> Int { (rank[x.group] ?? 4) * 2 + (x.tag.isEmpty ? 1 : 0) }  // 同狀態有標籤的先
    let indexed = Array(s.sessions.enumerated())
    var best: [String: (rank: Int, first: Int)] = [:]  // 每個資料夾最急的一列與第一次出現的位置
    for (i, x) in indexed {
        let p = workProject(folder: x.folder), key = p.isEmpty ? "#\(i)" : p
        let b = best[key]
        best[key] = (min(b?.rank ?? .max, rowRank(x)), b?.first ?? i)
    }
    func folder(_ i: Int, _ x: WorkSnapshot.Session) -> (Int, Int) {
        let p = workProject(folder: x.folder)
        let b = best[p.isEmpty ? "#\(i)" : p]!
        return (b.rank, b.first)
    }
    let ordered = indexed.sorted { a, b in
        let fa = folder(a.offset, a.element), fb = folder(b.offset, b.element)
        if fa != fb { return fa < fb }
        let ra = rowRank(a.element), rb = rowRank(b.element)
        return ra != rb ? ra < rb : a.offset < b.offset
    }.map(\.element)
    let rows = ordered.map {
        WorkRow(key: unique("s:" + ($0.id.isEmpty ? $0.group.rawValue + ":" + $0.name : $0.id)), kind: $0.group, name: $0.name,
                detail: join([$0.mine ? "小妹派的" : "", $0.detail]), tag: $0.tag, url: $0.url, sessionID: $0.id,
                ask: "關於工作欄的對話「\($0.name)」：", project: workProject(folder: $0.folder),
                no: $0.no, host: $0.host, canSend: $0.canSend)
    }
    if !rows.isEmpty { out.append(WorkSection(id: .sessions, title: "對話", count: rows.count, rows: rows, note: nil)) }
    if let g = s.github {
        func name(_ i: WorkSnapshot.Item) -> String { (i.repo.split(separator: "/").last.map(String.init) ?? i.repo) + " #\(i.number)" }
        // 有問題的（CI 沒過）排前面；狀態寫在說明最前面（說明過長截尾時，狀態還看得到）
        let prs = g.prs.map { p in
            WorkRow(key: unique("pr:\(p.repo)#\(p.number)"), kind: p.checks == "fail" ? .githubProblem : .githubOpen, name: name(p),
                    detail: join([checksText(p.checks), "未合併", p.title]), url: rowLink("https://github.com/\(p.repo)/pull/\(p.number)"),
                    ask: "關於 GitHub \(p.repo) 的 PR #\(p.number)「\(p.title)」：", project: p.repo.split(separator: "/").last.map(String.init) ?? p.repo)
        }
        let issues = g.issues.map { i in
            WorkRow(key: unique("issue:\(i.repo)#\(i.number)"), kind: .githubOpen, name: name(i), detail: join(["未關", i.title]),
                    url: rowLink("https://github.com/\(i.repo)/issues/\(i.number)"), ask: "關於 GitHub \(i.repo) 的 issue #\(i.number)「\(i.title)」：",
                    project: i.repo.split(separator: "/").last.map(String.init) ?? i.repo)
        }
        let rows = prs.filter { $0.kind == .githubProblem } + prs.filter { $0.kind != .githubProblem } + issues
        if !g.ok {
            let why = g.error?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            out.append(WorkSection(id: .github, title: "GitHub", count: nil, rows: [], note: why.isEmpty ? "GitHub 現在查不到" : why))
        } else if !rows.isEmpty {
            out.append(WorkSection(id: .github, title: "GitHub", count: nil, rows: rows, note: nil))
        }
    }
    return out
}

// MARK: - 工作欄：輪詢的結果與要顯示的說明

/// 一次 `GET /work` 的結果。
public enum WorkFetch: Equatable {
    case ok(WorkSnapshot)
    case unavailable       // 404：這台連的入口沒有這條路（另一台 Mac 經 Cloudflare，轉發還沒做）
    case failed(String)    // 連不上、金鑰錯、服務出錯、格式看不懂：白話原因
}

/// HTTP 的結果 → `WorkFetch`。`status` nil＝連線本身失敗。
public func workFetch(status: Int?, data: Data?) -> WorkFetch {
    guard let status else { return .failed("連不到工作清單") }
    switch status {
    case 200: return data.flatMap(parseWork).map(WorkFetch.ok) ?? .failed("工作清單的格式看不懂")
    case 404: return .unavailable
    case 401: return .failed("金鑰不對，看不到工作清單")
    default: return .failed("工作清單讀不到（主機 回應 \(status)）")
    }
}

/// 下一次隔幾秒再抓：平常 5 秒；這台沒有這條路（404）就不用一直問，每分鐘看一次有沒有開通。
public func workPollDelay(after r: WorkFetch) -> Double { r == .unavailable ? 60 : 5 }

/// 工作欄現在該顯示什麼：最近一份清單、它是什麼時候的、最近一次抓取出了什麼問題。
public struct WorkBoard: Equatable {
    public private(set) var snapshot: WorkSnapshot?
    public private(set) var updatedAt: Double?   // 這份清單是什麼時候抓到的（Unix 秒）
    public private(set) var problem: String?     // 最近一次抓取失敗的原因；成功就清掉
    public private(set) var unavailable = false  // 404
    public init() {}

    /// 收到一次結果。失敗時保留上一份清單；404 連上一份也不留（這台本來就看不到）。
    public mutating func apply(_ r: WorkFetch, at now: Double) {
        switch r {
        case .ok(let s): snapshot = s; updatedAt = now; problem = nil; unavailable = false
        case .unavailable: snapshot = nil; updatedAt = nil; problem = nil; unavailable = true
        case .failed(let why): problem = why; unavailable = false
        }
    }

    /// 換了連線設定：之前那台的清單不留。
    public mutating func reset() { self = WorkBoard() }

    public var sections: [WorkSection] { snapshot.map(workSections) ?? [] }

    /// 沒有清單可畫時，放在面板裡的那一行字；有清單（要畫分段）是 nil。
    public var message: String? {
        if unavailable { return "這台看不到工作清單" }
        guard let s = snapshot else { return problem ?? "讀取中…" }
        return workSections(s).isEmpty ? "現在沒有工作" : nil
    }

    /// 欄底的一行小字：抓取失敗但還留著上一份（註明那是幾點的）、或服務說這份不是最新的。`time` 把 Unix 秒寫成「23:41」。
    public func footnote(time: (Double) -> String) -> String? {
        guard snapshot != nil else { return nil }  // 沒有清單時原因已經寫在面板裡
        if let p = problem { return p + (updatedAt.map { "・顯示 \(time($0)) 的" } ?? "") }
        return snapshot?.sessionsOK == false ? "清單可能不是最新的" : nil
    }
}

// MARK: - 工作欄：版面

/// 工作欄預設寬度；使用者可以拖它的左緣調整，範圍 workPanelWidthRange。
public let workPanelWidth: Double = 222
public let workPanelWidthRange: ClosedRange<Double> = 200...480
/// 工作欄出現時視窗寬度裡不屬於對話欄的部分（對話欄左邊留白 14＋兩欄間距 18＋工作欄＋右邊留白 10）。
public func workPanelReserve(_ width: Double = workPanelWidth) -> Double { 14 + 18 + width + 10 }
/// 對話欄至少要留這麼寬，工作欄才出現（再窄就自動收起）。
public let workPanelMinColumn: Double = 420

public func workPanelFits(windowWidth: Double, panelWidth: Double = workPanelWidth) -> Bool {
    windowWidth - workPanelReserve(panelWidth) >= workPanelMinColumn
}

/// 拖工作欄左緣得到的寬度：限在範圍內，而且不擠掉對話欄的 420（視窗太窄時至少留範圍下限）。
public func clampWorkPanelWidth(_ w: Double, windowWidth: Double) -> Double {
    let room = windowWidth - workPanelReserve(0) - workPanelMinColumn
    return max(workPanelWidthRange.lowerBound, min(w, workPanelWidthRange.upperBound, room))
}

/// 工作欄實際有沒有出現：使用者開著（檢視 → 顯示工作欄），而且視窗夠寬。
public func workPanelShown(enabled: Bool, windowWidth: Double, panelWidth: Double = workPanelWidth) -> Bool {
    enabled && workPanelFits(windowWidth: windowWidth, panelWidth: panelWidth)
}

/// 「檢視 → 顯示工作欄」的勾選與按下去做什麼。
/// 開著也看得到：打勾，按了關掉。開著但視窗太窄被自動收起：畫「–」，按了把視窗拉寬（設定值不變）。關著：不勾，按了打開（視窗太窄就順便拉寬）。
public enum WorkPanelMenu: Equatable {
    case shown, collapsed, off
    public init(enabled: Bool, windowWidth: Double, panelWidth: Double = workPanelWidth) {
        self = !enabled ? .off : (workPanelFits(windowWidth: windowWidth, panelWidth: panelWidth) ? .shown : .collapsed)
    }
    /// 按下去之後，設定值（顯示工作欄）是開還是關。
    public var enabledAfterClick: Bool { self != .shown }
}
