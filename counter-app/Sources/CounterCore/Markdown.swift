import Foundation

/// 她轉來的 Claude 長答案（問 Claude）是 markdown：泡泡裡畫成粗體、程式碼、條列，不顯示 `**`、`|---|` 這些符號。
public enum MarkStyle: Equatable { case plain, bold, code, link(URL) }

public struct MarkSpan: Equatable {
    public let text: String
    public let style: MarkStyle
    public init(_ text: String, _ style: MarkStyle = .plain) { self.text = text; self.style = style }
}

/// 一則訊息 → 一串片段（行與行之間是 "\n"）。只處理常見的幾種：
/// ``` 程式碼區塊、# 標題、- / * 條列、| 表格 |（分隔列丟掉，欄位用「｜」隔開，第一列粗體）、**粗體**、`程式碼`、[文字](網址)。
/// 沒有 markdown 的訊息原樣回一段 plain。
public func markdownSpans(_ text: String) -> [MarkSpan] {
    var out: [MarkSpan] = []
    var inCode = false, tableRow = 0
    let lines = text.components(separatedBy: "\n")
    for (n, raw) in lines.enumerated() {
        let line = raw.trimmingCharacters(in: .whitespaces)
        if line.hasPrefix("```") { inCode.toggle(); tableRow = 0; continue }
        if n > 0, !out.isEmpty { out.append(MarkSpan("\n")) }
        if inCode { out.append(MarkSpan(raw, .code)); continue }
        if line.hasPrefix("|") && line.hasSuffix("|") && line.count > 1 {
            let cells = line.dropFirst().dropLast().components(separatedBy: "|").map { $0.trimmingCharacters(in: .whitespaces) }
            if cells.allSatisfy({ !$0.isEmpty && $0.allSatisfy { "-: ".contains($0) } }) {  // |---|:---:| 分隔列
                if out.last == MarkSpan("\n") { out.removeLast() }
                continue
            }
            tableRow += 1
            let joined = cells.joined(separator: " ｜ ")
            out += tableRow == 1 ? [MarkSpan(stripInline(joined), .bold)] : inline(joined)
            continue
        }
        tableRow = 0
        if let r = line.range(of: #"^#{1,6}\s+"#, options: .regularExpression) {
            out.append(MarkSpan(stripInline(String(line[r.upperBound...])), .bold)); continue
        }
        if let r = line.range(of: #"^[-*+]\s+"#, options: .regularExpression) {
            let indent = raw.prefix { $0 == " " }.count >= 2 ? "    " : ""
            out.append(MarkSpan(indent + "• ")); out += inline(String(line[r.upperBound...])); continue
        }
        out += inline(raw)
    }
    return out.isEmpty ? [MarkSpan(text)] : out
}

/// 一行裡的 **粗體**、`程式碼`、[文字](https 網址)。
private func inline(_ s: String) -> [MarkSpan] {
    let pattern = #"\*\*(.+?)\*\*|`([^`]+)`|\[([^\]]+)\]\((https?://[^\s)]+)\)"#
    guard let re = try? NSRegularExpression(pattern: pattern) else { return [MarkSpan(s)] }
    let ns = s as NSString
    var out: [MarkSpan] = [], at = 0
    for m in re.matches(in: s, range: NSRange(location: 0, length: ns.length)) {
        if m.range.location > at { out.append(MarkSpan(ns.substring(with: NSRange(location: at, length: m.range.location - at)))) }
        if m.range(at: 1).location != NSNotFound { out.append(MarkSpan(ns.substring(with: m.range(at: 1)), .bold)) }
        else if m.range(at: 2).location != NSNotFound { out.append(MarkSpan(ns.substring(with: m.range(at: 2)), .code)) }
        else if let u = URL(string: ns.substring(with: m.range(at: 4))) { out.append(MarkSpan(ns.substring(with: m.range(at: 3)), .link(u))) }
        at = m.range.location + m.range.length
    }
    if at < ns.length { out.append(MarkSpan(ns.substring(from: at))) }
    return out
}

private func stripInline(_ s: String) -> String { inline(s).map(\.text).joined() }
