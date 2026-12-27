// syscap — 把 Mac 正在播放的系统声音抓下来，转成 16 kHz 单声道 PCM 写到 stdout。
// 办法：Core Audio process tap（macOS 14.2+）+ 只含这个 tap 的私有 aggregate device。
// 不改系统输出、不静音、不装驱动。日志全部走 stderr，stdout 只有 PCM。
//
// 用法: syscap [--rate 16000] [--f32] [--seconds N] [--pid PID]... [--with-output-device] [--quiet]

import AVFoundation
import CoreAudio
import Foundation

// ---------- 参数 ----------
var outRate: Double = 16000
var outF32 = false
var limitSeconds: Double = 0
var withOutputDevice = false
var quiet = false
var onlyPIDs: [pid_t] = []
do {
    var it = CommandLine.arguments.dropFirst().makeIterator()
    while let a = it.next() {
        switch a {
        case "--rate": outRate = Double(it.next() ?? "") ?? 16000
        case "--f32": outF32 = true
        case "--seconds": limitSeconds = Double(it.next() ?? "") ?? 0
        case "--with-output-device": withOutputDevice = true
        case "--quiet": quiet = true
        case "--pid": if let v = pid_t(it.next() ?? "") { onlyPIDs.append(v) }
        case "-h", "--help":
            FileHandle.standardError.write(
                "usage: syscap [--rate 16000] [--f32] [--seconds N] [--pid PID]... [--with-output-device] [--quiet]\n"
                    .data(using: .utf8)!)
            exit(0)
        default:
            FileHandle.standardError.write("unknown arg: \(a)\n".data(using: .utf8)!)
            exit(2)
        }
    }
}

func log(_ s: String) {
    FileHandle.standardError.write("[syscap] \(s)\n".data(using: .utf8)!)
}

func fourcc(_ s: OSStatus) -> String {
    let u = UInt32(bitPattern: s)
    let bytes = [UInt8(u >> 24 & 0xff), UInt8(u >> 16 & 0xff), UInt8(u >> 8 & 0xff), UInt8(u & 0xff)]
    if bytes.allSatisfy({ $0 >= 32 && $0 < 127 }) {
        return "'\(String(bytes: bytes, encoding: .ascii)!)' (\(s))"
    }
    return "\(s)"
}

// ---------- Core Audio 小工具 ----------
func addr(_ sel: AudioObjectPropertySelector) -> AudioObjectPropertyAddress {
    AudioObjectPropertyAddress(
        mSelector: sel, mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain)
}

func defaultOutputDevice() -> AudioDeviceID {
    var a = addr(kAudioHardwarePropertyDefaultOutputDevice)
    var dev = AudioDeviceID(kAudioObjectUnknown)
    var size = UInt32(MemoryLayout<AudioDeviceID>.size)
    AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &a, 0, nil, &size, &dev)
    return dev
}

func stringProp(_ obj: AudioObjectID, _ sel: AudioObjectPropertySelector) -> String? {
    var a = addr(sel)
    var size = UInt32(MemoryLayout<CFString?>.size)
    var cf: Unmanaged<CFString>?
    let st = AudioObjectGetPropertyData(obj, &a, 0, nil, &size, &cf)
    guard st == noErr, let v = cf else { return nil }
    return v.takeRetainedValue() as String
}

/// 进程号 → Core Audio 的进程对象（只有正在用音频的进程才有）
func processObject(_ pid: pid_t) -> AudioObjectID? {
    var a = addr(kAudioHardwarePropertyTranslatePIDToProcessObject)
    var p = pid
    var obj = AudioObjectID(kAudioObjectUnknown)
    var size = UInt32(MemoryLayout<AudioObjectID>.size)
    let st = AudioObjectGetPropertyData(
        AudioObjectID(kAudioObjectSystemObject), &a, UInt32(MemoryLayout<pid_t>.size), &p, &size, &obj)
    return (st == noErr && obj != kAudioObjectUnknown) ? obj : nil
}

