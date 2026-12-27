// syscap — 把 Mac 正在播放的系统声音抓下来，转成 16 kHz 单声道 s16le 写到 stdout。
// 办法：Core Audio process tap（macOS 14.2+）+ 只含这个 tap 的私有 aggregate device。
// 不改系统输出、不静音、不装驱动。
//
// stdout 只有 PCM；stderr 每秒一行 JSON 状态，其余是普通日志（以 [syscap] 开头）。
//
// 用法: syscap [--seconds N] [--pid PID]... [--with-output-device] [--quiet]
//              [--zero-rebuild-secs 10] [--no-pad]
//
// 和原型的区别：
//  1. 音频回调只往环形缓冲写，转换和写 stdout 在另一个线程；
//  2. 按（不含睡眠的）时钟补 0：没人出声时系统根本不给数据，这里保证每秒照样写出 16000 个点；
//  3. 只有「别的程序在出声、我却抓不到」才重建 tap，间隔逐步拉长；
//  4. 3 秒没回调的看门狗；睡眠唤醒后重建一次。
import AVFoundation
import AppKit
import CoreAudio
import Foundation

// ---------- 参数 ----------
let outRate: Double = 16000
var limitSeconds: Double = 0
var withOutputDevice = false
var quiet = false
var noPad = false
var zeroRebuildSecs = 10
var onlyPIDs: [pid_t] = []
do {
    var it = CommandLine.arguments.dropFirst().makeIterator()
    while let a = it.next() {
        switch a {
        case "--seconds": limitSeconds = Double(it.next() ?? "") ?? 0
        case "--with-output-device": withOutputDevice = true
        case "--quiet": quiet = true
        case "--no-pad": noPad = true
        case "--zero-rebuild-secs": zeroRebuildSecs = Int(it.next() ?? "") ?? 10
        case "--pid": if let v = pid_t(it.next() ?? "") { onlyPIDs.append(v) }
        case "-h", "--help":
            FileHandle.standardError.write(
                "usage: syscap [--seconds N] [--pid PID]... [--with-output-device] [--quiet] [--zero-rebuild-secs N] [--no-pad]\n"
                    .data(using: .utf8)!)
            exit(0)
        default:
            FileHandle.standardError.write("unknown arg: \(a)\n".data(using: .utf8)!)
            exit(2)
        }
    }
}

let errLock = NSLock()
func errWrite(_ s: String) {
    errLock.lock()
    FileHandle.standardError.write((s + "\n").data(using: .utf8)!)
    errLock.unlock()
}
func log(_ s: String) { errWrite("[syscap] \(s)") }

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

/// 现在有没有「别的程序」在往输出设备送声音
func othersPlaying() -> Bool {
    var a = addr(kAudioHardwarePropertyProcessObjectList)
    var size: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(AudioObjectID(kAudioObjectSystemObject), &a, 0, nil, &size) == noErr,
        size >= 4
    else { return false }
    var ids = [AudioObjectID](repeating: 0, count: Int(size) / 4)
    guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &a, 0, nil, &size, &ids) == noErr
    else { return false }
    let me = getpid()
    for id in ids.prefix(Int(size) / 4) {
        var running: UInt32 = 0
        var s = UInt32(4)
        var ra = addr(kAudioProcessPropertyIsRunningOutput)
        guard AudioObjectGetPropertyData(id, &ra, 0, nil, &s, &running) == noErr, running != 0 else { continue }
        var pid: pid_t = 0
        var ps = UInt32(MemoryLayout<pid_t>.size)
        var pa = addr(kAudioProcessPropertyPID)
        AudioObjectGetPropertyData(id, &pa, 0, nil, &ps, &pid)
        if pid != me { return true }
    }
    return false
}

// ---------- 环形缓冲（单声道 float，采样率 = tap 的采样率） ----------
final class Ring {
    private var buf: [Float]
    private var head = 0  // 下一个要读的位置
    private var count = 0
    private var lock = os_unfair_lock()
    private(set) var overflow: Int64 = 0  // 因为满了被丢掉的采样数
    private(set) var callbacks: Int64 = 0

    init(capacity: Int) { buf = [Float](repeating: 0, count: capacity) }

