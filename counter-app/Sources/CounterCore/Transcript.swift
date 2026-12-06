import Foundation

// 對話視窗的純邏輯：對話紀錄、歷史分段合併、日期分隔、逐字顯示的時間表、透明度、字體、捲動跟隨。
// 視窗只負責畫；這裡的規則都有 CoreChecks 檢查。

// MARK: - 對話紀錄

public enum Speaker: String, Equatable {
    case you      // 你說的（語音辨識）
    case typed    // 你打的字
    case her      // 她回的
    case system   // App 或服務的說明（權限、連不上、紀錄暫停…）
}

public struct Entry: Equatable {
    public let id: Int?       // 主機 紀錄的識別碼；剛在這台發生、還沒從歷史讀回來的是 nil
    public let time: Double   // Unix 秒
    public let role: Speaker
    public var text: String
    public let turn: Int?
    /// 這則附的圖片（JPEG），只在這台記憶體裡顯示；主機 的紀錄只存「[圖片]」標籤，不存圖。
    public var images: [Data] = []
    public init(id: Int? = nil, time: Double, role: Speaker, text: String, turn: Int? = nil, images: [Data] = []) {
        self.id = id; self.time = time; self.role = role; self.text = text; self.turn = turn; self.images = images
    }
}

public struct Transcript {
    public private(set) var entries: [Entry] = []
    public var maxEntries: Int
    private var youOpen = false  // 你這句話還在講（服務一段一段送來，要接在同一行）
    private var herBreak = false // 你講完一輪後，她的下一句一定另起一行（服務重啟後 turn 會從 1 重算）
    /// 整體重排（合併歷史、清除、刪掉最舊的）時加一；畫面看到它變了就整份重畫。
    public private(set) var revision = 0
    /// 上次 `markDrawn` 之後，被改過或新加的最前面一則（沒有就是 nil）。逐字顯示時畫面只重畫這一則以後。
    public private(set) var changedFrom: Int?

    public init(maxEntries: Int = 20_000) { self.maxEntries = maxEntries }

    /// 畫面畫完了：之後的改動重新累計。
    public mutating func markDrawn() { changedFrom = nil }

    private mutating func touched(_ i: Int) { changedFrom = min(changedFrom ?? i, i) }

    /// 你說的話：同一輪的片段接在同一行，`endTurn` 後再講才開新的一行；中間夾了她的話也另起一行，不接回上面。
    public mutating func appendYou(_ t: String, at time: Double) {
        if youOpen, let last = entries.last, last.role == .you, last.id == nil {
            entries[entries.count - 1].text += t
        } else {
            entries.append(Entry(time: time, role: .you, text: t)); youOpen = true
        }
        touched(entries.count - 1)
        trim()
    }

    public mutating func endTurn() { youOpen = false; herBreak = true }

    /// 她說的字：同一輪（turn）的接在同一行，不同輪另起一行。
    /// 她講到一半插進你的零碎片段，她的字還是接回原本那行；你講完一輪（`endTurn`）後才一定另起一行。
    /// 只接這場即時內容（沒有 id）的行：從 主機 讀回來的舊行絕不接（服務重啟後 turn 從 0 重算，舊行也可能是 turn 0）。
    /// `continuing`：同一句逐字顯示的後半段（音訊播到一半「…」先到了），一定接回原本那行，不拆成兩個泡泡
    /// （截圖：「…」「…」被拆開）。
    public mutating func appendHer(_ t: String, turn: Int?, at time: Double, continuing: Bool = false) {
        if !herBreak || continuing, let i = entries.lastIndex(where: { $0.id == nil && $0.role == .her && $0.turn == turn }) {
            entries[i].text += t
            touched(i)
        } else {
            entries.append(Entry(time: time, role: .her, text: t, turn: turn)); herBreak = false
            touched(entries.count - 1)
        }
        trim()
    }

    /// 你打的字：自成一行，也算你講完一輪。
    public mutating func appendTyped(_ t: String, at time: Double) {
        entries.append(Entry(time: time, role: .typed, text: t))
        touched(entries.count - 1)
        youOpen = false; herBreak = true
        trim()
    }

    /// 傳附件（圖片／檔案，可附一句話）：文字是「[檔案 名稱] 話」，圖片另外帶著顯示。
    public mutating func appendAttachment(text: String, images: [Data], at time: Double) {
        entries.append(Entry(time: time, role: .typed, text: text, images: images))
        touched(entries.count - 1)
        youOpen = false; herBreak = true
        trim()
    }

    public mutating func appendSystem(_ t: String, at time: Double) {
        entries.append(Entry(time: time, role: .system, text: t))
        touched(entries.count - 1)
        trim()
    }

    public mutating func clear() { entries = []; youOpen = false; herBreak = false; revision += 1 }

    /// 已載入的最舊一則 主機 紀錄（往上捲要更舊的就從它之前要）。有 id 的永遠依 id 排在最前面。
    public var oldestID: Int? { entries.first?.id }

    /// 合併一段從 主機 讀回來的歷史：用 id 去重、依 id 排在前面；這台剛發生的（還沒有 id）留在最後。
    /// 這台已經有即時內容時，歷史裡時間不早於第一則即時內容的略過（那是同一段對話，已經在畫面上了）。
    /// 回傳新加了幾則。
    @discardableResult
    public mutating func mergeHistory(_ page: [Entry]) -> Int {
        let firstLive = entries.first(where: { $0.id == nil && $0.role != .system })?.time
        var seen = Set(entries.compactMap(\.id))
        let fresh = page.filter { e in
            guard let id = e.id, !seen.contains(id) else { return false }
            if let f = firstLive, e.time >= f { return false }
            seen.insert(id)
            return true
        }
        guard !fresh.isEmpty else { return 0 }
        let stored = (entries.filter { $0.id != nil } + fresh).sorted { $0.id! < $1.id! }
        entries = stored + entries.filter { $0.id == nil }
        revision += 1
        return fresh.count
    }

