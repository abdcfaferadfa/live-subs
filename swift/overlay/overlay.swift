// overlay — 日语 + 中文双行字幕悬浮窗（AppKit，只用 swiftc 编译）。
// stdin 一行一个 JSON：
//   {"op":"set","id":7,"ja":"今日はいい","ja_final":false,"zh":"今天","zh_final":false}
//   {"op":"drop","id":7}
//   {"op":"status","text":"声音抓取重启中","level":"warn","ttl":5}
//   {"op":"clear"}
// stdin 关闭时自己退出。
// 用法: overlay [--config '<JSON>'] [--pos-file PATH] [--reset-position]
// 鼠标：按住任意位置拖动（可以跨屏幕）；拖右上角的小把手整体放大缩小；拖左右两边调宽度；
//       滚轮 / 双指捏合调字号；双击还原。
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

/// 字幕条的底板：整条都接鼠标（文字标签不拦），自己处理拖动 / 调宽度 / 调字号。
/// 不用系统的「按背景拖窗口」：那个在文字上拖不动，字幕一更新还会被程序摆回去。
final class BarView: NSView {
    weak var owner: AppDelegate?
    private var mode = 0  // 0 没在拖  1 移动  2 拉左边  3 拉右边  4 拖右上角（整体缩放）
    private var startScale: CGFloat = 1
    let corner: CGFloat = 30
    private var startMouse = NSPoint.zero
    private var startX: CGFloat = 0
    private var startY: CGFloat = 0
    private var startW: CGFloat = 0
    private var area: NSTrackingArea?
    let edge: CGFloat = 16

