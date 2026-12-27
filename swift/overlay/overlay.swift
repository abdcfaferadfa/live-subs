// overlay — 日语 + 中文双行字幕悬浮窗（AppKit，只用 swiftc 编译）。
// stdin 一行一个 JSON：
//   {"op":"set","id":7,"ja":"今日はいい","ja_final":false,"zh":"今天","zh_final":false}
//   {"op":"drop","id":7}
//   {"op":"status","text":"声音抓取重启中","level":"warn","ttl":5}
//   {"op":"clear"}
// stdin 关闭时自己退出。
// 用法: overlay [--config '<JSON>'] [--pos-file PATH] [--reset-position]
import AppKit

// ---------- 配置 ----------
struct Config {
    var jaFont: CGFloat = 22
    var zhFont: CGFloat = 28
    var widthRatio: CGFloat = 0.7
    var maxWidth: CGFloat = 1400
    var bottomMargin: CGFloat = 60
    var maxEntries = 2
    var lingerSecs = 5.0
    var idleHideSecs = 6.0
    var showJa = true
    var clickThrough = false
}

var cfg = Config()
var posFile: String? = nil
var resetPosition = false
do {
    var it = CommandLine.arguments.dropFirst().makeIterator()
    while let a = it.next() {
        switch a {
        case "--config":
            if let s = it.next(), let d = s.data(using: .utf8),
                let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any]
            {
                func num(_ k: String) -> Double? { (o[k] as? NSNumber)?.doubleValue }
                if let v = num("ja_font_size") { cfg.jaFont = CGFloat(v) }
                if let v = num("zh_font_size") { cfg.zhFont = CGFloat(v) }
                if let v = num("width_ratio") { cfg.widthRatio = CGFloat(v) }
                if let v = num("max_width") { cfg.maxWidth = CGFloat(v) }
                if let v = num("bottom_margin") { cfg.bottomMargin = CGFloat(v) }
                if let v = num("max_entries") { cfg.maxEntries = max(1, Int(v)) }
                if let v = num("linger_secs") { cfg.lingerSecs = v }
                if let v = num("idle_hide_secs") { cfg.idleHideSecs = v }
                if let v = o["show_ja"] as? Bool { cfg.showJa = v }
                if let v = o["click_through"] as? Bool { cfg.clickThrough = v }
            }
        case "--pos-file": posFile = it.next()
        case "--reset-position": resetPosition = true
        default: break
        }
    }
}

final class SubPanel: NSPanel {
    override var canBecomeKey: Bool { false }  // 不抢焦点
    override var canBecomeMain: Bool { false }
}

