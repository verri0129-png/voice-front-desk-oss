import Foundation

// MARK: - 協定（服務 → App）

public enum ServerMessage: Equatable {
    case ready
    case you(String)
    case ai(String)
    case audio(Audio)
    case stop(ep: Int)
    case turnEnd
    case reply(text: String, turn: Int?)  // 打字那一輪：她只回文字，不出聲
    case notice(String)                   // 服務的系統訊息（例如「紀錄暫時無法儲存」）
    case usage(Usage)                     // 每輪結束送一次：她這次啟用的 context 用了多少
    case open(URL)                        // 使用者叫她打開某個對話：在這台打開（對話開 Claude App，可封存的開網頁）
    case error(String)
    case models(ModelsState)              // 選中的大腦組合與實際在跑的大腦（標題列「大腦」選單照它顯示）
    case switchboard(SwitchboardState)    // 總機：待命／接通中（上方顯示「接通中：X」與掛斷鈕）
    case unknown

    public struct Audio: Equatable {
        public let ep: Int
        public let text: String
        public let sampleRate: Int
        public let pcm: Data  // int16 little-endian 單聲道
        public let turn: Int? // 同一輪回答的句子字幕排在同一行
        public init(ep: Int, text: String, sampleRate: Int, pcm: Data, turn: Int? = nil) {
            self.ep = ep; self.text = text; self.sampleRate = sampleRate; self.pcm = pcm; self.turn = turn
        }
    }

    /// context 用量（`{"type":"usage","context_tokens":…,"limit":…,"estimated":…,"session_s":…}`）。
    public struct Usage: Equatable {
        public let contextTokens: Int      // 目前佔用的 token
        public let limit: Int              // 模型的輸入上限
        public let estimated: Bool         // 這一輪模型沒給數字，是服務估的
        public let sessionSeconds: Double  // 這次啟用開始到送出這則的秒數（斷線自動接續時不歸零）
        public init(contextTokens: Int, limit: Int, estimated: Bool = false, sessionSeconds: Double = 0) {
            self.contextTokens = contextTokens; self.limit = limit; self.estimated = estimated; self.sessionSeconds = sessionSeconds
        }
    }
}

/// 總機狀態（服務推 `{"type":"switchboard","state":"idle"|"connected","target":{"id","no","name"}}`）。
/// 連線時服務也推一次；待命就藏起上方的接通列。
public struct SwitchboardState: Equatable {
    public let connected: Bool
    public let id: String
    public let no: Int?
    public let name: String
    public init(connected: Bool, id: String = "", no: Int? = nil, name: String = "") {
        self.connected = connected; self.id = id; self.no = no; self.name = name
    }
    public static let idle = SwitchboardState(connected: false)
    /// 「接通中：3 demo-workflow」。
    public var label: String {
        guard connected else { return "" }
        return "接通中：" + ([no.map(String.init) ?? "", name].filter { !$0.isEmpty }.joined(separator: " "))
    }
}

/// 解析服務送來的一則文字訊息；壞掉或不認得的回 `.unknown`，不丟例外。
public func parseServerMessage(_ text: String) -> ServerMessage {
    guard let data = text.data(using: .utf8),
          let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
          let type = obj["type"] as? String else { return .unknown }
    switch type {
    case "ready": return .ready
    case "you": return .you(obj["text"] as? String ?? "")
    case "ai": return .ai(obj["text"] as? String ?? "")
    case "turn_end": return .turnEnd
    case "error": return .error(obj["text"] as? String ?? "")
    case "reply": return .reply(text: obj["text"] as? String ?? "", turn: obj["turn"] as? Int)
    case "notice": return .notice(obj["text"] as? String ?? "")
    case "usage":
        // 沒有 token 數或上限就不顯示（不猜）；其餘兩欄缺了用「不是估算」「0 秒」
        guard let tokens = obj["context_tokens"] as? Int, tokens >= 0, let limit = obj["limit"] as? Int, limit > 0 else { return .unknown }
        let secs = (obj["session_s"] as? NSNumber)?.doubleValue ?? 0
        return .usage(.init(contextTokens: tokens, limit: limit, estimated: obj["estimated"] as? Bool ?? false,
                            sessionSeconds: secs.isFinite ? max(0, secs) : 0))
    case "open":
        // 只開 rowLink 認得的網址（https 的 claude.ai、github.com），跟工作欄點一列一樣換成 Claude App 的連結
        guard let u = rowLink(obj["url"] as? String) else { return .unknown }
        let row = WorkRow(key: "", kind: .idle, name: "", detail: "", tag: obj["tag"] as? String ?? "", url: u)
        return .open(row.openURL ?? u)
    case "models":
        return .models(.init(preset: (obj["preset"] as? String).flatMap(BrainPreset.init(rawValue:)),
                             localBrain: obj["local_brain"] as? String, mouth: obj["engine"] as? String))
    case "switchboard":
        let state = obj["state"] as? String ?? ""
        if state == "idle" { return .switchboard(.idle) }
        guard state == "connected", let t = obj["target"] as? [String: Any],
              let id = t["id"] as? String, let name = t["name"] as? String else { return .unknown }
        return .switchboard(.init(connected: true, id: id, no: t["no"] as? Int, name: name))
    case "stop":
        guard let ep = obj["ep"] as? Int else { return .unknown }
        return .stop(ep: ep)
    case "audio":
        guard let ep = obj["ep"] as? Int,
              let b64 = obj["wav"] as? String,
              let pcm = Data(base64Encoded: b64),
              let sr = obj["sr"] as? Int, sr > 0 else { return .unknown }
        return .audio(.init(ep: ep, text: obj["text"] as? String ?? "", sampleRate: sr, pcm: pcm, turn: obj["turn"] as? Int))
    default: return .unknown
    }
}