// ---------- 抓取会话：一个 tap + 一个 aggregate device ----------
final class Session {
    var tapID = AudioObjectID(kAudioObjectUnknown)
    var aggID = AudioObjectID(kAudioObjectUnknown)
    var procID: AudioDeviceIOProcID?
    var srcFormat: AVAudioFormat?
    var monoFormat: AVAudioFormat?
    var converter: AVAudioConverter?
    let dstFormat = AVAudioFormat(
        commonFormat: .pcmFormatFloat32, sampleRate: outRate, channels: 1, interleaved: false)!
    let work = DispatchQueue(label: "syscap.convert")
    let ioQueue = DispatchQueue(label: "syscap.io", qos: .userInteractive)

    // 统计（只在 work 队列里改）
    var framesOut: Int64 = 0
    var sumSq: Double = 0
    var peak: Float = 0
    var winSumSq: Double = 0
    var winFrames: Int64 = 0
    var callbacks: Int64 = 0

    func start() throws {
        // 1) 全局 tap：所有进程送到输出的声音，混成立体声；不静音（用户照常听得到）
        let desc: CATapDescription
        if onlyPIDs.isEmpty {
            desc = CATapDescription(stereoGlobalTapButExcludeProcesses: [])
        } else {
            // 只抓指定进程（比如只抓浏览器，不抓提示音）
            let objs = onlyPIDs.compactMap { processObject($0) }
            guard !objs.isEmpty else {
                throw NSError(
                    domain: "syscap", code: 2,
                    userInfo: [NSLocalizedDescriptionKey: "--pid 指定的进程现在没有在用音频"])
            }
            desc = CATapDescription(stereoMixdownOfProcesses: objs)
        }
        desc.uuid = UUID()
        desc.name = "live-subs-tap"
        desc.isPrivate = true
        desc.muteBehavior = .unmuted
        var st = AudioHardwareCreateProcessTap(desc, &tapID)
        guard st == noErr else { throw err("AudioHardwareCreateProcessTap", st) }

        // 2) tap 的格式
        var fa = addr(kAudioTapPropertyFormat)
        var asbd = AudioStreamBasicDescription()
        var size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        st = AudioObjectGetPropertyData(tapID, &fa, 0, nil, &size, &asbd)
        guard st == noErr else { throw err("kAudioTapPropertyFormat", st) }
        guard let sf = AVAudioFormat(streamDescription: &asbd) else {
            throw NSError(domain: "syscap", code: 1, userInfo: [NSLocalizedDescriptionKey: "bad tap format"])
        }
        srcFormat = sf
        monoFormat = AVAudioFormat(
            commonFormat: .pcmFormatFloat32, sampleRate: sf.sampleRate, channels: 1, interleaved: false)
        converter = AVAudioConverter(from: monoFormat!, to: dstFormat)

        // 3) 私有 aggregate device，里面挂这个 tap
        let outDev = defaultOutputDevice()
        let outUID = stringProp(outDev, kAudioDevicePropertyDeviceUID) ?? ""
        let outName = stringProp(outDev, kAudioObjectPropertyName) ?? "?"
        var dict: [String: Any] = [
            kAudioAggregateDeviceNameKey: "live-subs-agg",
            kAudioAggregateDeviceUIDKey: "live-subs-agg-" + UUID().uuidString,
            kAudioAggregateDeviceIsPrivateKey: true,
            kAudioAggregateDeviceIsStackedKey: false,
            kAudioAggregateDeviceTapAutoStartKey: true,
            kAudioAggregateDeviceTapListKey: [
                [
                    kAudioSubTapUIDKey: desc.uuid.uuidString,
                    kAudioSubTapDriftCompensationKey: true,
                ]
            ],
        ]
        if withOutputDevice {
            dict[kAudioAggregateDeviceMainSubDeviceKey] = outUID
            dict[kAudioAggregateDeviceSubDeviceListKey] = [[kAudioSubDeviceUIDKey: outUID]]
        }
        st = AudioHardwareCreateAggregateDevice(dict as CFDictionary, &aggID)
        guard st == noErr else { throw err("AudioHardwareCreateAggregateDevice", st) }

        log(
            "tap ok: \(Int(sf.sampleRate)) Hz, \(sf.channelCount) ch, interleaved=\(sf.isInterleaved); "
                + "当前输出设备: \(outName); 输出 \(Int(outRate)) Hz mono \(outF32 ? "f32le" : "s16le")")

        // 4) IOProc：只做拷贝，转换放到别的队列
        let bytesPerFrame = Int(asbd.mBytesPerFrame)
        st = AudioDeviceCreateIOProcIDWithBlock(&procID, aggID, ioQueue) {
            [weak self] _, inInputData, _, _, _ in
            guard let self = self else { return }
            let abl = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: inInputData))
            guard abl.count > 0, let first = abl[0].mData, abl[0].mDataByteSize > 0 else { return }
            let nCh = Int(abl[0].mNumberChannels)
            if abl.count == 1 {
                // 交织（interleaved）：一个 buffer 里 LRLR…
                let frames = Int(abl[0].mDataByteSize) / max(bytesPerFrame, 1)
                let data = Data(bytes: first, count: frames * nCh * 4)
                self.work.async { self.process(interleaved: data, frames: frames, channels: nCh) }
            } else {
                // 非交织：每个声道一个 buffer
                let frames = Int(abl[0].mDataByteSize) / 4
                var planes: [Data] = []
                for b in abl { if let p = b.mData { planes.append(Data(bytes: p, count: frames * 4)) } }
                self.work.async { self.process(planes: planes, frames: frames) }
            }
        }
        guard st == noErr, procID != nil else { throw err("AudioDeviceCreateIOProcIDWithBlock", st) }
        st = AudioDeviceStart(aggID, procID)
        guard st == noErr else { throw err("AudioDeviceStart", st) }
    }

    func stop() {
        if aggID != kAudioObjectUnknown {
            if let p = procID {
                AudioDeviceStop(aggID, p)
                AudioDeviceDestroyIOProcID(aggID, p)
            }
            AudioHardwareDestroyAggregateDevice(aggID)
        }
        if tapID != kAudioObjectUnknown { AudioHardwareDestroyProcessTap(tapID) }
        procID = nil
        aggID = AudioObjectID(kAudioObjectUnknown)
        tapID = AudioObjectID(kAudioObjectUnknown)
    }

    func err(_ what: String, _ st: OSStatus) -> NSError {
        NSError(
            domain: "syscap", code: Int(st),
            userInfo: [NSLocalizedDescriptionKey: "\(what) failed: \(fourcc(st))"])
    }

    func process(interleaved data: Data, frames: Int, channels: Int) {
        var mono = [Float](repeating: 0, count: frames)
        data.withUnsafeBytes { raw in
            let p = raw.bindMemory(to: Float.self)
            let inv = 1.0 / Float(channels)
            for i in 0..<frames {
                var s: Float = 0
                for c in 0..<channels { s += p[i * channels + c] }
                mono[i] = s * inv
            }
        }
        resampleAndWrite(mono)
    }

    func process(planes: [Data], frames: Int) {
        var mono = [Float](repeating: 0, count: frames)
        let inv = 1.0 / Float(max(planes.count, 1))
        for d in planes {
            d.withUnsafeBytes { raw in
                let p = raw.bindMemory(to: Float.self)
                for i in 0..<frames { mono[i] += p[i] * inv }
            }
        }
        resampleAndWrite(mono)
    }

    func resampleAndWrite(_ mono: [Float]) {
        callbacks += 1
        guard let mf = monoFormat, let conv = converter, !mono.isEmpty,
            let inBuf = AVAudioPCMBuffer(pcmFormat: mf, frameCapacity: AVAudioFrameCount(mono.count))
        else { return }
        inBuf.frameLength = AVAudioFrameCount(mono.count)
        mono.withUnsafeBufferPointer { src in
            inBuf.floatChannelData![0].update(from: src.baseAddress!, count: mono.count)
        }
        let cap = AVAudioFrameCount(Double(mono.count) * outRate / mf.sampleRate) + 64
        guard let outBuf = AVAudioPCMBuffer(pcmFormat: dstFormat, frameCapacity: cap) else { return }
        var fed = false
        var e: NSError?
        conv.convert(to: outBuf, error: &e) { _, status in
            if fed {
                status.pointee = .noDataNow
                return nil
            }
            fed = true
            status.pointee = .haveData
            return inBuf
        }
        if let e = e {
            log("convert error: \(e.localizedDescription)")
            return
        }
        let n = Int(outBuf.frameLength)
        guard n > 0 else { return }
        let f = outBuf.floatChannelData![0]
        for i in 0..<n {
            let v = f[i]
            winSumSq += Double(v * v)
            if abs(v) > peak { peak = abs(v) }
        }
        winFrames += Int64(n)
        framesOut += Int64(n)

        if outF32 {
            writeAll(UnsafeRawPointer(f), n * 4)
        } else {
            var s16 = [Int16](repeating: 0, count: n)
            for i in 0..<n { s16[i] = Int16(max(-1, min(1, f[i])) * 32767) }
            s16.withUnsafeBytes { writeAll($0.baseAddress!, n * 2) }
        }
    }

    func writeAll(_ p: UnsafeRawPointer, _ count: Int) {
        var off = 0
        while off < count {
            let r = write(1, p + off, count - off)
            if r < 0 {
                if errno == EINTR { continue }
                // 下游关了（EPIPE）就收工
                finish(code: errno == EPIPE ? 0 : 1)
            }
            off += r
        }
    }

    /// 每秒报一次音量（work 队列里调）
    func reportWindow() {
        let rms = winFrames > 0 ? (winSumSq / Double(winFrames)).squareRoot() : 0
        sumSq += winSumSq
        if !quiet {
            let db = rms > 0 ? 20 * log10(rms) : -160
            log(
                String(
                    format: "t=%.0fs rms=%.5f (%.1f dBFS) frames=%lld callbacks=%lld",
                    Double(framesOut) / outRate, rms, db, framesOut, callbacks))
        }
        winSumSq = 0
        winFrames = 0
    }
}

