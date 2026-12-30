// asrd — 苹果自带语音识别的小服务。
// 先用新的 SpeechTranscriber；它听不了的语言（俄、泰、越、阿拉伯语等）换 DictationTranscriber（系统听写用的那个）。
// stdin：二进制帧（1 字节类型 + 4 字节小端长度 + 内容）
//   A = 声音（s16le 16 kHz 单声道）  F = 定稿（内容是 4 字节小端序号）  E = 结束
// stdout：一行一个 JSON：ready / partial / final / flushed / error
//
// 两路识别（mode=dual）：
//   「快的」那路（.volatileResults + .fastResults）约 1 秒吐一批临时字 -> partial
//   「准的」那路（不要临时字）只在定稿时吐字 -> final
// mode=fast_only 时只开「快的」，它的定稿当 final 用。
//
// 用法: asrd <locale> [--mode dual|fast_only]
//       asrd <locale> --check      语音包装了没有（退出码 0 = 装了，3 = 没装，4 = 苹果不支持这种语言）
//       asrd <locale> --install    下载语音包
//       asrd <locale> --release    不再占着这个语音包（系统以后会自己删掉它）
//       asrd --list                能用的语言（一个 JSON：locale、装了没有、是不是走听写）
// 环境变量 ASRD_FORCE_DICTATION=1：不管什么语言都走听写识别器（只给测试用）
@preconcurrency import AVFoundation
import CoreMedia
import Foundation
import Speech

// ---------- 输出 ----------
let outLock = NSLock()

func emit(_ obj: [String: Any]) {
    guard let d = try? JSONSerialization.data(withJSONObject: obj) else { return }
    var bytes = [UInt8](d)
    bytes.append(10)
    outLock.lock()
    defer { outLock.unlock() }
    var off = 0
    while off < bytes.count {
        let r = bytes.withUnsafeBytes { write(1, $0.baseAddress! + off, bytes.count - off) }
        if r < 0 {
            if errno == EINTR { continue }
            exit(0)  // 下游关了
        }
        off += r
    }
}

func elog(_ s: String) {
    FileHandle.standardError.write("[asrd] \(s)\n".data(using: .utf8)!)
}

// ---------- 临时字的状态 ----------
// 「快的」那路的字是从它自己上次定稿的地方一路攒下来的，比我们要的长。
// 这里按每个字对应的声音时间，把「准的」那路已经定稿的部分裁掉，只留还没定稿的。
struct Piece {
    let text: String
    let start: Double
    let end: Double
}

final class PartialState {
    private let lock = NSLock()
    private var cut: Double = 0  // 这个时间点之前的声音已经定稿
    private var finals: [Piece] = []  // 「快的」那路自己定稿了、但「准的」还没定稿的
    private var volatile: [Piece] = []
    private var lastEmitted = ""
    private var scheduled = false
    private let queue = DispatchQueue(label: "asrd.partial")
    private let spaced: Bool  // 词之间有空格的语言：两批结果的接缝处要补一个空格

    init(spaced: Bool) { self.spaced = spaced }

    // 只在一批的最前面补（批里面的空格识别器自己带着）；以空白或标点开头的不补
    private func spacedHead(_ pieces: [Piece]) -> [Piece] {
        guard spaced, let p = pieces.first, let ch = p.text.first, !ch.isWhitespace, !ch.isPunctuation
        else { return pieces }
        return [Piece(text: " " + p.text, start: p.start, end: p.end)] + pieces.dropFirst()
    }

    func setCut(_ t: Double) {
        lock.lock()
        if t > cut { cut = t }
        finals.removeAll { ($0.start + $0.end) / 2 <= cut }
        lock.unlock()
        schedule()
    }

    func update(pieces raw: [Piece], isFinal: Bool) {
        let pieces = spacedHead(raw)
        lock.lock()
        if isFinal {
            finals.append(contentsOf: pieces)
            volatile = []
        } else {
            volatile = pieces
        }
        lock.unlock()
        schedule()
    }