    private mutating func trim() {
        guard entries.count > maxEntries else { return }
        entries.removeFirst(entries.count - maxEntries)
        revision += 1
    }
}

// MARK: - 歷史介面（主機 語音服務的唯讀 HTTP）

/// 往更舊的紀錄翻頁的游標：記「已經取過的最小 id」，跟 Transcript 實際留下幾則無關
///（整頁都被當成「這場已顯示」濾掉時，游標照樣往前，`more` 照服務說的）。
public struct HistoryCursor: Equatable {
    public private(set) var before: Int?   // 下一頁要比它舊；nil = 還沒取過（取最近的）
    public private(set) var more = true    // 主機 上還有更舊的
    public init() {}

    /// 收到一頁後推進。頁裡最小的 id 沒有比游標舊（服務出錯）就當作沒有更多，絕不重讀同一頁。
    public mutating func advance(with page: HistoryPage) {
        guard let oldest = page.entries.compactMap(\.id).min(), before.map({ oldest < $0 }) ?? true else {
            more = false
            return
        }
        before = oldest
        more = page.more
    }
}

public struct HistoryPage: Equatable {
    public let entries: [Entry]
    public let more: Bool  // 還有更舊的
    public init(entries: [Entry], more: Bool) { self.entries = entries; self.more = more }
}

/// 解 `GET /history` 的回應；壞掉的整包回 nil，壞掉的單則略過。
public func parseHistoryPage(_ data: Data) -> HistoryPage? {
    guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
          let raw = obj["entries"] as? [Any] else { return nil }
    let entries: [Entry] = raw.compactMap { item in
        guard let o = item as? [String: Any], let id = o["id"] as? Int, let t = (o["t"] as? NSNumber)?.doubleValue,
              t.isFinite, let r = o["role"] as? String, let role = Speaker(rawValue: r), role != .system,
              let text = o["text"] as? String else { return nil }
        return Entry(id: id, time: t, role: role, text: text, turn: o["turn"] as? Int)
    }
    return HistoryPage(entries: entries, more: obj["more"] as? Bool ?? false)
}

/// 歷史網址：跟 WebSocket 同一台主機，ws→http、wss→https，路徑 /ws 換成 /history。
public func historyURL(from ws: URL, before: Int? = nil, limit: Int = 100) -> URL? {
    guard var c = URLComponents(url: ws, resolvingAgainstBaseURL: false) else { return nil }
    switch c.scheme {
    case "ws": c.scheme = "http"
    case "wss": c.scheme = "https"
    default: return nil
    }
    var path = c.path
    if path.hasSuffix("/ws") { path.removeLast(3) }
    c.path = path + "/history"
    c.queryItems = [URLQueryItem(name: "limit", value: String(limit))] + (before.map { [URLQueryItem(name: "before", value: String($0))] } ?? [])
    return c.url
}

/// 人聲：服務的 GET /voices（主機 本機與經 Cloudflare 的 遠端機 都讀得到；讀不到才用內建清單）。
public struct VoiceOption: Equatable {
    public let name: String
    public let label: String
    public init(name: String, label: String) { self.name = name; self.label = label }
}

/// 跟服務 voices.py 同一份；讀不到 /voices 時用它。
public let builtinVoices = [VoiceOption(name: "sweetb", label: "甜 sweet-b"), VoiceOption(name: "lively", label: "活潑 lively"),
                            VoiceOption(name: "casual", label: "鄰家 casual"), VoiceOption(name: "voicebase", label: "voicebase"),
                            VoiceOption(name: "warm", label: "溫暖 warm"), VoiceOption(name: "anchor", label: "主播 anchor")]
public let builtinDefaultVoice = "sweetb"

public func voicesURL(from ws: URL) -> URL? {
    guard let u = historyURL(from: ws), var c = URLComponents(url: u, resolvingAgainstBaseURL: false) else { return nil }
    c.path = String(c.path.dropLast("/history".count)) + "/voices"; c.queryItems = nil
    return c.url
}

/// /voices 的回應 → (清單, 預設)；格式不對回 nil。
public func parseVoices(_ data: Data) -> (voices: [VoiceOption], defaultName: String)? {
    guard let o = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
          let list = o["voices"] as? [[String: Any]] else { return nil }
    let vs = list.compactMap { d -> VoiceOption? in
        guard let n = d["name"] as? String, let l = d["label"] as? String else { return nil }
        return VoiceOption(name: n, label: l)
    }
    guard !vs.isEmpty else { return nil }
    return (vs, o["default"] as? String ?? vs[0].name)
}

/// App → 服務：換人聲（之後念的句子用新聲音）。
public func encodeVoiceMessage(_ name: String) -> String {
    let d = try! JSONSerialization.data(withJSONObject: ["type": "voice", "name": name])
    return String(decoding: d, as: UTF8.self)
}

