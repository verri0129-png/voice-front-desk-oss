import SwiftUI
import CounterCore

/// 標題列「人聲」小面板的資料（跟標題列「人聲」同一份）。由 Controller 設定與更新。
final class VoicePanelModel: ObservableObject {
    @Published var voiceOptions: [VoiceOption] = []
    @Published var currentVoice = ""
    var pickVoice: ((String) -> Void)?
}

/// 標題列點「人聲」彈出的小面板：選聲音，點外面才收。
struct VoiceQuickPanel: View {
    @ObservedObject var m: VoicePanelModel

    var body: some View {
        Picker("人聲", selection: Binding(get: { m.currentVoice }, set: { m.pickVoice?($0) })) {
            ForEach(m.voiceOptions, id: \.name) { Text($0.label).tag($0.name) }
        }
        .pickerStyle(.radioGroup)
        .padding(14)
        .frame(width: 220, alignment: .leading)
    }
}
