import AVFoundation
import CounterCore

/// 收音與播放共用同一個 AVAudioEngine，並開 voice processing（macOS 內建回音消除）。
final class AudioIO {
    private var engine = AVAudioEngine()
    private var player = AVAudioPlayerNode()
    private let playFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 24000, channels: 1, interleaved: false)!
    private let wireFormat = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16000, channels: 1, interleaved: true)!
    private var micConverter: AVAudioConverter?
    private var monoIn: AVAudioFormat?
    private var pending: [Int16] = []

    private let lock = NSLock()
    private var scheduled = 0   // 還沒播完的 buffer 數
    private var generation = 0  // stopPlayback 一次加一，讓被取消的 buffer 不重複扣數
    private var running = false

    /// 每 100 ms 一個 16 kHz int16 單聲道音框與其音量（在音訊執行緒呼叫）。
    var onMicFrame: ((Data, Float) -> Void)? {
        get { lock.lock(); defer { lock.unlock() }; return _onMicFrame }
        set { lock.lock(); _onMicFrame = newValue; lock.unlock() }
    }
    private var _onMicFrame: ((Data, Float) -> Void)?  // 音訊執行緒讀、其他執行緒換，所以一律過 lock

    var isPlaying: Bool { lock.lock(); defer { lock.unlock() }; return scheduled > 0 }

    /// 每次都用全新引擎。回音消除（voice processing）一定開；開不起來就丟錯，由呼叫端顯示，
    /// 不再默默退回沒有回音消除（那會讓她的聲音被自己的插話偵測聽到）。
    func start() throws {
        guard !running else { return }
        engine = AVAudioEngine()
        player = AVAudioPlayerNode()
        let input = engine.inputNode
        // 一定要在查任何節點格式、接任何線之前先開 VP，否則圖裡留著舊格式會初始化失敗。
        try input.setVoiceProcessingEnabled(true)
        // VP 的自動增益預設關：外接電容麥（主機 的 電容麥）實測 AGC 會把底噪與回音殘留放大到超過插話門檻
        // （AGC 開：回音殘留 0.025–0.236、底噪 0.02；關：殘留多在 0.002–0.015）。要開回來設 COUNTER_VP_AGC=1。
        input.isVoiceProcessingAGCEnabled = ProcessInfo.processInfo.environment["COUNTER_VP_AGC"] == "1"
        // VP 預設會把「…」的聲音壓得很小（YouTube 一開口就被壓）： 遠端機 上 YouTube 只響一秒就變極小聲。
        input.voiceProcessingOtherAudioDuckingConfiguration =
            AVAudioVoiceProcessingOtherAudioDuckingConfiguration(enableAdvancedDucking: false, duckingLevel: .min)
        let inFormat = input.outputFormat(forBus: 0)
        guard inFormat.sampleRate > 0 else { throw NSError(domain: "Counter", code: 1, userInfo: [NSLocalizedDescriptionKey: "沒有可用的麥克風"]) }
        engine.attach(player)
        engine.connect(player, to: engine.mainMixerNode, format: playFormat)
        // VP 的輸入與輸出跑同一個取樣率。引擎回報的輸出格式在部分機器上是錯的
        // （遠端機：麥克風 48 kHz、引擎報輸出 44.1 kHz，照它接就 -10875）；
        // 實測改用「麥克風的取樣率、2 聲道」接輸出，主機 與 遠端機 都 5/5 成功（fa318b8）。
        let outFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: inFormat.sampleRate, channels: 2, interleaved: false)!
        engine.connect(engine.mainMixerNode, to: engine.outputNode, format: outFormat)
        logLine("audio start: input=\(inFormat) engineOutput=\(engine.outputNode.inputFormat(forBus: 0))")
        // voice processing 常給多聲道（實測 4 ch）；多聲道直接轉單聲道會變全 0，所以只取第一聲道再轉。
        let mono = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: inFormat.sampleRate, channels: 1, interleaved: false)!
        monoIn = mono
        micConverter = AVAudioConverter(from: mono, to: wireFormat)
        pending = []
        input.installTap(onBus: 0, bufferSize: 4096, format: inFormat) { [weak self] buf, _ in self?.handleMic(buf) }
        do {
            engine.prepare()
            try engine.start()
        } catch {
            logLine("engine.start failed: \(describe(error))")
            input.removeTap(onBus: 0)
            throw error
        }
        player.play()
        running = true
    }

    func stop() {
        guard running else { return }
        engine.inputNode.removeTap(onBus: 0)
        player.stop()
        engine.stop()
        running = false
        lock.lock(); generation += 1; scheduled = 0; lock.unlock()
    }

    // MARK: 收音

    private func handleMic(_ buf: AVAudioPCMBuffer) {
        guard let conv = micConverter else { return }
        guard let monoFmt = monoIn, let src = buf.floatChannelData,
              let monoBuf = AVAudioPCMBuffer(pcmFormat: monoFmt, frameCapacity: buf.frameLength) else { return }
        monoBuf.frameLength = buf.frameLength
        memcpy(monoBuf.floatChannelData![0], src[0], Int(buf.frameLength) * MemoryLayout<Float>.size)
        let cap = AVAudioFrameCount(Double(buf.frameLength) * wireFormat.sampleRate / buf.format.sampleRate) + 64
        guard let out = AVAudioPCMBuffer(pcmFormat: wireFormat, frameCapacity: cap) else { return }
        var fed = false
        var err: NSError?
        conv.convert(to: out, error: &err) { _, status in
            if fed { status.pointee = .noDataNow; return nil }
            fed = true; status.pointee = .haveData; return monoBuf
        }
        guard err == nil, let ch = out.int16ChannelData else { return }
        pending.append(contentsOf: UnsafeBufferPointer(start: ch[0], count: Int(out.frameLength)))
        while pending.count >= 1600 {
            let frame = Array(pending.prefix(1600))
            pending.removeFirst(1600)
            let data = frame.withUnsafeBufferPointer { Data(buffer: $0) }
            onMicFrame?(data, rms(ofInt16: frame))  // 經 getter 取一次快照再呼叫
        }
    }

    // MARK: 播放

    /// 這一句排在播放佇列的哪裡：`delay` 秒後開始播、播 `duration` 秒（字幕要跟著這個走）。
    struct PlaySlot { let delay: TimeInterval; let duration: TimeInterval }
    private var playheadEnd = Date()  // 已排隊的音訊預計播完的時間（lock 保護）

    /// 播一段 int16 單聲道 PCM（服務送來的句子）。
    @discardableResult
    func play(pcm: Data, sampleRate: Int) -> PlaySlot? {
        guard let fmt = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: Double(sampleRate), channels: 1, interleaved: true) else { return nil }
        let n = AVAudioFrameCount(pcm.count / 2)
        guard n > 0, let buf = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: n) else { return nil }
        buf.frameLength = n
        _ = pcm.withUnsafeBytes { raw in
            memcpy(buf.int16ChannelData![0], raw.baseAddress!, Int(n) * 2)
        }
        return play(buffer: buf)
    }

    @discardableResult
    func play(buffer: AVAudioPCMBuffer) -> PlaySlot? {
        guard running else { return nil }
        let out: AVAudioPCMBuffer
        if buffer.format == playFormat {
            out = buffer
        } else {
            guard let conv = AVAudioConverter(from: buffer.format, to: playFormat) else { return nil }
            let cap = AVAudioFrameCount(Double(buffer.frameLength) * playFormat.sampleRate / buffer.format.sampleRate) + 64
            guard let o = AVAudioPCMBuffer(pcmFormat: playFormat, frameCapacity: cap) else { return nil }
            var fed = false
            var err: NSError?
            conv.convert(to: o, error: &err) { _, status in
                if fed { status.pointee = .endOfStream; return nil }
                fed = true; status.pointee = .haveData; return buffer
            }
            guard err == nil else { return nil }
            out = o
        }
        let duration = Double(out.frameLength) / playFormat.sampleRate
        lock.lock()
        scheduled += 1; let gen = generation
        let now = Date()
        let start = max(now.addingTimeInterval(0.02), playheadEnd)
        playheadEnd = start.addingTimeInterval(duration)
        lock.unlock()
        let slot = PlaySlot(delay: start.timeIntervalSince(now), duration: duration)
        player.scheduleBuffer(out) { [weak self] in
            guard let self else { return }
            self.lock.lock()
            if gen == self.generation { self.scheduled = max(0, self.scheduled - 1) }
            self.lock.unlock()
        }
        return slot
    }

    /// 立刻停播並丟掉排隊中的音訊。
    func stopPlayback() {
        lock.lock(); generation += 1; scheduled = 0; playheadEnd = Date(); lock.unlock()
        guard running else { return }
        player.stop()
        player.play()
    }
}