/// 標題列「…」選單（ 使用者定）：耳朵 OctoASR、嘴巴固定，兩個選項只差大腦。嘴巴照服務 models 訊息的
/// engine 顯示（嘴巴換成 Fish Drama 3 後，選單還寫死 dots）。
/// e128-ha＝自動（記憶體不夠時服務會暫用 QwenPaw），qwenpaw＝固定 QwenPaw。rawValue 是 brains.json 的名字。
/// 服務的 engine 名稱 → 選單上念給人看的嘴巴名字。
public func mouthName(_ engine: String?) -> String? {
    guard let e = engine, !e.isEmpty else { return nil }
    return ["drama": "Fish Drama 3", "dots": "dots", "breeze": "Breeze"][e] ?? e
}

public enum BrainPreset: String, ViewChoice {
    case e128 = "e128-ha", qwenpaw, gemini, claude
    public static let fallback = BrainPreset.e128
    public var short: String {
        switch self { case .e128: "e128-ha"; case .qwenpaw: "QwenPaw"; case .gemini: "Gemini 雲端"; case .claude: "Claude 雲端" }
    }
    public var label: String { label(mouth: nil) }
    /// mouth：服務 models 訊息的 engine（drama／dots／breeze）；nil＝還不知道，只寫耳朵。
    public func label(mouth: String?) -> String { "\(short)（OctoASR\(mouthName(mouth).map { "＋" + $0 } ?? "")）" }
    /// 選單上的字：照服務實際在跑的大腦（models.local_brain）說明現況；nil＝本機大腦沒回應。
    /// Gemini 雲端：本機大腦卸掉、空出記憶體，本來就沒有本機大腦。
    public func title(localBrain: String?, mouth: String? = nil) -> String {
        if self == .gemini || self == .claude { return label(mouth: mouth) }
        guard let b = localBrain, !b.isEmpty else { return "\(short)（本機大腦沒回應，Gemini 代答）" }
        if self == .e128 && b == BrainPreset.qwenpaw.rawValue { return "e128-ha（記憶體不足，暫用 QwenPaw）" }
        return label(mouth: mouth)
    }
}

/// App → 服務：換大腦組合（服務叫大腦服務換，換好後送 models）。
public func encodePresetMessage(_ p: BrainPreset) -> String {
    let d = try! JSONSerialization.data(withJSONObject: ["type": "preset", "name": p.rawValue])
    return String(decoding: d, as: UTF8.self)
}

/// 服務 → App：選中的組合與實際在跑的大腦（連上時、換組合後送）。認不得的組合是 nil。
public struct ModelsState: Equatable {
    public let preset: BrainPreset?
    public let localBrain: String?
    public let mouth: String?  // 服務的 engine：drama／dots／breeze
    public init(preset: BrainPreset?, localBrain: String?, mouth: String? = nil) {
        self.preset = preset; self.localBrain = localBrain; self.mouth = mouth
    }
}

/// 清除紀錄的網址（POST）。
public func historyClearURL(from ws: URL) -> URL? {
    guard let u = historyURL(from: ws), var c = URLComponents(url: u, resolvingAgainstBaseURL: false) else { return nil }
    c.path += "/clear"; c.queryItems = nil
    return c.url
}

/// 打字最多幾個字（跟服務端 `TYPED_MAX` 一樣，用 Unicode 字元數算，等於 Python 的 len）。
public let typedMaxLength = 2000
public func typedLength(_ s: String) -> Int { s.unicodeScalars.count }

/// App → 服務：打字訊息。
/// App → 服務：附件。圖片是 JPEG（base64）、檔案是抽出來的文字；text 空字串＝只傳不問（她先不回答）。
public struct OutgoingFile: Equatable {
    public let name: String
    public let text: String
    public init(name: String, text: String) { self.name = name; self.text = text }
}

public func encodeAttachMessage(images: [Data], files: [OutgoingFile], text: String) -> String {
    let obj: [String: Any] = [
        "type": "attach",
        "images": images.map { ["mime": "image/jpeg", "data": $0.base64EncodedString()] },
        "files": files.map { ["name": $0.name, "text": $0.text] },
        "text": text,
    ]
    let d = (try? JSONSerialization.data(withJSONObject: obj)) ?? Data()
    return String(decoding: d, as: UTF8.self)
}

/// 紀錄與畫面上的標籤（跟服務端 attachment_label 同格式）。
public func attachmentLabel(imageCount: Int, fileNames: [String], text: String) -> String {
    (Array(repeating: "[圖片]", count: imageCount) + fileNames.map { "[檔案 \($0)]" } + (text.isEmpty ? [] : [text]))
        .joined(separator: " ")
}

/// 經 Cloudflare 的 WebSocket 一則訊息上限 1 MiB；附件總量（base64 後）留在這以下。
public let attachMessageBudget = 900 * 1024
/// 檔案抽出的文字最多帶多少字（跟服務端 ATTACH_FILE_CHARS 一樣）。
public let attachFileChars = 40_000

/// App → 服務：工作欄右鍵「問小妹」選的那一列。她先記著不回答，接下來用說的或打字問都知道在講哪一項。
public func encodeAskContextMessage(_ text: String) -> String {
    let d = (try? JSONSerialization.data(withJSONObject: ["type": "ask_context", "text": text])) ?? Data()
    return String(decoding: d, as: UTF8.self)
}

public func encodeTypedMessage(_ text: String) -> String {
    let d = (try? JSONSerialization.data(withJSONObject: ["type": "text", "text": text])) ?? Data()
    return String(decoding: d, as: UTF8.self)
}

/// App → 服務：接通工作欄的一列（不經模型）。
public func encodeConnectMessage(id: String) -> String {
    let d = (try? JSONSerialization.data(withJSONObject: ["type": "connect", "id": id], options: .sortedKeys)) ?? Data()
    return String(decoding: d, as: UTF8.self)
}