    // 苹果一批临时字是几十毫秒里一个字一行连发的：攒 50 毫秒只发最后一版
    private func schedule() {
        lock.lock()
        if scheduled {
            lock.unlock()
            return
        }
        scheduled = true
        lock.unlock()
        queue.asyncAfter(deadline: .now() + 0.05) { [self] in
            lock.lock()
            scheduled = false
            let live = (finals + volatile).filter { ($0.start + $0.end) / 2 > cut }
            let text = live.map { $0.text }.joined().trimmingCharacters(in: .whitespacesAndNewlines)
            let a0 = live.first?.start ?? cut
            let a1 = live.last?.end ?? cut
            let changed = text != lastEmitted
            lastEmitted = text
            lock.unlock()
            if changed { emit(["t": "partial", "text": text, "a0": a0, "a1": a1]) }
        }
    }
}

// ---------- 出错时的处理 ----------
// 识别悄悄坏掉（进程还活着、但不再出字）比直接退出更糟：engine 看不出来，也就不会重启。
// 所以：读结果的任务一出错就报错退出；定稿连续失败 3 次也退出。engine 见它退出会重启。
final class Health {
    private let lock = NSLock()
    private var ending = false
    private var finalizeFails = 0

    func setEnding() {
        lock.lock()
        ending = true
        lock.unlock()
    }

    func resultsFailed(_ which: String, _ error: Error) {
        lock.lock()
        let e = ending
        lock.unlock()
        if e { return }
        emit(["t": "error", "msg": "\(which) 那路识别的结果流断了：\(error)"])
        elog("ERROR: results(\(which)): \(error)")
        exit(1)
    }

    func resultsEnded(_ which: String) {
        lock.lock()
        let e = ending
        lock.unlock()
        if e { return }
        emit(["t": "error", "msg": "\(which) 那路识别的结果流自己结束了"])
        elog("ERROR: results(\(which)) ended early")
        exit(1)
    }

    func finalizeResult(_ error: Error?) {
        lock.lock()
        if error == nil { finalizeFails = 0 } else { finalizeFails += 1 }
        let n = finalizeFails
        let e = ending
        lock.unlock()
        guard let error = error, !e else { return }
        emit(["t": "error", "msg": "定稿失败（连续第 \(n) 次）：\(error)"])
        elog("ERROR: finalize: \(error)")
        if n >= 3 { exit(1) }
    }
}

// ---------- 两种识别器用同一套代码 ----------
protocol TextResult: SpeechModuleResult {
    var text: AttributedString { get }
}
extension SpeechTranscriber.Result: TextResult {}
extension DictationTranscriber.Result: TextResult {}

protocol Recognizer: SpeechModule where Result: TextResult {}
extension SpeechTranscriber: Recognizer {}
extension DictationTranscriber: Recognizer {}

func eachResult(_ m: some Recognizer, _ body: (any TextResult) -> Void) async throws {
    for try await r in m.results { body(r) }
}

// 用哪个识别器、哪个地区。--check / --install / 真正识别都只认这一个结果，免得查的和用的不是一回事
struct Choice {
    let locale: Locale
    let dictation: Bool

    var tag: String { locale.identifier(.bcp47) }
    var spaced: Bool { !["ja", "zh", "yue"].contains(locale.language.languageCode?.identifier ?? "") }

    func fast(alone: Bool) -> any Recognizer {
        if dictation {
            // frequentFinalization 定稿快但不准：只开一路时定稿要当正式结果用，就不开它
            return DictationTranscriber(
                locale: locale, contentHints: [], transcriptionOptions: [.punctuation],
                reportingOptions: alone ? [.volatileResults] : [.volatileResults, .frequentFinalization],
                attributeOptions: [.audioTimeRange])
        }
        return SpeechTranscriber(
            locale: locale, transcriptionOptions: [],
            reportingOptions: [.volatileResults, .fastResults], attributeOptions: [.audioTimeRange])
    }

