import Foundation

/// 寫到 ~/Library/Logs/CounterApp.log（出問題時靠這個查）。`COUNTER_LOG=<路徑>` 改寫到別的檔（測試用的實例不混進使用者的 log）。
private let logFormatter = ISO8601DateFormatter()
private let logURL: URL = {
    if let p = ProcessInfo.processInfo.environment["COUNTER_LOG"], !p.isEmpty { return URL(fileURLWithPath: p) }
    return FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Logs/CounterApp.log")
}()

public func logLine(_ s: String) {
    let line = "\(logFormatter.string(from: Date())) \(s)\n"
    FileHandle.standardError.write(Data(line.utf8))
    let fm = FileManager.default
    try? fm.createDirectory(at: logURL.deletingLastPathComponent(), withIntermediateDirectories: true)
    if !fm.fileExists(atPath: logURL.path) { fm.createFile(atPath: logURL.path, contents: nil) }  // 只在不存在時建立，絕不覆蓋舊紀錄
    if let h = try? FileHandle(forWritingTo: logURL) {
        h.seekToEndOfFile(); h.write(Data(line.utf8)); try? h.close()
    }
}

/// 完整錯誤：網域、代碼、說明（CoreAudio 錯誤碼要看這個才查得到）。
public func describe(_ e: Error) -> String {
    let n = e as NSError
    return "\(n.domain) code=\(n.code) \(n.localizedDescription)"
}

/// 整片折射的視窗玻璃做不出來、退回只折邊緣的系統玻璃時，log 那一行的開頭（固定字串，查這台有沒有退回就 grep 它）。
public let windowGlassFallbackTag = "window-glass: FALLBACK"