/// App → 服務：掛斷（不經模型）。
public func encodeHangupMessage() -> String {
    let d = (try? JSONSerialization.data(withJSONObject: ["type": "hangup"])) ?? Data()
    return String(decoding: d, as: UTF8.self)
}

/// App → 服務：接通時要不要存整句錄音（預設關）。
public func encodeRecordingMessage(enabled: Bool) -> String {
    let d = (try? JSONSerialization.data(withJSONObject: ["type": "record_turns", "enabled": enabled])) ?? Data()
    return String(decoding: d, as: UTF8.self)
}

// MARK: - 日期與匯出

/// 兩則之間要不要畫日期分隔線（換日了，或這是第一則）。
public func needsDateDivider(previous: Double?, current: Double, calendar: Calendar = .current) -> Bool {
    guard let p = previous else { return true }
    return !calendar.isDate(Date(timeIntervalSince1970: p), inSameDayAs: Date(timeIntervalSince1970: current))
}

/// 泡泡的標示：同一人連續的泡泡只在第一個標名字（跨日分隔線後重標）；
/// 同一人、同一分鐘、連續的泡泡只在最後一個標時間（像 LINE）。系統訊息不是泡泡，各自標。
public struct BubbleMarks: Equatable {
    public let showName: Bool
    public let showTime: Bool
    public init(showName: Bool, showTime: Bool) { self.showName = showName; self.showTime = showTime }
}

public func bubbleMarks(_ entries: [Entry], calendar: Calendar = .current) -> [BubbleMarks] {
    func minute(_ t: Double) -> Int { Int((t + Double(calendar.timeZone.secondsFromGMT())) / 60) }
    return entries.indices.map { i in
        let e = entries[i]
        if e.role == .system { return BubbleMarks(showName: false, showTime: true) }
        let prev = i > 0 ? entries[i - 1] : nil
        let next = i + 1 < entries.count ? entries[i + 1] : nil
        let newDay = needsDateDivider(previous: prev?.time, current: e.time, calendar: calendar)
        let showName = prev == nil || prev!.role != e.role || newDay
        let runEnds = next == nil || next!.role != e.role || minute(next!.time) != minute(e.time)
            || needsDateDivider(previous: e.time, current: next!.time, calendar: calendar)
        return BubbleMarks(showName: showName, showTime: runEnds)
    }
}

/// 拿掉漢字（含全形標點）之間的單一空白：語音辨識常把中文一字一字隔開。英文字之間的空白保留。
public func tightenCJKSpacing(_ s: String) -> String {
    s.replacingOccurrences(of: "(?<=[\\p{Han}，。？！、；：「」…～])\\s(?=[\\p{Han}，。？！、；：「」…～])",
                           with: "", options: .regularExpression)
}

/// 右邊（使用者）還是左邊（小妹）。
public func isRightSide(_ r: Speaker) -> Bool { r == .you || r == .typed }

public func speakerLabel(_ r: Speaker) -> String {
    switch r {
    case .you: return "你"
    case .typed: return "你（打字）"
    case .her: return "小妹"
    case .system: return "系統"
    }
}

/// 匯出成純文字：每天一行日期，每則「時:分 誰：內容」。
public func exportText(_ entries: [Entry], timeZone: TimeZone = .current) -> String {
    var cal = Calendar(identifier: .gregorian); cal.timeZone = timeZone
    let day = DateFormatter(); day.calendar = cal; day.timeZone = timeZone; day.dateFormat = "yyyy-MM-dd"
    let hm = DateFormatter(); hm.calendar = cal; hm.timeZone = timeZone; hm.dateFormat = "HH:mm"
    var out = "", prev: Double? = nil
    for e in entries {
        if needsDateDivider(previous: prev, current: e.time, calendar: cal) {
            out += (out.isEmpty ? "" : "\n") + "── \(day.string(from: Date(timeIntervalSince1970: e.time))) ──\n"
        }
        out += "\(hm.string(from: Date(timeIntervalSince1970: e.time))) \(speakerLabel(e.role))：\(e.text)\n"
        prev = e.time
    }
    return out
}

// MARK: - 逐字顯示、透明度、字體

/// 第 i 個字在排程後幾秒出現：從開始播放起，在播放時間的 90% 內平均顯示（跟瀏覽器版一樣）。
public func typingOffsets(count: Int, start: Double, duration: Double) -> [Double] {
    guard count > 0 else { return [] }
    return (0..<count).map { start + duration * 0.9 * Double($0) / Double(count) }
}

/// 逐字顯示進行到 `elapsed` 秒時，應該已經出現幾個字（跟 `typingOffsets` 同一條時間線；每個畫面更新時問一次）。
public func revealedCount(count: Int, start: Double, duration: Double, elapsed: Double) -> Int {
    guard count > 0, elapsed >= start else { return 0 }
    let span = duration * 0.9
    guard span > 0 else { return count }
    return min(count, Int(((elapsed - start) / span * Double(count) + 1e-9).rounded(.down)) + 1)
}

/// 視窗背景的霧度（設定鍵仍叫 windowOpacity）：0%–100%。0＝透明的玻璃（沒有額外的模糊、沒有色，後面的畫面看得清楚；
/// 視窗那片玻璃還在，而且整片都折射（`GlassRefraction`），不只邊緣一圈——要的）；
/// 30% 起模糊全開，越往右壓一層越厚的深／淺色。壞值（NaN、沒設定）回預設 50%。
public let backgroundOpacityRange: ClosedRange<Double> = 0.0...1.0
/// 這個霧度以上模糊全開；以下模糊和色一起淡掉，到 0 只剩透明的玻璃。
public let blurFullOpacity: Double = 0.3
public let defaultBackgroundOpacity: Double = 0.5
public func clampOpacity(_ v: Double?) -> Double {
    guard let v, v.isFinite else { return defaultBackgroundOpacity }
    return min(max(v, backgroundOpacityRange.lowerBound), backgroundOpacityRange.upperBound)
}

