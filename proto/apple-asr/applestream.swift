// Feed a wav file to Apple SpeechTranscriber in small chunks, like live audio.
// usage: applestream <locale> <wav> <speed> [pause]   speed 1 = real time, 0 = as fast as possible
//        pause: if given, ask the analyzer to finalize whenever the input has been quiet for 0.4 s (simple loudness test)
// Prints JSON lines: {"wall":s since start,"final":bool,"a0":audio start,"a1":audio end,"text":...}
import AVFoundation
import CoreMedia
import Foundation
import Speech

@main struct Main {
    static func main() async {
        let a = CommandLine.arguments
        guard a.count >= 4 else { exit(2) }
        let speed = Double(a[3]) ?? 1
        do {
            let transcriber = SpeechTranscriber(locale: Locale(identifier: a[1]), transcriptionOptions: [],
                                                reportingOptions: [.volatileResults], attributeOptions: [.audioTimeRange])
            let analyzer = SpeechAnalyzer(modules: [transcriber])
            guard let fmt = await SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith: [transcriber]) else { fatalError("no format") }
            FileHandle.standardError.write("analyzer format: \(fmt)\n".data(using: .utf8)!)
            let file = try AVAudioFile(forReading: URL(fileURLWithPath: a[2]))
            let inFmt = file.processingFormat
            let conv = AVAudioConverter(from: inFmt, to: fmt)!
            let (stream, cont) = AsyncStream<AnalyzerInput>.makeStream()
            let t0 = Date()
            let printer = Task {
                for try await r in transcriber.results {
                    var a0 = -1.0, a1 = -1.0
                    for run in r.text.runs {
                        if let tr = run.audioTimeRange {
                            if a0 < 0 { a0 = tr.start.seconds }
                            a1 = tr.end.seconds
                        }
                    }
                    let obj: [String: Any] = ["wall": Date().timeIntervalSince(t0), "final": r.isFinal, "a0": a0, "a1": a1,
                                              "r0": r.range.start.seconds, "r1": r.range.end.seconds, "text": String(r.text.characters)]
                    print(String(data: try JSONSerialization.data(withJSONObject: obj), encoding: .utf8)!)
                    fflush(stdout)
                }
            }
            try await analyzer.start(inputSequence: stream)
            let chunk = AVAudioFrameCount(inFmt.sampleRate * 0.1)
            var sent = 0.0
            let onPause = a.count >= 5 && a[4] == "pause"
            var quiet = 0, spoke = false
            while file.framePosition < file.length {
                let buf = AVAudioPCMBuffer(pcmFormat: inFmt, frameCapacity: chunk)!
                try file.read(into: buf, frameCount: chunk)
                let outCap = AVAudioFrameCount(Double(buf.frameLength) * fmt.sampleRate / inFmt.sampleRate) + 16
                let out = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: outCap)!
                var fed = false
                var err: NSError?
                conv.convert(to: out, error: &err) { _, status in
                    if fed { status.pointee = .noDataNow; return nil }
                    fed = true; status.pointee = .haveData; return buf
                }
                if let err { throw err }
                sent += Double(buf.frameLength) / inFmt.sampleRate
                if speed > 0 {
                    let due = sent / speed - Date().timeIntervalSince(t0)
                    if due > 0 { try await Task.sleep(nanoseconds: UInt64(due * 1e9)) }
                }
                cont.yield(AnalyzerInput(buffer: out))
                if onPause, let ch = buf.floatChannelData {
                    var e: Float = 0
                    for i in 0..<Int(buf.frameLength) { e += ch[0][i] * ch[0][i] }
                    let rms = (e / Float(max(buf.frameLength, 1))).squareRoot()
                    if rms > 0.01 { spoke = true; quiet = 0 } else { quiet += 1 }
                    if spoke && quiet == 4 {
                        spoke = false
                        Task { try? await analyzer.finalize(through: nil) }
                    }
                }
            }
            cont.finish()
            try await analyzer.finalizeAndFinishThroughEndOfInput()
            try await printer.value
            FileHandle.standardError.write("done wall=\(Date().timeIntervalSince(t0)) audio=\(sent)\n".data(using: .utf8)!)
        } catch {
            FileHandle.standardError.write("ERROR: \(error)\n".data(using: .utf8)!)
            exit(1)
        }
    }
}
