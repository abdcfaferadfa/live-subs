// Apple SpeechTranscriber file transcriber (benchmark helper).
// usage: applestt <locale> <listfile>   (listfile: one wav path per line)  -> JSON lines on stdout
//        applestt <locale> --install     (download the language asset if missing)
import AVFoundation
import Foundation
import Speech

@main struct Main {
    static func main() async {
        let a = CommandLine.arguments
        guard a.count >= 3 else { FileHandle.standardError.write("usage: applestt <locale> <listfile|--install>\n".data(using: .utf8)!); exit(2) }
        let locale = Locale(identifier: a[1])
        do {
            let probe = SpeechTranscriber(locale: locale, transcriptionOptions: [], reportingOptions: [], attributeOptions: [])
            let installed = await SpeechTranscriber.installedLocales.map { $0.identifier(.bcp47) }
            if !installed.contains(locale.identifier(.bcp47)) {
                FileHandle.standardError.write("asset for \(a[1]) not installed; requesting download...\n".data(using: .utf8)!)
                if let req = try await AssetInventory.assetInstallationRequest(supporting: [probe]) {
                    try await req.downloadAndInstall()
                    FileHandle.standardError.write("asset installed\n".data(using: .utf8)!)
                }
            }
            if a[2] == "--install" { return }
            let paths = try String(contentsOfFile: a[2], encoding: .utf8).split(separator: "\n").map(String.init)
            for p in paths {
                let t0 = Date()
                let transcriber = SpeechTranscriber(locale: locale, transcriptionOptions: [], reportingOptions: [], attributeOptions: [])
                let analyzer = SpeechAnalyzer(modules: [transcriber])
                let file = try AVAudioFile(forReading: URL(fileURLWithPath: p))
                let collector = Task { () -> String in
                    var s = ""
                    for try await r in transcriber.results { s += String(r.text.characters) }
                    return s
                }
                if let last = try await analyzer.analyzeSequence(from: file) {
                    try await analyzer.finalizeAndFinish(through: last)
                } else {
                    await analyzer.cancelAndFinishNow()
                }
                let text = try await collector.value
                let obj: [String: Any] = ["path": p, "text": text, "secs": Date().timeIntervalSince(t0)]
                let d = try JSONSerialization.data(withJSONObject: obj, options: [.withoutEscapingSlashes])
                print(String(data: d, encoding: .utf8)!)
                fflush(stdout)
            }
        } catch {
            FileHandle.standardError.write("ERROR: \(error)\n".data(using: .utf8)!)
            exit(1)
        }
    }
}