/// 霧度 → 模糊上面那層深色（深色模式）／白色（淺色模式）有多不透明。最透時幾乎不壓色，顏色才透得出來。
public func backdropTintAlpha(opacity: Double, dark: Bool) -> Double {
    let o = clampOpacity(opacity)
    let t = max(0, o - blurFullOpacity) / (1 - blurFullOpacity)
    return (dark ? 0.03 + 0.67 * pow(t, 1.3) : 0.08 + 0.72 * pow(t, 1.2)) * backdropBlurAlpha(opacity: o)
}

/// 霧度 → 背景模糊那層的不透明度：30% 以上 1，往 0 線性淡掉。
public func backdropBlurAlpha(opacity: Double) -> Double { min(1, clampOpacity(opacity) / blurFullOpacity) }

/// 霧度 → 視窗那片折射玻璃自己的模糊半徑（點）。0 是 0.6（後面的字讀得出來），到 30% 是 12。
/// 模糊那層在 30% 以下是半透明地疊上來的；玻璃自己不跟著糊的話，會看到「清楚的字」跟「糊掉的字」兩個影子疊在一起。
public func windowGlassSoftness(opacity: Double) -> Double { 0.6 + 11.4 * backdropBlurAlpha(opacity: opacity) }

/// 霧度 → 玻璃片後面那塊色（泡泡、輸入列、膠囊）的不透明度要乘多少：30% 以上照原樣，往 0 淡到一半。
/// 霧度低時色太厚，泡泡會像一塊平的色、看不出玻璃；強調鈕（深色字）不乘。
public func glassFillScale(opacity: Double) -> Double { 0.5 + 0.5 * backdropBlurAlpha(opacity: opacity) }

/// 霧度 → 日期、系統訊息、輸入框提示底下那塊小霧墊有多濃（1＝全有，0＝拿掉）。
/// 霧度低時後面的畫面是清楚的，小字要靠墊子才讀得到；霧度高時整片已經糊成色塊，墊子反而像多出來的標籤。
/// 15% 以下全有，往上淡掉，50% 以上沒有。
public func nameplatePadAlpha(opacity: Double) -> Double { min(1, max(0, (0.5 - clampOpacity(opacity)) / 0.35)) }

// MARK: - 整片視窗的折射

/// 視窗那片玻璃怎麼折後面的畫面：視窗裡某一點（點數，原點在左上）看到的，是後面畫面上偏移 (dx, dy) 那一點。
/// 系統玻璃只折邊緣那一圈；要整片都有，所以三層疊起來：
/// - 邊：最外面 `rimWidth` 點是磨圓的邊，後面的畫面在這裡被擠窄；
/// - 鼓：從那裡一路緩緩放到中線（整片是微微鼓起的透鏡，畫面略微放大）。兩軸各算各的，角落不會有摺痕；
/// - 波：很淺的長波，中間也不是平的——後面的直線到哪裡都有一點彎（手工玻璃的樣子）。
/// 偏移永遠不超過 `maxOffset`。
public enum GlassRefraction {
    /// 玻璃是一塊邊緣磨圓、中間微微鼓起的厚片。離邊 `rimWidth` 點的地方內拉最多（`bulge` 點）：
    /// 從邊到那裡是磨圓的邊，後面的畫面被擠窄（最多約三分之一寬）；再往裡慢慢放掉，到中線歸零，畫面被微微放大。
    /// 邊上內拉是 0，所以玻璃裡外的畫面在邊線上接得起來，也不會取樣到視窗外面。
    public static let bulge = 30.0, rimWidth = 40.0
    /// 小片的玻璃（泡泡、輸入列、膠囊）是同一種形狀縮小：邊窄一點、鼓得淺一點，沒有波（那麼小一片上波只是整片平移）。
    public static let pillBulge = 8.0, pillRim = 10.0
    public static let bulgeFullHalf = 320.0   // 短邊的一半不到 320 點時鼓得淺一點（小視窗不要擠成一團）
    public static let ripple = 1.8, rippleLength = 300.0
    /// 偏移的上限（點）；折射圖用它當滿刻度。
    public static let maxOffset = 64.0

    /// 離邊 t 點的地方往裡拉多少（≥ 0）。
    static func edgePull(_ t: Double, half: Double, pill: Bool = false) -> Double {
        let rim = pill ? min(pillRim, half * 0.45) : min(rimWidth, half / 3)
        // 小片：放掉的那一段很短，內拉不能超過它的三成，取樣點才會一路往前（不鏡射）
        let peak = pill ? min(pillBulge, 0.3 * (half - rim)) : bulge * min(1, half / bulgeFullHalf)
        if t < rim { let u = t / rim; return peak * u * u * (3 - 2 * u) }
        let k = max(0, 1 - (t - rim) / max(1, half - rim))
        return peak * k * k
    }