    /// 音频回调里调：不分配内存。chans 个声道混成单声道写进去。
    func writeMixed(_ ptrs: UnsafeMutableAudioBufferListPointer, frames: Int, interleavedChannels: Int) {
        os_unfair_lock_lock(&lock)
        callbacks += 1
        let cap = buf.count
        var n = frames
        if n > cap { n = cap }
        // 满了：丢最旧的
        let free = cap - count
        if n > free {
            let drop = n - free
            head = (head + drop) % cap
            count -= drop
            overflow += Int64(drop)
        }
        var w = (head + count) % cap
        if interleavedChannels > 0 {
            let p = ptrs[0].mData!.assumingMemoryBound(to: Float.self)
            let inv = 1.0 / Float(interleavedChannels)
            for i in 0..<n {
                var s: Float = 0
                for c in 0..<interleavedChannels { s += p[i * interleavedChannels + c] }
                buf[w] = s * inv
                w += 1
                if w == cap { w = 0 }
            }
        } else {
            let nb = ptrs.count
            let inv = 1.0 / Float(max(nb, 1))
            for i in 0..<n {
                var s: Float = 0
                for b in 0..<nb {
                    if let d = ptrs[b].mData { s += d.assumingMemoryBound(to: Float.self)[i] }
                }
                buf[w] = s * inv
                w += 1
                if w == cap { w = 0 }
            }
        }
        count += n
        os_unfair_lock_unlock(&lock)
    }

    /// 写线程里调：把攒着的全取走
    func drain(into out: inout [Float]) -> (callbacks: Int64, overflow: Int64) {
        os_unfair_lock_lock(&lock)
        let cap = buf.count
        out.removeAll(keepingCapacity: true)
        var r = head
        for _ in 0..<count {
            out.append(buf[r])
            r += 1
            if r == cap { r = 0 }
        }
        head = (head + count) % cap
        count = 0
        let res = (callbacks, overflow)
        os_unfair_lock_unlock(&lock)
        return res
    }
}

// ---------- 抓取会话：一个 tap + 一个 aggregate device ----------
final class Session {
    var tapID = AudioObjectID(kAudioObjectUnknown)
    var aggID = AudioObjectID(kAudioObjectUnknown)
    var procID: AudioDeviceIOProcID?
    var srcRate: Double = 48000
    var ring = Ring(capacity: 96000)
    var monoFormat: AVAudioFormat?
    var converter: AVAudioConverter?
    let dstFormat = AVAudioFormat(
        commonFormat: .pcmFormatFloat32, sampleRate: outRate, channels: 1, interleaved: false)!
    let ioQueue = DispatchQueue(label: "syscap.io", qos: .userInteractive)
    var scratch: [Float] = []

    func start() throws {
        let desc: CATapDescription
        if onlyPIDs.isEmpty {
            desc = CATapDescription(stereoGlobalTapButExcludeProcesses: [])
        } else {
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

        var fa = addr(kAudioTapPropertyFormat)
        var asbd = AudioStreamBasicDescription()
        var size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        st = AudioObjectGetPropertyData(tapID, &fa, 0, nil, &size, &asbd)
        guard st == noErr else { throw err("kAudioTapPropertyFormat", st) }
        guard let sf = AVAudioFormat(streamDescription: &asbd) else {
            throw NSError(domain: "syscap", code: 1, userInfo: [NSLocalizedDescriptionKey: "bad tap format"])
        }
        srcRate = sf.sampleRate
        ring = Ring(capacity: Int(srcRate * 2))  // 2 秒
        scratch.reserveCapacity(Int(srcRate * 2))
        monoFormat = AVAudioFormat(
            commonFormat: .pcmFormatFloat32, sampleRate: sf.sampleRate, channels: 1, interleaved: false)
        converter = AVAudioConverter(from: monoFormat!, to: dstFormat)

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

        log("tap ok: \(Int(sf.sampleRate)) Hz, \(sf.channelCount) ch, interleaved=\(sf.isInterleaved); 当前输出设备: \(outName)")

        let bytesPerFrame = max(Int(asbd.mBytesPerFrame), 1)
        let ring = self.ring
        st = AudioDeviceCreateIOProcIDWithBlock(&procID, aggID, ioQueue) { _, inInputData, _, _, _ in
            let abl = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: inInputData))
            guard abl.count > 0, abl[0].mData != nil, abl[0].mDataByteSize > 0 else { return }
            if abl.count == 1 {
                let nCh = max(Int(abl[0].mNumberChannels), 1)
                let frames = Int(abl[0].mDataByteSize) / bytesPerFrame
                ring.writeMixed(abl, frames: frames, interleavedChannels: nCh)
            } else {
                let frames = Int(abl[0].mDataByteSize) / 4
                ring.writeMixed(abl, frames: frames, interleavedChannels: 0)
            }
        }
        guard st == noErr, procID != nil else { throw err("AudioDeviceCreateIOProcIDWithBlock", st) }
        st = AudioDeviceStart(aggID, procID)
        guard st == noErr else { throw err("AudioDeviceStart", st) }
    }

    /// tap 现在的采样率（读不到返回 nil）
    func currentTapRate() -> Double? {
        guard tapID != kAudioObjectUnknown else { return nil }
        var fa = addr(kAudioTapPropertyFormat)
        var asbd = AudioStreamBasicDescription()
        var size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        guard AudioObjectGetPropertyData(tapID, &fa, 0, nil, &size, &asbd) == noErr, asbd.mSampleRate > 0
        else { return nil }
        return asbd.mSampleRate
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

    /// 写线程里调：取出环形缓冲里的数据，转成 16 kHz，追加到 out
    func pull(into out: inout [Int16]) -> (callbacks: Int64, overflow: Int64) {
        let stat = ring.drain(into: &scratch)
        let n = scratch.count
        guard n > 0, let mf = monoFormat, let conv = converter,
            let inBuf = AVAudioPCMBuffer(pcmFormat: mf, frameCapacity: AVAudioFrameCount(n))
        else { return stat }
        inBuf.frameLength = AVAudioFrameCount(n)
        scratch.withUnsafeBufferPointer { src in
            inBuf.floatChannelData![0].update(from: src.baseAddress!, count: n)
        }
        let cap = AVAudioFrameCount(Double(n) * outRate / mf.sampleRate) + 64
        guard let outBuf = AVAudioPCMBuffer(pcmFormat: dstFormat, frameCapacity: cap) else { return stat }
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
            return stat
        }
        let m = Int(outBuf.frameLength)
        let f = outBuf.floatChannelData![0]
        for i in 0..<m { out.append(Int16(max(-1, min(1, f[i])) * 32767)) }
        return stat
    }
}