    override func hitTest(_ p: NSPoint) -> NSView? { super.hitTest(p) == nil ? nil : self }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let a = area { removeTrackingArea(a) }
        let a = NSTrackingArea(
            rect: bounds, options: [.activeAlways, .mouseEnteredAndExited, .mouseMoved, .inVisibleRect],
            owner: self, userInfo: nil)
        addTrackingArea(a)
        area = a
    }

    private func global(_ e: NSEvent) -> NSPoint {
        e.window?.convertPoint(toScreen: e.locationInWindow) ?? NSEvent.mouseLocation
    }

    private func zone(_ e: NSEvent) -> Int {
        let pt = convert(e.locationInWindow, from: nil)
        let x = pt.x
        if x > bounds.width - corner && pt.y > bounds.height - corner { return 4 }
        if x < edge { return 2 }
        if x > bounds.width - edge { return 3 }
        return 1
    }

    private func cursor(_ z: Int) -> NSCursor {
        switch z {
        case 1: return .openHand
        case 4:
            if #available(macOS 15.0, *) { return NSCursor.frameResize(position: .topRight, directions: .all) }
            return .crosshair
        default: return .resizeLeftRight
        }
    }

    override func mouseEntered(with e: NSEvent) {
        owner?.hovering = true
        owner?.grip.isHidden = false  // 鼠标一上来，右上角的把手就露出来
    }
    override func mouseExited(with e: NSEvent) {
        owner?.hovering = false
        if mode == 0 {
            owner?.grip.isHidden = true
            NSCursor.arrow.set()
        }
    }
    override func mouseMoved(with e: NSEvent) { cursor(zone(e)).set() }

    override func mouseDown(with e: NSEvent) {
        guard let o = owner else { return }
        if e.clickCount == 2 {
            mode = 0
            o.dragging = false
            o.resetGeometry()
            return
        }
        mode = zone(e)
        startMouse = global(e)  // 用全局坐标：窗口自己在动，窗口内坐标不能用
        startX = o.originX
        startY = o.bottomY
        startW = o.width
        startScale = o.scale
        o.dragging = true
        o.grip.isHidden = false
        if mode == 1 { NSCursor.closedHand.set() }
    }

    override func mouseDragged(with e: NSEvent) {
        guard let o = owner, mode != 0 else { return }
        let m = global(e)
        let dx = m.x - startMouse.x
        let dy = m.y - startMouse.y
        switch mode {
        case 1:
            o.originX = startX + dx
            o.bottomY = startY + dy
        case 2:
            let w = min(o.maxWidth, max(o.minWidth, startW - dx))
            o.originX = startX + (startW - w)
            o.width = w
            o.userSized = true
        case 4:
            // 右上角：宽度和字号一起按同一个比例变（左下角不动），像拉一张图片的角
            let lo = max(o.minWidth, startW * 0.5 / startScale)
            let hi = min(o.maxWidth, startW * 3 / startScale)
            let w = min(hi, max(lo, startW + dx))
            o.width = w
            o.userSized = true
            o.scale = min(3, max(0.5, startScale * w / startW))
            o.applyFonts()
        default:
            o.width = min(o.maxWidth, max(o.minWidth, startW + dx))
            o.userSized = true
        }
        o.layout()
    }

    override func mouseUp(with e: NSEvent) {
        guard let o = owner, mode != 0 else { return }
        mode = 0
        o.dragging = false
        o.grip.isHidden = !o.hovering
        o.lastUpdate = Date()
        o.saveSoon()
    }

    override func scrollWheel(with e: NSEvent) {
        guard let o = owner else { return }
        let d = e.scrollingDeltaY
        if d == 0 { return }
        let step = max(-0.1, min(0.1, d * (e.hasPreciseScrollingDeltas ? 0.004 : 0.03)))
        o.setScale(o.scale * (1 + step))
    }

    override func magnify(with e: NSEvent) {
        guard let o = owner else { return }
        o.setScale(o.scale * (1 + e.magnification))
    }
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
    var scale: CGFloat = 1  // 字号倍数（滚轮 / 捏合调）
    var userSized = false  // 用户自己拉过宽度：之后不再按屏幕比例重算
    var hovering = false  // 鼠标停在字幕条上：不自动隐藏
    var dragging = false
    let grip = NSImageView()  // 右上角的缩放把手：鼠标在字幕条上时才显示
    let minWidth: CGFloat = 320
    let maxWidth: CGFloat = 6000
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
        panel.isMovableByWindowBackground = false  // 拖动由 BarView 自己做（见上）
        panel.acceptsMouseMovedEvents = true
        panel.ignoresMouseEvents = cfg.clickThrough
        panel.isFloatingPanel = true
        panel.becomesKeyOnlyIfNeeded = true
        panel.level = .screenSaver  // 比普通置顶更高；要放在 isFloatingPanel 后面，否则会被改回普通浮动层
        panel.delegate = self

        // 样式：浅灰半透明底 + 黑字（不做毛玻璃，后面的画面能透出来）
        let bar = BarView(frame: NSRect(origin: .zero, size: rect.size))
        bar.owner = self
        bg = bar
        bg.wantsLayer = true
        bg.layer?.backgroundColor = NSColor(white: 222.0 / 255.0, alpha: 0.72).cgColor
        bg.layer?.cornerRadius = 14
        bg.layer?.masksToBounds = true
        bg.autoresizingMask = [.width, .height]
        panel.contentView = bg

        for i in 0..<(cfg.maxEntries * 2) {
            let f = NSTextField(wrappingLabelWithString: "")
            let isZh = i % 2 == 1
            f.font = .systemFont(ofSize: (isZh ? cfg.zhFont : cfg.jaFont) * scale, weight: .semibold)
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
        grip.image = NSImage(
            systemSymbolName: "arrow.up.left.and.arrow.down.right", accessibilityDescription: "拖动缩放")
        grip.contentTintColor = NSColor(white: 0, alpha: 0.6)
        grip.imageScaling = .scaleProportionallyUpOrDown
        grip.isHidden = true
        bg.addSubview(grip)

        panel.alphaValue = 0
        hidden = true
        panel.ignoresMouseEvents = true  // 看不见的时候不能挡住下面（比如视频进度条）的点击
        panel.orderFrontRegardless()  // 显示但不激活
        layout()
        if !cfg.clickThrough {
            // 一启动先露个面：让用户看到它在哪、知道能拖
            statusLabel.stringValue = "按住可拖动（可跨屏幕）· 拖右上角放大缩小 · 滚轮调字号 · 拖左右两边调宽度 · 双击还原"
            statusUntil = Date().addingTimeInterval(8)
            touch()
        }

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
        if let sc = (o["scale"] as? NSNumber)?.doubleValue, sc >= 0.5, sc <= 3 { scale = CGFloat(sc) }
        if let w = (o["width"] as? NSNumber)?.doubleValue, w >= Double(minWidth), w <= Double(maxWidth) {
            width = CGFloat(w)
            userSized = true
        }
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
            let w = userSized ? min(width, scr.width) : min(scr.width * cfg.widthRatio, cfg.maxWidth)
            originX += (width - w) / 2
            width = w
        } else {
            let scr = main.visibleFrame
            width = userSized ? min(width, scr.width) : min(scr.width * cfg.widthRatio, cfg.maxWidth)
            originX = scr.midX - width / 2
            bottomY = scr.minY + cfg.bottomMargin
        }
        layout()
    }

    /// 双击：回到主屏幕的默认位置、默认宽度、默认字号
    func resetGeometry() {
        guard let main = NSScreen.main ?? NSScreen.screens.first else { return }
        let scr = main.visibleFrame
        scale = 1
        userSized = false
        width = min(scr.width * cfg.widthRatio, cfg.maxWidth)
        originX = scr.midX - width / 2
        bottomY = scr.minY + cfg.bottomMargin
        applyFonts()
        lastUpdate = Date()
        layout()
        saveSoon()
    }

    func applyFonts() {
        for (i, f) in labels.enumerated() {
            f.font = .systemFont(ofSize: (i % 2 == 1 ? cfg.zhFont : cfg.jaFont) * scale, weight: .semibold)
        }
    }

    func setScale(_ s: CGFloat) {
        let v = min(3, max(0.5, s))
        if abs(v - scale) < 0.001 { return }
        scale = v
        applyFonts()
        lastUpdate = Date()
        layout()
        saveSoon()
    }

    /// 位置、宽度、字号过半秒存一次（拖的过程中不停地存没必要）
    func saveSoon() {
        saveTimer?.invalidate()
        saveTimer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: false) { [weak self] _ in
            guard let self = self, let p = posFile else { return }
            var o: [String: Any] = ["x": Double(self.originX), "y": Double(self.bottomY), "scale": Double(self.scale)]
            if self.userSized { o["width"] = Double(self.width) }
            if let d = try? JSONSerialization.data(withJSONObject: o) {
                try? d.write(to: URL(fileURLWithPath: p), options: .atomic)
            }
        }
    }

    func windowDidMove(_ notification: Notification) {
        if programmaticMove || hidden { return }
        originX = panel.frame.origin.x
        bottomY = panel.frame.origin.y
        saveSoon()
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
        case "test_mouse":
            // 调试 / 测试用：往窗口里塞一个假的鼠标事件（走和真鼠标一样的分发路径），坐标是屏幕全局坐标
            guard let kind = o["type"] as? String, let gx = (o["x"] as? NSNumber)?.doubleValue,
                let gy = (o["y"] as? NSNumber)?.doubleValue
            else { return }
            let types: [String: NSEvent.EventType] = [
                "down": .leftMouseDown, "drag": .leftMouseDragged, "up": .leftMouseUp,
            ]
            guard let t = types[kind] else { return }
            let loc = panel.convertPoint(fromScreen: NSPoint(x: gx, y: gy))
            if let ev = NSEvent.mouseEvent(
                with: t, location: loc, modifierFlags: [], timestamp: ProcessInfo.processInfo.systemUptime,
                windowNumber: panel.windowNumber, context: nil, eventNumber: 0,
                clickCount: (o["clicks"] as? NSNumber)?.intValue ?? 1, pressure: 1)
            {
                panel.sendEvent(ev)
            }
        case "scale":
            if let v = (o["value"] as? NSNumber)?.doubleValue { setScale(CGFloat(v)) }
        case "report":
            let info: [String: Any] = [
                "report": o["tag"] as? String ?? "",
                "frame": [panel.frame.origin.x, panel.frame.origin.y, panel.frame.width, panel.frame.height],
                "scale": Double(scale), "user_sized": userSized, "hidden": hidden,
                "ignores_mouse": panel.ignoresMouseEvents, "grip_hidden": grip.isHidden,
                "grip": [grip.frame.origin.x, grip.frame.origin.y],
                "zh_font": Double(labels.count > 1 ? labels[1].font?.pointSize ?? 0 : 0),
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
        if !hidden && !hovering && !dragging && now.timeIntervalSince(lastUpdate) > cfg.idleHideSecs
            && statusUntil == nil
        {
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
        grip.frame = NSRect(x: width - 24, y: total - 24, width: 16, height: 16)
        bg.isHidden = empty
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)  // 不进 Dock、不抢焦点；这也是能盖在全屏 App 上的前提
let delegate = AppDelegate()
app.delegate = delegate
app.run()