    public static func offset(x: Double, y: Double, width w: Double, height h: Double, pill: Bool = false) -> (dx: Double, dy: Double) {
        let half = max(1, min(w, h) / 2)
        var dx = x < w / 2 ? edgePull(max(0, x), half: half, pill: pill) : -edgePull(max(0, w - x), half: half, pill: pill)
        var dy = y < h / 2 ? edgePull(max(0, y), half: half, pill: pill) : -edgePull(max(0, h - y), half: half, pill: pill)
        if pill { return (dx, dy) }
        let k = 2 * Double.pi / rippleLength
        dx += ripple * (sin(y * k + 1.3 * sin(x * k * 0.37)) + 0.5 * sin((x + y) * k * 0.61 + 2))
        dy += ripple * (sin(x * k * 0.83 + 1.1 * sin(y * k * 0.41) + 1) + 0.5 * sin((x - y) * k * 0.53))
        return (max(-maxOffset, min(maxOffset, dx)), max(-maxOffset, min(maxOffset, dy)))
    }

    /// 偏移 → 折射圖一個色版的值（16 位元）：0 偏移在正中間，±`maxOffset` 在兩端；正的偏移值比較大
    /// （系統的 displacementMap 濾鏡，實測：取樣點 = 原位置 +（值 − 0.5）× 幅度；橫向往右為正、直向往上為正）。
    public static func mapValue(_ offset: Double) -> UInt16 {
        UInt16((max(0, min(1, 0.5 + offset / (2 * maxOffset))) * 65535).rounded())
    }

    /// 整張折射圖：`cols`×`rows` 格、由上到下，每格 RGBA 各 16 位元——R＝橫向偏移、G＝直向偏移（反號）、B 與 A 全滿（折過的畫面完全蓋掉原本的）。
    /// 圖比視窗粗（幾點一格）沒關係，偏移是平滑的，系統會內插。
    public static func map(width: Double, height: Double, cols: Int, rows: Int, pill: Bool = false) -> [UInt16] {
        guard cols > 0, rows > 0 else { return [] }
        var px = [UInt16](repeating: 65535, count: cols * rows * 4)
        for r in 0..<rows {
            for c in 0..<cols {
                let o = offset(x: (Double(c) + 0.5) / Double(cols) * width, y: (Double(r) + 0.5) / Double(rows) * height, width: width, height: height, pill: pill)
                px[(r * cols + c) * 4] = mapValue(o.dx)
                px[(r * cols + c) * 4 + 1] = mapValue(-o.dy)  // 濾鏡的直向是往上為正，跟我們（往下為正）相反
            }
        }
        return px
    }
}

// MARK: - 泡泡顏色

public struct RGBA: Equatable {
    public let r, g, b, a: Double
    public init(_ r: Double, _ g: Double, _ b: Double, _ a: Double) { self.r = r; self.g = g; self.b = b; self.a = a }
    /// 相對亮度（0 黑–1 白），用來決定上面的圖示用深色還是白色。
    public var luminance: Double { 0.2126 * r + 0.7152 * g + 0.0722 * b }
}

/// 「泡泡顏色」的一個選項：你的泡泡與強調色（送出、↓ 最新、啟用）用的色相；`rgb` 是 nil 就是無色玻璃。
public struct BubblePreset: Equatable {
    public let id: String, label: String
    public let rgb: [Double]?
}

public let bubblePresets: [BubblePreset] = [
    BubblePreset(id: "clear", label: "無色玻璃", rgb: nil),
    BubblePreset(id: "mist", label: "霧藍", rgb: [0.36, 0.60, 0.98]),
    BubblePreset(id: "lavender", label: "薰衣草", rgb: [0.62, 0.52, 0.98]),
    BubblePreset(id: "rose", label: "玫瑰", rgb: [0.98, 0.45, 0.62]),
    BubblePreset(id: "mint", label: "薄荷", rgb: [0.30, 0.82, 0.68]),
    BubblePreset(id: "amber", label: "琥珀", rgb: [0.98, 0.68, 0.26]),
]
public let defaultBubblePresetID = "mist"

/// 存起來的選項 → 選項；沒存過或認不得就用預設。
public func bubblePreset(id: String?) -> BubblePreset {
    bubblePresets.first { $0.id == id } ?? bubblePresets.first { $0.id == defaultBubblePresetID }!
}

/// 泡泡的底色（塗在玻璃上）。小妹永遠是中性的玻璃；你的泡泡只加一層淡淡的色，
/// 兩邊同一種玻璃、亮度接近，只差一點色相（對比不能強）。
public func bubbleFill(_ p: BubblePreset, right: Bool, dark: Bool) -> RGBA {
    guard right else { return RGBA(1, 1, 1, dark ? 0.07 : 0.42) }
    guard let c = p.rgb else { return RGBA(1, 1, 1, dark ? 0.14 : 0.62) }  // 無色：只比小妹亮一階
    return RGBA(c[0], c[1], c[2], dark ? 0.30 : 0.26)
}

/// 強調色（送出鍵、↓ 最新、啟用）：跟泡泡同一個色相、飽和一點；無色玻璃時是白（深色模式）或近黑（淺色模式）。
public func accentColor(_ p: BubblePreset, dark: Bool) -> RGBA {
    guard let c = p.rgb else { return dark ? RGBA(0.94, 0.94, 0.96, 1) : RGBA(0.13, 0.13, 0.15, 1) }
    let k = dark ? 0.92 : 0.74
    return RGBA(c[0] * k, c[1] * k, c[2] * k, 1)
}

/// 強調色上面的圖示／字用深色（true）還是白色：底色亮就用深色。
public func accentGlyphIsDark(_ p: BubblePreset, dark: Bool) -> Bool { accentColor(p, dark: dark).luminance > 0.6 }

// MARK: - 外觀設定（檢視選單；存 UserDefaults 的是 rawValue）

