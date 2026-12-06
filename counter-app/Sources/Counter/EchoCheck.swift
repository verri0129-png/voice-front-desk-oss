import AVFoundation
import CounterCore

/// 回音半自動檢查：從喇叭播 voicebase 參考音、同時收音，量回音消除後的殘留。
/// 使用者只需要安靜幾秒。合格 = 殘留音量 < 插話門檻（不會自己觸發插話）。
final class EchoCheck {
    private let audio: AudioIO
    private var frames: [Float] = []
    private var sawSignal = false  // 整個檢查期間只要有一個音框不是 0 就算麥克風活著
    private let lock = NSLock()

    init(audio: AudioIO) { self.audio = audio }

    /// 找參考音：App 包內 Resources，或環境變數／repo 內的路徑。
    static func referenceURL() -> URL? {
        if let u = Bundle.main.url(forResource: "voicebase-ref", withExtension: "wav") { return u }
        if let p = ProcessInfo.processInfo.environment["COUNTER_ECHO_REF"] { return URL(fileURLWithPath: p) }
        return nil
    }

    func run(refURL: URL, completion: @escaping (Result<EchoVerdict, Error>) -> Void) {
        DispatchQueue.global().async {
            do {
                let file = try AVAudioFile(forReading: refURL)
                let maxFrames = AVAudioFrameCount(min(Int64(file.length), Int64(file.processingFormat.sampleRate * 6)))
                guard let buf = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: maxFrames) else { throw NSError(domain: "Counter", code: 2) }
                try file.read(into: buf, frameCount: maxFrames)
                let refRms = Self.rms(of: buf)

                let saved = self.audio.onMicFrame  // 檢查完要還給控制器，呼叫端不用重接
                try self.audio.start()
                defer { self.audio.stop(); self.audio.onMicFrame = saved }
                self.audio.onMicFrame = { [weak self] _, r in self?.lock.lock(); self?.frames.append(r); if r > 0 { self?.sawSignal = true }; self?.lock.unlock() }

                // 1) 底噪：不播音 1.5 秒
                self.reset(); Thread.sleep(forTimeInterval: 1.5)
                let noise = self.meanRms()
                // 2) 播參考音，同時收音；頭 0.5 秒讓回音消除收斂，不計入
                self.reset()
                self.audio.play(buffer: buf)
                Thread.sleep(forTimeInterval: Double(maxFrames) / file.processingFormat.sampleRate + 0.3)
                let residual = self.peakRms(skipFirst: 5)
                self.lock.lock(); let silent = !self.sawSignal; self.lock.unlock()
                completion(.success(echoVerdict(noiseRms: noise, residualRms: residual, referenceRms: refRms, micSilent: silent)))
            } catch {
                completion(.failure(error))
            }
        }
    }

    private func reset() { lock.lock(); frames = []; lock.unlock() }
    /// 底噪用整段平均。
    private func meanRms() -> Float {
        lock.lock(); defer { lock.unlock() }
        guard !frames.isEmpty else { return 0 }
        return (frames.map { $0 * $0 }.reduce(0, +) / Float(frames.count)).squareRoot()
    }
    /// 播音期間用「連續 300 ms 的最大值」：插話偵測看的是持續一小段，不是整段平均。
    private func peakRms(skipFirst: Int) -> Float {
        lock.lock(); defer { lock.unlock() }
        return peakSustainedRms(frames: Array(frames.dropFirst(skipFirst)))
    }

    private static func rms(of buf: AVAudioPCMBuffer) -> Float {
        guard let ch = buf.floatChannelData else { return 0 }
        return CounterCore.rms(ofFloat: UnsafeBufferPointer(start: ch[0], count: Int(buf.frameLength)))
    }
}