    func accurate() -> any Recognizer {
        if dictation {
            return DictationTranscriber(
                locale: locale, contentHints: [], transcriptionOptions: [.punctuation], reportingOptions: [],
                attributeOptions: [.audioTimeRange])
        }
        return SpeechTranscriber(
            locale: locale, transcriptionOptions: [], reportingOptions: [], attributeOptions: [.audioTimeRange])
    }

    func installed() async -> Bool {
        let all = dictation ? await DictationTranscriber.installedLocales : await SpeechTranscriber.installedLocales
        return all.contains { $0.identifier(.bcp47) == tag }
    }

    static func pick(_ name: String) async -> Choice? {
        let want = Locale(identifier: name)
        let forced = ProcessInfo.processInfo.environment["ASRD_FORCE_DICTATION"] == "1"
        let speech = forced ? [] : await SpeechTranscriber.supportedLocales
        let dictation = await DictationTranscriber.supportedLocales
        let tag = want.identifier(.bcp47)
        if speech.contains(where: { $0.identifier(.bcp47) == tag }) { return Choice(locale: want, dictation: false) }
        if dictation.contains(where: { $0.identifier(.bcp47) == tag }) { return Choice(locale: want, dictation: true) }
        // 没有这个地区就用同一种语言的别的地区（例如 es-CO → es-ES）
        for (all, isDictation) in [(speech, false), (dictation, true)] {
            if let l = near(want, all) {
                elog("\(tag) 没有，改用 \(l.identifier(.bcp47))")
                return Choice(locale: l, dictation: isDictation)
            }
        }
        return nil
    }

    // 不用苹果的 supportedLocale(equivalentTo:)：实测它每次运行随机给一个地区，
    // 查语音包、装语音包、识别是三个进程，会各用各的。这里固定选这种语言的主要地区，没有就按字母取第一个。
    private static func near(_ want: Locale, _ all: [Locale]) -> Locale? {
        let same = all.filter { $0.language.languageCode == want.language.languageCode }
            .sorted { $0.identifier(.bcp47) < $1.identifier(.bcp47) }
        let full = Locale.Language(identifier: want.language.languageCode?.identifier ?? "").maximalIdentifier
        let home = Locale.Language(identifier: full).region
        return same.first { $0.language.region == home } ?? same.first
    }
}

func printList() async {
    var rows: [[String: Any]] = []
    var seen = Set<String>()
    func add(_ all: [Locale], _ have: [Locale], dictation: Bool) {
        let have = Set(have.map { $0.identifier(.bcp47) })
        for tag in all.map({ $0.identifier(.bcp47) }).sorted() where seen.insert(tag).inserted {
            rows.append(["locale": tag, "installed": have.contains(tag), "dictation": dictation])
        }
    }
    add(await SpeechTranscriber.supportedLocales, await SpeechTranscriber.installedLocales, dictation: false)
    add(await DictationTranscriber.supportedLocales, await DictationTranscriber.installedLocales, dictation: true)
    emit(["locales": rows])
}

func install(_ c: Choice) async throws {
    if await c.installed() {
        elog("语音包已经装过了")
        return
    }
    // 每个程序能占的语音包数量有上限，满了再装会报错。放掉哪个要用户自己决定，不替用户删
    let held = await AssetInventory.reservedLocales.map { $0.identifier(.bcp47) }.sorted()
    if !held.contains(c.tag), held.count >= AssetInventory.maximumReservedLocales {
        elog("语音包到上限了（\(held.joined(separator: " "))）。先放掉一个不用的，再重试，例如：bin/asrd \(held.last ?? "") --release")
        exit(1)
    }
    elog("正在下载 \(c.tag) 语音包…")
    let mods: [any SpeechModule] = [c.fast(alone: false), c.accurate()]
    if let req = try await AssetInventory.assetInstallationRequest(supporting: mods) {
        try await req.downloadAndInstall()
    }
    // downloadAndInstall 没下成也可能照样返回，要再查一次
    guard await c.installed() else {
        elog("语音包还没下完。系统会在后台接着下，过一会儿再运行一次")
        exit(1)
    }
    elog("语音包已装好")
}