// MARK: - ep 閘門：stop 之後舊 ep 的音訊一律丟掉

public struct PlaybackGate {
    public private(set) var ep = 0
    /// 本地插話後、服務的 `stop` 還沒到之前，路上的舊句子（同一個 ep）也要丟掉。
    public private(set) var muted = false
    public init() {}
    /// 新連線時歸零（服務重啟後 ep 會從頭算）。
    public mutating func reset() { ep = 0; muted = false }
    /// 收到 `stop`：換成服務給的新 ep（和網頁版一樣直接取代），並解除靜音。
    public mutating func stop(ep newEp: Int) { ep = newEp; muted = false }
    /// 本地偵測到使用者開口：先靜音，等服務回 `stop`（新 ep）再恢復。
    public mutating func mute() { muted = true }
    public func accepts(_ audioEp: Int) -> Bool { !muted && audioEp >= ep }
}

// MARK: - 插話偵測（沿用網頁版：音量 > 0.02 連續 250 ms、且她正在播）

/// 插話與回音檢查共用的音量門檻（RMS，0–1）。
public let bargeThreshold: Float = 0.02

public struct BargeDetector {
    public var threshold: Float
    public var needMs: Int
    public var endMs: Int
    private var speechMs = 0
    private var quietMs = 0
    public init(threshold: Float = bargeThreshold, needMs: Int = 250, endMs: Int = 300) {
        self.threshold = threshold; self.needMs = needMs; self.endMs = endMs
    }
    /// 每 100 ms 一個音框；回傳 true 代表「使用者開口，該停播並送 barge」。
    public mutating func feed(rms: Float, frameMs: Int = 100, assistantPlaying: Bool) -> Bool {
        if !assistantPlaying { speechMs = 0; quietMs = 0 }  // 她沒在講時累積的話不算，免得她一開口就被誤判成插話
        if rms > threshold {
            speechMs += frameMs; quietMs = 0
        } else {
            quietMs += frameMs
            if quietMs >= endMs { speechMs = 0 }
        }
        if rms > threshold, speechMs >= needMs, assistantPlaying {
            speechMs = 0  // 同一段話只觸發一次
            return true
        }
        return false
    }
}

// MARK: - 燈號

public enum Light: Equatable {
    case off, listening, speaking, error

    public var emoji: String {
        switch self {
        case .off: return "⚪"
        case .listening: return "🟢"
        case .speaking: return "🔵"
        case .error: return "🔴"
        }
    }
    public var label: String {
        switch self {
        case .off: return "沒啟用"
        case .listening: return "在聽"
        case .speaking: return "在講"
        case .error: return "連不上"
        }
    }

    public static func current(active: Bool, connected: Bool, assistantPlaying: Bool) -> Light {
        if !active { return .off }
        if !connected { return .error }
        return assistantPlaying ? .speaking : .listening
    }
}

// MARK: - 回音檢查判定