// ---------- 全局状态 ----------
signal(SIGPIPE, SIG_IGN)
let sessionLock = NSLock()  // 保护 session 的替换（写线程 vs 控制队列）
var session: Session? = nil
let control = DispatchQueue(label: "syscap.control")
var finishing = false

// 统计（写线程写，控制队列读，用 statLock 保护）
let statLock = NSLock()
var written: Int64 = 0  // 一共写出去多少个采样（含补的 0）
var padded: Int64 = 0  // 其中补的 0
var winReal: Int64 = 0  // 最近 1 秒：真数据采样数
var winNonZero: Int64 = 0  // 最近 1 秒：非 0 采样数
var winSumSq: Double = 0
var winPeak: Float = 0
var totalNonZero: Int64 = 0
var totalPeak: Float = 0
var cbTotal: Int64 = 0  // 回调总次数（跨 session 累加）
var cbBase: Int64 = 0
var overflowTotal: Int64 = 0  // 因缓冲满丢掉的（按源采样率）
var overflowBase: Int64 = 0
var overflowSecs: Double = 0
var skippedSecs: Double = 0  // 写线程卡太久，直接跳过没补的时间
var rebuilds = 0

func finish(code: Int32) -> Never {
    if !finishing {
        finishing = true
        sessionLock.lock()
        session?.stop()
        sessionLock.unlock()
        statLock.lock()
        let obj: [String: Any] = [
            "done": true, "secs": Double(written) / outRate, "nonzero": totalNonZero,
            "peak": Double(totalPeak), "padded_total_secs": Double(padded) / outRate,
            "callbacks": cbTotal, "rebuilds": rebuilds, "dropped": overflowSecs + skippedSecs,
        ]
        statLock.unlock()
        if let d = try? JSONSerialization.data(withJSONObject: obj), let s = String(data: d, encoding: .utf8) {
            errWrite(s)
        }
    }
    exit(code)
}

func writeAll(_ p: UnsafeRawPointer, _ count: Int) {
    var off = 0
    while off < count {
        let r = write(1, p + off, count - off)
        if r < 0 {
            if errno == EINTR { continue }
            finish(code: errno == EPIPE ? 0 : 1)  // 下游关了就收工
        }
        off += r
    }
}

func startSession() -> Bool {
    let s = Session()
    do {
        try s.start()
    } catch {
        log("启动失败: \(error.localizedDescription)")
        s.stop()
        return false
    }
    sessionLock.lock()
    session = s
    sessionLock.unlock()
    return true
}

/// 整套拆掉重建（控制队列里调）
func rebuild(_ why: String) {
    log("重建 tap：\(why)")
    sessionLock.lock()
    let old = session
    session = nil
    sessionLock.unlock()
    if let old = old {
        old.stop()
        // 旧 session 的计数并进基数
        var tmp: [Float] = []
        let st = old.ring.drain(into: &tmp)
        statLock.lock()
        cbBase += st.callbacks
        overflowBase += st.overflow
        overflowSecs = Double(overflowBase) / max(old.srcRate, 1)
        statLock.unlock()
    }
    usleep(300_000)  // 设备刚切换时系统还没稳，稍等再建
    if startSession() {
        statLock.lock()
        rebuilds += 1  // 只数重建成功的
        statLock.unlock()
    } else {
        log("重建失败，下一轮再试")
    }
}