// ---------- 主流程 ----------
signal(SIGPIPE, SIG_IGN)
var session = Session()
let control = DispatchQueue(label: "syscap.control")
var finishing = false

func finish(code: Int32) -> Never {
    if !finishing {
        finishing = true
        session.stop()
        let total = session.sumSq + session.winSumSq
        let rms = session.framesOut > 0 ? (total / Double(session.framesOut)).squareRoot() : 0
        log(
            String(
                format: "done: %.2fs out, overall rms=%.5f peak=%.5f", Double(session.framesOut) / outRate,
                rms, session.peak))
    }
    exit(code)
}

func startSession() {
    do {
        try session.start()
    } catch {
        log("启动失败: \(error.localizedDescription)")
        log("如果是权限问题：系统设置 → 隐私与安全性 → 屏幕与系统音频录制 →「仅系统音频录制」里把启动本程序的终端 App 打开")
        session.stop()
        exit(1)
    }
}

startSession()

// 默认输出设备变了（比如蓝牙耳机连上/断开）：整套拆掉重建
var defAddr = addr(kAudioHardwarePropertyDefaultOutputDevice)
AudioObjectAddPropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject), &defAddr, control) { _, _ in
    log("默认输出设备变了，重建 tap")
    let old = session
    old.stop()
    // 等旧会话排队中的数据写完，再换新的（framesOut 接着算）
    old.work.sync {}
    let s = Session()
    s.framesOut = old.framesOut
    s.sumSq = old.sumSq + old.winSumSq
    s.peak = old.peak
    session = s
    // 设备刚切换时系统还没稳，稍等再建
    usleep(300_000)
    startSession()
}

let ticker = DispatchSource.makeTimerSource(queue: control)
ticker.schedule(deadline: .now() + 1, repeating: 1)
var elapsed = 0.0
ticker.setEventHandler {
    elapsed += 1
    let s = session
    s.work.sync { s.reportWindow() }
    if limitSeconds > 0 && elapsed >= limitSeconds {
        s.work.sync {}
        finish(code: 0)
    }
}
ticker.resume()

for sig in [SIGINT, SIGTERM] {
    signal(sig, SIG_IGN)
    let src = DispatchSource.makeSignalSource(signal: sig, queue: control)
    src.setEventHandler { finish(code: 0) }
    src.resume()
    _ = Unmanaged.passRetained(src as AnyObject)
}

dispatchMain()