/// 選單裡「幾選一」的設定：存起來的字串認不得（或沒存過）就用 `fallback`。
public protocol ViewChoice: RawRepresentable, CaseIterable, Equatable where RawValue == String {
    static var fallback: Self { get }
    var label: String { get }
}
extension ViewChoice {
    public static func saved(_ id: String?) -> Self { id.flatMap(Self.init(rawValue:)) ?? fallback }
}

/// 外觀風格：新＝系統玻璃（顏色放在玻璃後面）；舊＝自己畫的立體玻璃（保留到使用者說可以拿掉）。
public enum LookStyle: String, ViewChoice {
    case glass, classic
    public static let fallback = LookStyle.glass
    public var label: String { self == .glass ? "新（系統玻璃）" : "舊" }
}

/// 泡泡材質（只在新風格有意義）：玻璃，或半透明的實色。
public enum BubbleMaterial: String, ViewChoice {
    case glass, solid
    public static let fallback = BubbleMaterial.glass
    public var label: String { self == .glass ? "玻璃" : "實色" }
}

/// 視窗的淺／深色：跟隨系統，或固定一種。
public enum AppearanceChoice: String, ViewChoice {
    case system, light, dark
    public static let fallback = AppearanceChoice.system
    public var label: String {
        switch self {
        case .system: return "跟隨系統"
        case .light: return "淺色"
        case .dark: return "深色"
        }
    }
}

/// 新風格的顏色。每個色同時放在玻璃「後面」（一塊半透明色，視窗不是 key 時靠它）與玻璃的 `tintColor`（視窗是 key 時靠它）；
/// 實色泡泡就是那塊色本身。
public struct GlassPaint: Equatable {
    /// 中性玻璃後面的色（標題列膠囊、輸入列、迴紋針、不能按的送出鍵）。
    public let control: RGBA
    /// 小妹、你的泡泡。
    public let her: RGBA, you: RGBA
    /// 強調鈕後面的色（「↓ 最新」、可以按的「啟用」、可以送出時的送出鍵）。
    public let accent: RGBA
    /// 強調鈕上面的字用深色（true）還是白色。
    public let accentTextIsDark: Bool
}

public func glassPaint(_ p: BubblePreset, material: BubbleMaterial, dark: Bool) -> GlassPaint {
    let control = dark ? RGBA(0, 0, 0, 0.24) : RGBA(1, 1, 1, 0.50)
    let her: RGBA, you: RGBA
    switch material {
    case .glass:  // 兩邊同一種玻璃，只差後面那塊色
        her = control
        if let c = p.rgb {
            // 深色模式的字是白的：顏色壓暗到白字讀得清楚（視窗是 key 時玻璃上的顏色比較亮、比較飽和）；
            // 本來就亮的色相（薄荷、琥珀）壓得多一點。
            let k = dark ? min(1, 0.36 / RGBA(c[0], c[1], c[2], 1).luminance) : 1
            you = RGBA(c[0] * k, c[1] * k, c[2] * k, dark ? 0.80 : 0.50)
        } else {
            you = dark ? RGBA(0, 0, 0, 0.50) : RGBA(0.55, 0.55, 0.55, 0.45)  // 無色：只比小妹深一階
        }
    case .solid:
        her = RGBA(1, 1, 1, dark ? 0.13 : 0.78)
        if let c = p.rgb {
            let k = dark ? min(1, 0.6 / RGBA(c[0], c[1], c[2], 1).luminance) : 1  // 薄荷、琥珀在深色模式壓暗一點（白字）
            you = RGBA(c[0] * k, c[1] * k, c[2] * k, dark ? 0.62 : 0.45)  // 淺色再淡，霧藍跟薰衣草就分不出來
        }
        else { you = dark ? RGBA(1, 1, 1, 0.30) : RGBA(0.2, 0.2, 0.2, 0.16) }  // 無色：只比小妹亮／暗一階（白字還讀得到）
    }
    // 強調鈕：亮的顏色配深色字（控制中心「開著」的樣子），視窗在不在最前面都讀得清楚；
    // 無色是白玻璃配深色字（深色模式）或黑玻璃配白字（淺色模式）。
    let accent = p.rgb.map { RGBA($0[0], $0[1], $0[2], 0.80) } ?? (dark ? RGBA(1, 1, 1, 0.80) : RGBA(0, 0, 0, 0.80))
    return GlassPaint(control: control, her: her, you: you, accent: accent, accentTextIsDark: p.rgb != nil || dark)
}

/// 對話字體大小：11–32 點，預設 15；Cmd+加減號一次 2 點。
public let fontSizeRange: ClosedRange<Double> = 11...32
public let defaultFontSize: Double = 15
public func clampFontSize(_ v: Double?) -> Double {
    guard let v, v.isFinite else { return defaultFontSize }
    return min(max(v, fontSizeRange.lowerBound), fontSizeRange.upperBound)
}

// MARK: - 捲動：新句子一律在底部，預設跟著捲到最新；使用者往上捲才暫停

/// 內容比視窗矮時，文字要往下推多少才會貼在視窗底部（像字幕條）。
public func bottomAlignedOffset(contentHeight: Double, viewportHeight: Double) -> Double {
    max(0, viewportHeight - contentHeight)
}

/// 看得到的下緣離內容底部不到 `tolerance` 點就算在底部（觸控板慣性常停在差 1、2 點的位置）。
public func isAtBottom(visibleMaxY: Double, documentHeight: Double, tolerance: Double = 8) -> Bool {
    documentHeight - visibleMaxY <= tolerance
}