public struct EchoVerdict: Equatable {
    public let noiseRms: Float      // 沒播音時的底噪
    public let residualRms: Float   // 播音時麥克風收到的殘留
    public let referenceRms: Float  // 播的那段音檔本身的音量
    public let micSilent: Bool      // 整個檢查期間麥克風給的全是 0：沒權限或麥克風被關，不是「消得很乾淨」
    public let pass: Bool
}

/// 合格 = 播音時麥克風殘留低於插話門檻（不會自己觸發插話）。
/// `residualRms` 要用 `peakSustainedRms`（插話偵測是看「連續 250 ms」，不是整段平均）。
public func echoVerdict(noiseRms: Float, residualRms: Float, referenceRms: Float, micSilent: Bool = false,
                        threshold: Float = bargeThreshold) -> EchoVerdict {
    EchoVerdict(noiseRms: noiseRms, residualRms: residualRms, referenceRms: referenceRms,
                micSilent: micSilent, pass: !micSilent && residualRms < threshold)
}

public func rms(ofInt16 samples: [Int16]) -> Float {
    guard !samples.isEmpty else { return 0 }
    var sum: Double = 0
    for s in samples { let f = Double(s) / 32768; sum += f * f }
    return Float((sum / Double(samples.count)).squareRoot())
}

public func rms(ofFloat samples: UnsafeBufferPointer<Float>) -> Float {
    guard !samples.isEmpty else { return 0 }
    var sum: Float = 0
    for s in samples { sum += s * s }
    return (sum / Float(samples.count)).squareRoot()
}

/// 每個音框一個 RMS（100 ms）；回傳任意連續 `window` 個音框的最大 RMS。
/// 預設 3 個音框（300 ms ≥ 插話偵測要求的 250 ms），所以短暫的回音尖峰不會被整段平均沖淡。
public func peakSustainedRms(frames: [Float], window: Int = 3) -> Float {
    guard !frames.isEmpty else { return 0 }
    let w = min(max(window, 1), frames.count)
    var best: Float = 0
    for i in 0...(frames.count - w) {
        var sum: Float = 0
        for j in i..<(i + w) { sum += frames[j] * frames[j] }
        best = max(best, (sum / Float(w)).squareRoot())
    }
    return best
}

// MARK: - 連線網址的清理與驗證

/// 貼上的網址常夾著換行或空白（從聊天視窗複製會被折行）。把所有空白與換行都拿掉，再確認是 ws／wss、有主機。
/// 空字串或格式不對都回 nil；要區分「沒設定」與「格式錯」用 `isValidServerURLText`。
public func sanitizeServerURL(_ raw: String) -> URL? {
    let cleaned = stripAllWhitespace(raw)
    guard !cleaned.isEmpty, let u = URL(string: cleaned),
          let scheme = u.scheme?.lowercased(), scheme == "ws" || scheme == "wss",
          let host = u.host, !host.isEmpty else { return nil }
    return u
}

/// 空白（沒設定）算有效；有填就必須是能用的 ws／wss 網址。
public func isValidServerURLText(_ raw: String) -> Bool {
    return stripAllWhitespace(raw).isEmpty || sanitizeServerURL(raw) != nil
}

/// 拿掉所有空白與換行（網址與金鑰儲存前、讀出時都用同一個規則）。
public func stripAllWhitespace(_ raw: String) -> String {
    raw.components(separatedBy: .whitespacesAndNewlines).joined()
}

/// 網址指的是這台本機（127.0.0.1／localhost／::1）。
public func isLoopbackURL(_ u: URL) -> Bool { ["127.0.0.1", "localhost", "::1"].contains(u.host?.lowercased() ?? "") }

/// 主機 產生的金鑰：`openssl rand -hex 24` = 48 個十六進位字元。
public let expectedKeyLength = 48

/// 金鑰欄旁的即時說明：字元數、開頭結尾各 4 字（不顯示全文）；不像 主機 金鑰時加提示（只提示、不擋）。
public func keySummary(_ raw: String) -> String {
    let k = stripAllWhitespace(raw)
    if k.isEmpty { return "沒有金鑰（在 主機 本機用時留空）" }
    var s = "\(k.count) 字元"
    if k.count >= 10 { s += "，開頭 \(k.prefix(4))…結尾 \(k.suffix(4))" }
    let hex = k.allSatisfy { $0.isASCII && $0.isHexDigit }
    if k.count != expectedKeyLength || !hex {
        s += "。提示：主機 的金鑰是 \(expectedKeyLength) 個十六進位字元（0–9、a–f），請確認有沒有貼完整、貼對"
    }
    return s
}