struct Entry {
    var id: Int
    var ja = ""
    var jaFinal = false
    var zh = ""
    var zhFinal = false
    var zhFinalAt: Date? = nil
    var oldSince: Date? = nil  // 什么时候变成「旧的那条」
}

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
    var panel: SubPanel!
    var bg: NSView!
    var labels: [NSTextField] = []  // 每条两个：日语、中文
    let statusLabel = NSTextField(labelWithString: "")
    var entries: [Entry] = []
    var statusUntil: Date? = nil
    var lastUpdate = Date()
    var hidden = false
    var hideGen = 0  // 每次显示 / 隐藏加一，用来认出「过期的」淡出回调
    var width: CGFloat = 800
    var bottomY: CGFloat = 60
    var originX: CGFloat = 0
    var saveTimer: Timer?
    var programmaticMove = false
    let padX: CGFloat = 22
    let padY: CGFloat = 12

    func applicationDidFinishLaunching(_ n: Notification) {
        let scr = (NSScreen.main ?? NSScreen.screens[0]).visibleFrame
        width = min(scr.width * cfg.widthRatio, cfg.maxWidth)
        originX = scr.midX - width / 2
        bottomY = scr.minY + cfg.bottomMargin
        loadPosition()

        let rect = NSRect(x: originX, y: bottomY, width: width, height: 80)
        panel = SubPanel(
            contentRect: rect, styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered, defer: false)
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.hidesOnDeactivate = false
        panel.isMovableByWindowBackground = !cfg.clickThrough  // 按住任意位置拖动
        panel.ignoresMouseEvents = cfg.clickThrough
        panel.isFloatingPanel = true
        panel.becomesKeyOnlyIfNeeded = true
        panel.level = .screenSaver  // 比普通置顶更高；要放在 isFloatingPanel 后面，否则会被改回普通浮动层
        panel.delegate = self

        // 样式：浅灰半透明底 + 黑字（不做毛玻璃，后面的画面能透出来）
        bg = NSView(frame: NSRect(origin: .zero, size: rect.size))
        bg.wantsLayer = true
        bg.layer?.backgroundColor = NSColor(white: 222.0 / 255.0, alpha: 0.72).cgColor
        bg.layer?.cornerRadius = 14
        bg.layer?.masksToBounds = true
        bg.autoresizingMask = [.width, .height]
        panel.contentView = bg

        for i in 0..<(cfg.maxEntries * 2) {
            let f = NSTextField(wrappingLabelWithString: "")
            let isZh = i % 2 == 1
            f.font = .systemFont(ofSize: isZh ? cfg.zhFont : cfg.jaFont, weight: .semibold)
            f.alignment = .center
            f.maximumNumberOfLines = 2
            f.isSelectable = false
            f.drawsBackground = false
            f.isBordered = false
            bg.addSubview(f)
            labels.append(f)
        }
        statusLabel.font = .systemFont(ofSize: 12, weight: .medium)
        statusLabel.alignment = .center
        statusLabel.textColor = NSColor(white: 0, alpha: 0.65)
        bg.addSubview(statusLabel)

        panel.alphaValue = 0
        hidden = true
        panel.ignoresMouseEvents = true  // 看不见的时候不能挡住下面（比如视频进度条）的点击
        panel.orderFrontRegardless()  // 显示但不激活
        layout()

        // 屏幕变了（拔掉外接显示器、改分辨率）：字幕条不能留在已经不存在的地方
        NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main
        ) { [weak self] _ in self?.screensChanged() }

        Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { [weak self] _ in self?.tick() }

        // 后台线程读 stdin
        Thread.detachNewThread { [weak self] in
            while let line = readLine(strippingNewline: true) {
                guard let d = line.data(using: .utf8),
                    let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any]
                else { continue }
                DispatchQueue.main.async { self?.apply(o) }
            }
            DispatchQueue.main.async { NSApp.terminate(nil) }
        }
    }

    // ---------- 位置 ----------
    func loadPosition() {
        guard !resetPosition, let p = posFile, let d = FileManager.default.contents(atPath: p),
            let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
            let x = (o["x"] as? NSNumber)?.doubleValue, let y = (o["y"] as? NSNumber)?.doubleValue
        else { return }
        // 存的位置要落在某块屏幕里，否则用默认位置
        let probe = NSRect(x: x, y: y, width: width, height: 60)
        for s in NSScreen.screens where s.frame.intersection(probe).width > 100
            && s.frame.intersection(probe).height > 30
        {
            originX = CGFloat(x)
            bottomY = CGFloat(y)
            return
        }
    }

    func onSomeScreen(_ x: CGFloat, _ y: CGFloat) -> Bool {
        let probe = NSRect(x: x, y: y, width: width, height: 60)
        for s in NSScreen.screens where s.frame.intersection(probe).width > 100
            && s.frame.intersection(probe).height > 30
        {
            return true
        }
        return false
    }

    func screensChanged() {
        guard let main = NSScreen.main ?? NSScreen.screens.first else { return }
        // 字幕条现在所在的那块屏幕还在：只按它重算宽度；不在了：回主屏幕的默认位置
        if onSomeScreen(originX, bottomY) {
            let cur = NSScreen.screens.first { $0.frame.intersects(NSRect(x: originX, y: bottomY, width: width, height: 60)) }
            let scr = (cur ?? main).visibleFrame
            let w = min(scr.width * cfg.widthRatio, cfg.maxWidth)
            originX += (width - w) / 2
            width = w
        } else {
            let scr = main.visibleFrame
            width = min(scr.width * cfg.widthRatio, cfg.maxWidth)
            originX = scr.midX - width / 2
            bottomY = scr.minY + cfg.bottomMargin
        }
        layout()
    }

    func windowDidMove(_ notification: Notification) {
        if programmaticMove || hidden { return }
        originX = panel.frame.origin.x
        bottomY = panel.frame.origin.y
        saveTimer?.invalidate()
        saveTimer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: false) { [weak self] _ in
            guard let self = self, let p = posFile else { return }
            let o: [String: Any] = ["x": Double(self.originX), "y": Double(self.bottomY)]
            if let d = try? JSONSerialization.data(withJSONObject: o) {
                try? d.write(to: URL(fileURLWithPath: p), options: .atomic)
            }
        }
    }

    // ---------- 消息 ----------
    func apply(_ o: [String: Any]) {
        let op = o["op"] as? String ?? ""
        switch op {
        case "set":
            guard let id = (o["id"] as? NSNumber)?.intValue else { return }
            var e: Entry
            if let i = entries.firstIndex(where: { $0.id == id }) {
                e = entries[i]
            } else {
                e = Entry(id: id)
                if let newest = entries.last?.id, id < newest {
                    // 迟到的旧句（比如译文晚到、它已经被挤出去了）：不能把现在最新的那条标成「旧的」
                    if entries.count >= cfg.maxEntries { return }
                    e.oldSince = Date()
                } else {
                    // 新的一条进来：之前的都算「旧的」
                    for i in entries.indices where entries[i].oldSince == nil { entries[i].oldSince = Date() }
                }
                entries.append(e)
                entries.sort { $0.id < $1.id }
                while entries.count > cfg.maxEntries { entries.removeFirst() }
            }
            if let s = o["ja"] as? String { e.ja = s }
            if let b = o["ja_final"] as? Bool { e.jaFinal = b }
            if let s = o["zh"] as? String { e.zh = s }
            if let b = o["zh_final"] as? Bool {
                if b && !e.zhFinal { e.zhFinalAt = Date() }
                e.zhFinal = b
            }
            if let i = entries.firstIndex(where: { $0.id == id }) { entries[i] = e }
            touch()
        case "drop":
            guard let id = (o["id"] as? NSNumber)?.intValue else { return }
            entries.removeAll { $0.id == id }
            layout()
        case "status":
            statusLabel.stringValue = o["text"] as? String ?? ""
            let level = o["level"] as? String ?? "info"
            statusLabel.textColor =
                level == "warn"
                ? NSColor(calibratedRed: 0.72, green: 0.28, blue: 0.0, alpha: 0.95) : NSColor(white: 0, alpha: 0.65)
            let ttl = (o["ttl"] as? NSNumber)?.doubleValue ?? 4
            statusUntil = Date().addingTimeInterval(ttl)
            touch()
        case "clear":
            entries.removeAll()
            layout()
        case "snapshot":
            // 调试用：把字幕窗自己画的内容存成 PNG（不需要屏幕录制权限），并报告窗口状态
            guard let p = o["path"] as? String else { return }
            let size = bg.bounds.size
            if let rep = bg.bitmapImageRepForCachingDisplay(in: bg.bounds) {
                bg.cacheDisplay(in: bg.bounds, to: rep)
                let img = NSImage(size: size)
                img.lockFocus()
                NSColor(white: 0.12, alpha: 1).setFill()
                NSBezierPath(roundedRect: NSRect(origin: .zero, size: size), xRadius: 14, yRadius: 14).fill()
                rep.draw(in: NSRect(origin: .zero, size: size))
                img.unlockFocus()
                if let tiff = img.tiffRepresentation, let r2 = NSBitmapImageRep(data: tiff),
                    let png = r2.representation(using: .png, properties: [:])
                {
                    try? png.write(to: URL(fileURLWithPath: p))
                }
            }
            let info: [String: Any] = [
                "snapshot": p, "visible": panel.isVisible, "alpha": Double(panel.alphaValue),
                "on_screen": panel.occlusionState.contains(.visible),
                "frame": [panel.frame.origin.x, panel.frame.origin.y, panel.frame.width, panel.frame.height],
                "level": panel.level.rawValue, "window_number": panel.windowNumber,
            ]
            if let d = try? JSONSerialization.data(withJSONObject: info), let t = String(data: d, encoding: .utf8) {
                FileHandle.standardError.write((t + "\n").data(using: .utf8)!)
            }
        default: break
        }
    }

    func touch() {
        lastUpdate = Date()
        layout()
        if hidden {
            hidden = false
            hideGen += 1
            panel.ignoresMouseEvents = cfg.clickThrough
            NSAnimationContext.runAnimationGroup { ctx in
                ctx.duration = 0.2
                panel.animator().alphaValue = 1
            }
        }
    }

    func tick() {
        let now = Date()
        var changed = false
        if let u = statusUntil, now > u {
            statusUntil = nil
            statusLabel.stringValue = ""
            changed = true
        }
        // 旧的那条：中文定稿后再留 linger 秒；一直等不到中文的，最多留 linger+6 秒
        let before = entries.count
        if entries.count > 1 {
            let newest = entries.last!.id
            entries.removeAll { e in
                guard e.id != newest, let old = e.oldSince else { return false }
                if e.zhFinal, let t = e.zhFinalAt { return now.timeIntervalSince(max(t, old)) > cfg.lingerSecs }
                return now.timeIntervalSince(old) > cfg.lingerSecs + 6
            }
        }
        if entries.count != before { changed = true }
        if changed { layout() }
        if !hidden && now.timeIntervalSince(lastUpdate) > cfg.idleHideSecs && statusUntil == nil {
            hidden = true
            hideGen += 1
            let gen = hideGen
            // 透明的窗口照样会吃掉鼠标点击：一开始淡出就让鼠标穿过去
            panel.ignoresMouseEvents = true
            NSAnimationContext.runAnimationGroup(
                { ctx in
                    ctx.duration = 0.6
                    panel.animator().alphaValue = 0
                },
                completionHandler: { [weak self] in
                    // 淡出完了、这期间没有新字幕：把旧字幕清掉，
                    // 免得几分钟后一条状态提示把它们一起带出来
                    guard let self = self, self.hidden, self.hideGen == gen else { return }
                    self.entries.removeAll()
                    self.layout()
                })
        }
    }

    // ---------- 排版：底边固定、往上长 ----------
    /// 太长（超过 2 行）时砍掉句首、留住句尾
    func fit(_ s: String, font: NSFont, width: CGFloat) -> (String, CGFloat) {
        let lineH = ceil(font.ascender - font.descender + font.leading) + 2
        let maxH = lineH * 2 + 2
        func height(_ t: String) -> CGFloat {
            let r = (t as NSString).boundingRect(
                with: NSSize(width: width - 4, height: 10000),
                options: [.usesLineFragmentOrigin, .usesFontLeading], attributes: [.font: font])
            return ceil(r.height)
        }
        let h = height(s)
        if h <= maxH { return (s, max(h, lineH)) }
        let chars = Array(s)
        var lo = 1
        var hi = chars.count - 1
        while lo < hi {  // 找最小的砍掉字数
            let mid = (lo + hi) / 2
            if height("…" + String(chars[mid...])) <= maxH { hi = mid } else { lo = mid + 1 }
        }
        let t = "…" + String(chars[lo...])
        return (t, min(height(t), maxH))
    }

    func layout() {
        guard panel != nil else { return }
        let inner = width - padX * 2
        var y = padY
        var frames: [(NSTextField, NSRect)] = []
        // 状态小字在最底下
        if !statusLabel.stringValue.isEmpty {
            statusLabel.frame = NSRect(x: padX, y: y, width: inner, height: 16)
            statusLabel.isHidden = false
            y += 16 + 6
        } else {
            statusLabel.isHidden = true
        }
        for l in labels { l.isHidden = true }
        // 从下往上摆：最新的在最下面
        let newestId = entries.last?.id
        for (slot, e) in entries.reversed().enumerated() where slot < cfg.maxEntries {
            let dim: CGFloat = e.id == newestId ? 1.0 : 0.6
            let jaL = labels[slot * 2]
            let zhL = labels[slot * 2 + 1]
            if !e.zh.isEmpty {
                let (t, h) = fit(e.zh, font: zhL.font!, width: inner)
                zhL.stringValue = t
                zhL.textColor = NSColor(white: 0, alpha: (e.zhFinal ? 1.0 : 0.55) * dim)
                frames.append((zhL, NSRect(x: padX, y: y, width: inner, height: h + 4)))
                y += h + 4 + 4
            }
            if cfg.showJa && !e.ja.isEmpty {
                let (t, h) = fit(e.ja, font: jaL.font!, width: inner)
                jaL.stringValue = t
                jaL.textColor = NSColor(white: 0, alpha: (e.jaFinal ? 0.85 : 0.55) * dim)
                frames.append((jaL, NSRect(x: padX, y: y, width: inner, height: h + 4)))
                y += h + 4 + 4
            }
            y += 6
        }
        let empty = frames.isEmpty && statusLabel.stringValue.isEmpty
        let total = max(y + padY - 6, 40)
        for (l, r) in frames {
            l.frame = r
            l.isHidden = false
        }
        programmaticMove = true
        panel.setFrame(NSRect(x: originX, y: bottomY, width: width, height: total), display: true)
        programmaticMove = false
        bg.isHidden = empty
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)  // 不进 Dock、不抢焦点；这也是能盖在全屏 App 上的前提
let delegate = AppDelegate()
app.delegate = delegate
app.run()