func pieces(of r: any TextResult) -> [Piece] {
    var out: [Piece] = []
    let r0 = r.range.start.seconds
    let r1 = r.range.end.seconds
    var lastEnd = r0.isFinite ? r0 : 0
    for run in r.text.runs {
        let s = String(r.text[run.range].characters)
        if s.isEmpty { continue }
        if let tr = run.audioTimeRange, tr.start.seconds.isFinite, tr.end.seconds.isFinite {
            out.append(Piece(text: s, start: tr.start.seconds, end: tr.end.seconds))
            lastEnd = tr.end.seconds
        } else {
            // 没带时间的（比如标点）：贴在前一个字后面
            out.append(Piece(text: s, start: lastEnd, end: lastEnd))
        }
    }
    if out.isEmpty {
        let s = String(r.text.characters)
        if !s.isEmpty { out.append(Piece(text: s, start: r0, end: r1.isFinite ? r1 : r0)) }
    }
    return out
}

// ---------- 读 stdin ----------
enum Cmd {
    case audio(Data)
    case flush(UInt32)
    case end
}

func readExactly(_ n: Int) -> Data? {
    if n == 0 { return Data() }
    var buf = [UInt8](repeating: 0, count: n)
    var off = 0
    while off < n {
        let r = buf.withUnsafeMutableBytes { read(0, $0.baseAddress! + off, n - off) }
        if r == 0 { return nil }
        if r < 0 {
            if errno == EINTR { continue }
            return nil
        }
        off += r
    }
    return Data(buf)
}

func startReader(_ cont: AsyncStream<Cmd>.Continuation) {
    Thread.detachNewThread {
        while true {
            guard let head = readExactly(5) else { break }
            let type = head[0]
            let len = Int(head[1]) | Int(head[2]) << 8 | Int(head[3]) << 16 | Int(head[4]) << 24
            if len > 16_000_000 {
                emit(["t": "error", "msg": "frame too large"])
                break
            }
            guard let body = readExactly(len) else { break }
            switch type {
            case UInt8(ascii: "A"): cont.yield(.audio(body))
            case UInt8(ascii: "F"):
                var seq: UInt32 = 0
                if body.count >= 4 {
                    seq = UInt32(body[0]) | UInt32(body[1]) << 8 | UInt32(body[2]) << 16 | UInt32(body[3]) << 24
                }
                cont.yield(.flush(seq))
            case UInt8(ascii: "E"):
                cont.yield(.end)
                cont.finish()
                return
            default:
                emit(["t": "error", "msg": "unknown frame type \(type)"])
            }
        }
        // stdin 关了也当作结束
        cont.yield(.end)
        cont.finish()
    }
}

@main struct Main {
    static func main() async {
        signal(SIGPIPE, SIG_IGN)
        let a = CommandLine.arguments
        guard a.count >= 2 else {
            elog("usage: asrd <locale> [--mode dual|fast_only] | --check | --install | --release；asrd --list")
            exit(2)
        }
        if a[1] == "--list" {
            await printList()
            exit(0)
        }
        var mode = "dual"
        var check = false
        var wantInstall = false
        var wantRelease = false
        var i = 2
        while i < a.count {
            switch a[i] {
            case "--mode":
                i += 1
                if i < a.count { mode = a[i] }
            case "--check": check = true
            case "--install": wantInstall = true
            case "--release": wantRelease = true
            default:
                elog("unknown arg \(a[i])")
                exit(2)
            }
            i += 1
        }
        do {
            if wantRelease {
                // 必须写得一模一样才放：不走 Choice.pick，免得「找个近似地区」放错了
                let tag = Locale(identifier: a[1]).identifier(.bcp47)
                let all = await AssetInventory.reservedLocales
                guard let held = all.first(where: { $0.identifier(.bcp47) == tag }) else {
                    elog("没有占着 \(tag)。现在占着：\(all.map { $0.identifier(.bcp47) }.sorted().joined(separator: " "))")
                    exit(1)
                }
                let done = await AssetInventory.release(reservedLocale: held)
                elog(done ? "放掉了 \(tag)" : "没放成 \(tag)，请重试")
                exit(done ? 0 : 1)
            }
            guard let choice = await Choice.pick(a[1]) else {
                emit(["t": "error", "msg": "苹果的识别不支持这种语言：\(a[1])"])
                elog("不支持这种语言：\(a[1])")
                exit(4)
            }
            if check { exit(await choice.installed() ? 0 : 3) }
            if wantInstall {
                try await install(choice)
                exit(0)
            }
            try await serve(choice, dual: mode != "fast_only")
        } catch {
            emit(["t": "error", "msg": "\(error)"])
            elog("ERROR: \(error)")
            exit(1)
        }
        exit(0)
    }