// ---------- 写线程：取数据、补 0、写 stdout ----------
let t0 = DispatchTime.now().uptimeNanoseconds  // 不含睡眠的时钟
func elapsedSecs() -> Double { Double(DispatchTime.now().uptimeNanoseconds - t0) / 1e9 }

let padLag: Int64 = 2400  // 落后时钟 150 毫秒以上才开始补 0（给正常的抖动留余量）
let padKeep: Int64 = 1600  // 补完后仍落后 100 毫秒
let zeros = [Int16](repeating: 0, count: 16000)

let writer = Thread {
    var out: [Int16] = []
    out.reserveCapacity(32000)
    while true {
        usleep(32_000)
        out.removeAll(keepingCapacity: true)
        sessionLock.lock()
        let s = session
        var st: (callbacks: Int64, overflow: Int64) = (0, 0)
        if let s = s { st = s.pull(into: &out) }
        let rate = s?.srcRate ?? 48000
        sessionLock.unlock()

        var nz: Int64 = 0
        var sumSq: Double = 0
        var peak: Float = 0
        for v in out {
            if v != 0 { nz += 1 }
            let f = Float(v) / 32768
            sumSq += Double(f * f)
            if abs(f) > peak { peak = abs(f) }
        }
        if !out.isEmpty {
            out.withUnsafeBytes { writeAll($0.baseAddress!, out.count * 2) }
        }
        var padN: Int64 = 0
        var skipped: Double = 0
        statLock.lock()
        written += Int64(out.count)
        let target = Int64(elapsedSecs() * outRate)
        statLock.unlock()
        if !noPad && out.isEmpty {
            statLock.lock()
            var behind = target - written
            if behind > Int64(outRate * 3) {
                // 卡了很久（比如进程被挂起）：不补那么多，直接跳过去
                let skip = behind - padKeep
                skipped = Double(skip) / outRate
                written += skip
                behind = padKeep
            }
            statLock.unlock()
            if behind > padLag {
                padN = behind - padKeep
                var left = Int(padN)
                while left > 0 {
                    let k = min(left, zeros.count)
                    zeros.withUnsafeBytes { writeAll($0.baseAddress!, k * 2) }
                    left -= k
                }
            }
        }
        statLock.lock()
        written += padN
        padded += padN
        skippedSecs += skipped
        winReal += Int64(out.count)
        winNonZero += nz
        winSumSq += sumSq
        if peak > winPeak { winPeak = peak }
        totalNonZero += nz
        if peak > totalPeak { totalPeak = peak }
        if s != nil {
            cbTotal = cbBase + st.callbacks
            overflowTotal = overflowBase + st.overflow
            overflowSecs = Double(overflowTotal) / max(rate, 1)
        }
        statLock.unlock()
    }
}

// ---------- 主流程 ----------
let backoff = [30, 60, 120, 300]  // 重建过之后，下次最少等多少秒
var backoffIndex = 0  // 已经连续重建了几次（抓到声音就清零）
var quietRun = 0  // 「有人在放、我却没抓到非 0 数据」连续了几秒
if !startSession() {
    log("如果是权限问题：系统设置 → 隐私与安全性 → 屏幕与系统音频录制 →「仅系统音频录制」里把启动本程序的终端 App 打开")
    exit(1)
}
writer.qualityOfService = .userInitiated
writer.start()

// 默认输出设备变了（比如蓝牙耳机连上/断开）：重建
var defAddr = addr(kAudioHardwarePropertyDefaultOutputDevice)
var deviceChangeGen = 0
AudioObjectAddPropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject), &defAddr, control) { _, _ in
    // 系统有时一次切换会连着通知几下，最后一下才是稳定状态：
    // 等最后一次通知过去 0.5 秒再重建（不是只处理第一下、把后面的丢掉）
    deviceChangeGen += 1
    let gen = deviceChangeGen
    control.asyncAfter(deadline: .now() + 0.5) {
        guard gen == deviceChangeGen else { return }
        rebuild("默认输出设备变了")
        backoffIndex = 0
        quietRun = 0
    }
}

// 睡眠唤醒后 2 秒重建一次
NSWorkspace.shared.notificationCenter.addObserver(
    forName: NSWorkspace.didWakeNotification, object: nil, queue: nil
) { _ in
    control.asyncAfter(deadline: .now() + 2) {
        rebuild("睡眠唤醒")
        backoffIndex = 0
        quietRun = 0
    }
}