/// 捲到頂（離頂端不到 `tolerance`）就該去要更舊的一段。
public func isNearTop(visibleMinY: Double, tolerance: Double = 40) -> Bool { visibleMinY <= tolerance }

public struct ScrollFollow: Equatable {
    public private(set) var following = true
    public let tolerance: Double
    public init(tolerance: Double = 8) { self.tolerance = tolerance }

    /// 使用者自己捲動後呼叫：離開底部就暫停跟隨，捲回底部就恢復。
    public mutating func userScrolled(visibleMaxY: Double, documentHeight: Double) {
        following = isAtBottom(visibleMaxY: visibleMaxY, documentHeight: documentHeight, tolerance: tolerance)
    }
    /// 同上，但知道上一個位置：只要往上捲（且不是底部捲過頭的回彈）就立刻暫停跟隨，不等超過容差；
    /// 否則觸控板一開始每次只動幾點，還在容差內，下次重畫又被拉回底部，等於捲不上去。往下捲回容差內才恢復。
    public mutating func userScrolled(visibleMaxY: Double, documentHeight: Double, previousVisibleMaxY: Double) {
        let movedUp = visibleMaxY < previousVisibleMaxY - 0.25
        if movedUp && visibleMaxY < documentHeight - 0.5 {
            following = false
        } else if !movedUp && isAtBottom(visibleMaxY: visibleMaxY, documentHeight: documentHeight, tolerance: tolerance) {
            following = true
        }
    }
    /// 按「↓ 最新」。
    public mutating func jumpToLatest() { following = true }
    /// 暫停跟隨時才顯示「↓ 最新」。
    public var showsJumpButton: Bool { !following }
}

/// 上面插入了 `addedHeight` 高的舊內容後，要把捲動位置往下移多少才能讓眼前的字不動。
public func anchoredScrollY(oldY: Double, addedHeight: Double) -> Double { oldY + max(0, addedHeight) }

// MARK: 動態（等她回覆的「•••」、麥克風音量、滑動）

/// 「小妹正在想」的 ••• 什麼時候亮。
/// 打字／附件送出：馬上亮。用說的：最後一段辨識文字之後安靜 `speechPause` 秒才亮（你還在講就不亮）。
/// 她的第一個字出現、這一輪結束、停用或斷線：熄。等超過 `timeout` 秒沒下文也熄（不會一直掛著）。
public struct ReplyWait: Equatable {
    public let speechPause: Double, timeout: Double
    private var showAt: Double?
    public init(speechPause: Double = 0.8, timeout: Double = 30) { self.speechPause = speechPause; self.timeout = timeout }

    public mutating func typedSent(at now: Double) { showAt = now }
    public mutating func youHeard(at now: Double) { showAt = now + speechPause }
    /// 她出字了，或這一輪結束、停用、斷線。
    public mutating func clear() { showAt = nil }

    public func visible(at now: Double) -> Bool {
        guard let s = showAt else { return false }
        return now >= s && now < s + timeout
    }
}

/// 麥克風音量（RMS，0…1）→ 音量條的高度（0…1）。對數刻度：底噪以下是 0，正常說話大約 0.5–0.9。
public func micLevel(rms: Float, floor: Float = 0.006, ceiling: Float = 0.15) -> Double {
    guard rms.isFinite, rms > floor else { return 0 }
    let v = (log10(Double(rms)) - log10(Double(floor))) / (log10(Double(ceiling)) - log10(Double(floor)))
    return min(1, max(0, v))
}

/// 音量條每一根的高度：最近幾次音量由右往左流過去（最新的在最右邊），中間的條比較高。
public func meterBars(history: [Double], count: Int = 5) -> [Double] {
    guard count > 0 else { return [] }
    let mid = Double(count - 1) / 2
    return (0..<count).map { i in
        let h = history.count - count + i  // 第 i 根用的是哪一次的音量
        let v = h >= 0 ? history[h] : 0
        let shape = 1 - 0.45 * abs(Double(i) - mid) / max(mid, 1)  // 兩邊矮一點
        return min(1, max(0, v)) * shape
    }
}

/// 動畫與逐格更新要跟螢幕要的更新率範圍：跑滿這台螢幕的最高更新率（遠端機 的 100 Hz、主機 的 240 Hz 都一樣寫法，不寫死）。
/// 讀不到或離譜的值（0、NaN、低於 24）當 60。動畫的長度一律用秒算，所以不同更新率下時間一樣長，只是格數不同。
public func frameRateRange(screenMaxFPS: Double?) -> (minimum: Double, maximum: Double, preferred: Double) {
    let v = screenMaxFPS ?? 0
    let top = v.isFinite && v >= 24 ? v : 60
    return (min(60, top), top, top)
}

/// 對話欄（對話紀錄、附件列、輸入列）最寬多少點：視窗再寬（全螢幕）也不會把泡泡拉到兩邊、中間空一大片。
public let conversationMaxWidth: Double = 760

/// 可用寬度 `available` 裡，對話欄放哪裡：不超過 `maxWidth`、置中、兩邊留白一樣寬；窄視窗就是整個寬度（跟以前一樣）。
public func conversationColumn(available: Double, maxWidth: Double = conversationMaxWidth) -> (x: Double, width: Double) {
    let w = min(max(0, available), maxWidth)
    return (((max(0, available) - w) / 2).rounded(.down), w)
}

/// 新內容讓畫面位移 `delta` 點時，滑動動畫從多遠開始（太遠的只滑最後一段，不會整頁飛過去）。
public func glideStart(delta: Double, viewport: Double) -> Double {
    let cap = max(60, viewport * 0.6)
    return min(cap, max(-cap, delta))
}