    static func serve(_ choice: Choice, dual: Bool) async throws {
        let fast = choice.fast(alone: !dual)
        let acc: (any Recognizer)? = dual ? choice.accurate() : nil
        let anFast = SpeechAnalyzer(modules: [fast])
        let anAcc: SpeechAnalyzer? = acc.map { SpeechAnalyzer(modules: [$0]) }
        guard let fmt = await SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith: [fast]) else {
            throw NSError(
                domain: "asrd", code: 3,
                userInfo: [NSLocalizedDescriptionKey: "没有可用的识别格式（语音包可能没装）"])
        }
        let inFmt = AVAudioFormat(
            commonFormat: .pcmFormatInt16, sampleRate: 16000, channels: 1, interleaved: false)!
        let same =
            fmt.sampleRate == 16000 && fmt.channelCount == 1 && fmt.commonFormat == .pcmFormatInt16
        let conv: AVAudioConverter? = same ? nil : AVAudioConverter(from: inFmt, to: fmt)
        elog(
            "format: \(fmt) same=\(same) mode=\(dual ? "dual" : "fast_only") locale=\(choice.tag) \(choice.dictation ? "dictation" : "speech")")

        let (sFast, cFast) = AsyncStream<AnalyzerInput>.makeStream()
        let (sAcc, cAcc) = AsyncStream<AnalyzerInput>.makeStream()
        let state = PartialState(spaced: choice.spaced)
        let health = Health()

        let tFast = Task {
            do {
                try await eachResult(fast) { r in
                    let ps = pieces(of: r)
                    if dual {
                        state.update(pieces: ps, isFinal: r.isFinal)
                    } else if r.isFinal {
                        let text = String(r.text.characters).trimmingCharacters(in: .whitespacesAndNewlines)
                        let end = r.range.end.seconds
                        if !text.isEmpty {
                            emit(["t": "final", "text": text, "a0": r.range.start.seconds, "a1": end])
                        }
                        state.update(pieces: [], isFinal: false)
                        if end.isFinite { state.setCut(end) }
                    } else {
                        state.update(pieces: ps, isFinal: false)
                    }
                }
                health.resultsEnded("快的")
            } catch {
                health.resultsFailed("快的", error)
            }
        }
        let tAcc = Task {
            guard let acc = acc else { return }
            do {
                try await eachResult(acc) { r in
                    let text = String(r.text.characters).trimmingCharacters(in: .whitespacesAndNewlines)
                    let end = r.range.end.seconds
                    if !text.isEmpty {
                        emit(["t": "final", "text": text, "a0": r.range.start.seconds, "a1": end])
                    }
                    if end.isFinite { state.setCut(end) }
                }
                health.resultsEnded("准的")
            } catch {
                health.resultsFailed("准的", error)
            }
        }

        try await anFast.start(inputSequence: sFast)
        if let an = anAcc { try await an.start(inputSequence: sAcc) }
        emit(["t": "ready", "rate": 16000, "mode": dual ? "dual" : "fast_only", "dictation": choice.dictation])