// 每秒：报状态 + 判断要不要重建
var noCbRun = 0  // 「有人在放、却没有回调」连续了几秒
var everNonZero = false  // 这次运行里抓到过非 0 的声音（说明权限没问题）
var zeroSecs = 0  // 连续多少秒没抓到非 0 数据（不管有没有人在放）
var paddedRun = 0  // 连续多少秒有补 0
var lastCb: Int64 = 0
var lastPadded: Int64 = 0
var ticks = 0.0

let ticker = DispatchSource.makeTimerSource(queue: control)
ticker.schedule(deadline: .now() + 1, repeating: 1)
ticker.setEventHandler {
    ticks += 1
    let playing = othersPlaying()
    statLock.lock()
    let real = winReal
    let nz = winNonZero
    let rms = real > 0 ? (winSumSq / Double(real)).squareRoot() : 0
    let peak = winPeak
    winReal = 0
    winNonZero = 0
    winSumSq = 0
    winPeak = 0
    let cb = cbTotal
    let pad = padded
    let dropped = overflowSecs + skippedSecs
    let rb = rebuilds
    statLock.unlock()

    let cbDelta = cb - lastCb
    lastCb = cb
    if nz > 0 { everNonZero = true }

    // 设备没换但采样率变了（蓝牙耳机切到通话模式、在「音频 MIDI 设置」里改采样率）：
    // 不重建的话会按旧采样率去转换，声音变速变调，识别全乱
    sessionLock.lock()
    let curSession = session
    sessionLock.unlock()
    if let s = curSession, let r = s.currentTapRate(), abs(r - s.srcRate) > 1 {
        rebuild("采样率从 \(Int(s.srcRate)) 变成了 \(Int(r))")
        backoffIndex = 0
        quietRun = 0
        noCbRun = 0
        return
    }
    let padDelta = pad - lastPadded
    lastPadded = pad
    zeroSecs = nz > 0 ? 0 : zeroSecs + 1
    paddedRun = padDelta > 0 ? paddedRun + 1 : 0

    if nz > 0 {
        quietRun = 0
        noCbRun = 0
        backoffIndex = 0
    } else if playing {
        quietRun += 1
        noCbRun = cbDelta == 0 ? noCbRun + 1 : 0
    } else {
        quietRun = 0
        noCbRun = 0
    }

    if !quiet {
        let obj: [String: Any] = [
            "rms": (rms * 100000).rounded() / 100000, "peak": Double((peak * 10000).rounded() / 10000),
            "zero_secs": zeroSecs, "padded_secs": paddedRun, "playing": playing, "rebuilds": rb,
            "dropped": (dropped * 1000).rounded() / 1000, "callbacks": cb, "had_audio": everNonZero,
        ]
        if let d = try? JSONSerialization.data(withJSONObject: obj), let s = String(data: d, encoding: .utf8) {
            errWrite(s)
        }
    }

    if zeroRebuildSecs > 0 {
        // 第一次：10 秒抓不到（或 3 秒连回调都没有）就重建；之后按 30/60/120/300 秒拉长
        let need = backoffIndex == 0 ? zeroRebuildSecs : backoff[min(backoffIndex - 1, backoff.count - 1)]
        let watchdog = backoffIndex == 0 && noCbRun >= 3
        // 之前抓到过声音（权限没问题），现在回调照常来、只是数据全是 0：
        // 多半是那个程序开着输出却在放静音（暂停的视频、待机的通话软件）。重建一次试试就够了，不反复重建。
        let silentApp = everNonZero && cbDelta > 0 && backoffIndex >= 1
        if (quietRun >= need && !silentApp) || watchdog {
            rebuild(watchdog ? "有程序在出声，但 3 秒没有任何回调" : "有程序在出声，但 \(quietRun) 秒没抓到声音")
            backoffIndex += 1
            quietRun = 0
            noCbRun = 0
        }
    }

    if limitSeconds > 0 && ticks >= limitSeconds {
        usleep(50_000)
        finish(code: 0)
    }
}
ticker.resume()

var sigSources: [DispatchSourceSignal] = []
for sig in [SIGINT, SIGTERM] {
    signal(sig, SIG_IGN)
    let src = DispatchSource.makeSignalSource(signal: sig, queue: control)
    src.setEventHandler { finish(code: 0) }
    src.resume()
    sigSources.append(src)
}

// 父进程没了（stdout 管道断了）会在 writeAll 里收工；这里跑主循环，让睡眠唤醒通知能送到
RunLoop.main.run()