        func makeBuffer(_ data: Data) -> AVAudioPCMBuffer? {
            let n = data.count / 2
            guard n > 0, let src = AVAudioPCMBuffer(pcmFormat: inFmt, frameCapacity: AVAudioFrameCount(n))
            else { return nil }
            src.frameLength = AVAudioFrameCount(n)
            _ = data.withUnsafeBytes { raw in
                memcpy(src.int16ChannelData![0], raw.baseAddress!, n * 2)
            }
            guard let conv = conv else { return src }
            let cap = AVAudioFrameCount(Double(n) * fmt.sampleRate / 16000) + 32
            guard let out = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: cap) else { return nil }
            var fed = false
            var err: NSError?
            conv.convert(to: out, error: &err) { _, st in
                if fed {
                    st.pointee = .noDataNow
                    return nil
                }
                fed = true
                st.pointee = .haveData
                return src
            }
            return err == nil ? out : nil
        }
        func copyOf(_ b: AVAudioPCMBuffer) -> AVAudioPCMBuffer? {
            guard let c = AVAudioPCMBuffer(pcmFormat: b.format, frameCapacity: b.frameLength) else { return nil }
            c.frameLength = b.frameLength
            let src = UnsafeMutableAudioBufferListPointer(b.mutableAudioBufferList)
            let dst = UnsafeMutableAudioBufferListPointer(c.mutableAudioBufferList)
            for k in 0..<min(src.count, dst.count) {
                if let s = src[k].mData, let d = dst[k].mData {
                    memcpy(d, s, Int(min(src[k].mDataByteSize, dst[k].mDataByteSize)))
                }
            }
            return c
        }

        let (cmds, cmdCont) = AsyncStream<Cmd>.makeStream()
        startReader(cmdCont)
        var fedSamples: Int64 = 0
        var lastFlush: Task<Void, Never>? = nil
        let finalizeFast = ProcessInfo.processInfo.environment["ASRD_FAST_FINALIZE"] != "0"

        for await cmd in cmds {
            switch cmd {
            case .audio(let data):
                guard let buf = makeBuffer(data) else { continue }
                fedSamples += Int64(data.count / 2)
                if anAcc != nil, let c = copyOf(buf) { cAcc.yield(AnalyzerInput(buffer: c)) }
                cFast.yield(AnalyzerInput(buffer: buf))
            case .flush(let seq):
                // 定稿不能挡住喂声音：实测一停喂，finalize 就永远不返回（它要靠后面的声音推着走）。
                // 所以放到单独的任务里做，多个定稿按顺序排队。
                let t = Double(fedSamples) / 16000
                let prev = lastFlush
                lastFlush = Task {
                    await prev?.value
                    // 实测：声音刚塞进去就立刻 finalize，有时会永远不返回（分析器还没来得及取走数据）。
                    // 等 50 毫秒就没事。
                    try? await Task.sleep(nanoseconds: 50_000_000)
                    var failure: Error? = nil
                    do {
                        if let an = anAcc {
                            if finalizeFast { Task { try? await anFast.finalize(through: nil) } }
                            try await an.finalize(through: nil)
                        } else {
                            try await anFast.finalize(through: nil)
                        }
                    } catch {
                        failure = error
                    }
                    health.finalizeResult(failure)
                    state.setCut(t)
                    emit(["t": "flushed", "seq": Int(seq), "at": t])
                }
            case .end:
                health.setEnding()
                // 兜底：下面任何一步卡住（实测停喂声音后 finalize 可能永远不返回），3 秒后也一定退出，
                // 不会在 engine 被强杀后一直留在后台
                DispatchQueue.global().asyncAfter(deadline: .now() + 3) { exit(0) }
                if let lf = lastFlush {
                    // 还没返回的定稿最多等 1 秒
                    let (done, doneCont) = AsyncStream<Void>.makeStream()
                    Task {
                        await lf.value
                        doneCont.yield()
                    }
                    Task {
                        try? await Task.sleep(nanoseconds: 1_000_000_000)
                        doneCont.yield()
                    }
                    for await _ in done { break }
                }
                cFast.finish()
                cAcc.finish()
                try? await anFast.finalizeAndFinishThroughEndOfInput()
                if let an = anAcc { try? await an.finalizeAndFinishThroughEndOfInput() }
                _ = await tFast.value
                _ = await tAcc.value
                emit(["t": "bye"])
                return
            }
        }
    }
}
