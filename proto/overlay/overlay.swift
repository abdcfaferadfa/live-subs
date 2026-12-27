// 双行字幕悬浮窗原型（只用 swiftc，不需要 Xcode）
// 编译: swiftc -O overlay.swift -o overlay
// 用法: 识别进程把 JSON 一行一行写进它的 stdin：
//   {"ja":"こんにちは","zh":"你好"}        // 两行都更新
//   {"ja":"こんにち","partial":true}        // 日语还没定稿（显示成灰一点）
//   {"zh":"你好"}                            // 只更新中文
//   {"clear":true}
// stdin 关闭（识别进程退出）时自动退出。
import AppKit

final class SubPanel: NSPanel {
    override var canBecomeKey: Bool { false }   // 不抢焦点
    override var canBecomeMain: Bool { false }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    var panel: SubPanel!
    let ja = NSTextField(labelWithString: "")
    let zh = NSTextField(labelWithString: "")

    func applicationDidFinishLaunching(_ n: Notification) {
        let scr = NSScreen.main!.visibleFrame
        let w = min(scr.width * 0.7, 1400), h: CGFloat = 130
        let rect = NSRect(x: scr.midX - w / 2, y: scr.minY + 60, width: w, height: h)
        panel = SubPanel(contentRect: rect, styleMask: [.borderless, .nonactivatingPanel, .resizable],
                         backing: .buffered, defer: false)
        panel.level = .screenSaver                       // 比普通置顶更高
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.hidesOnDeactivate = false
        panel.isMovableByWindowBackground = true         // 按住任意位置拖动
        panel.isFloatingPanel = true
        panel.becomesKeyOnlyIfNeeded = true

        let bg = NSVisualEffectView(frame: NSRect(origin: .zero, size: rect.size))
        bg.material = .hudWindow; bg.state = .active; bg.blendingMode = .behindWindow
        bg.wantsLayer = true; bg.layer?.cornerRadius = 14; bg.layer?.masksToBounds = true
        bg.autoresizingMask = [.width, .height]

        for (f, size, color) in [(ja, 24.0, NSColor(white: 1, alpha: 0.85)), (zh, 30.0, NSColor.white)] {
            f.font = .systemFont(ofSize: size, weight: .semibold)
            f.textColor = color; f.alignment = .center
            f.maximumNumberOfLines = 2; f.lineBreakMode = .byTruncatingHead  // 太长时留住句尾
            f.cell?.wraps = true
        }
        let stack = NSStackView(views: [ja, zh])
        stack.orientation = .vertical; stack.spacing = 6
        stack.edgeInsets = NSEdgeInsets(top: 12, left: 20, bottom: 12, right: 20)
        stack.frame = bg.bounds; stack.autoresizingMask = [.width, .height]
        bg.addSubview(stack)
        panel.contentView = bg
        panel.orderFrontRegardless()                     // 显示但不激活

        // 后台线程读 stdin，一行一个 JSON
        Thread.detachNewThread { [weak self] in
            while let line = readLine(strippingNewline: true) {
                guard let d = line.data(using: .utf8),
                      let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else { continue }
                DispatchQueue.main.async { self?.apply(o) }
            }
            DispatchQueue.main.async { NSApp.terminate(nil) }
        }
    }

    func apply(_ o: [String: Any]) {
        if o["clear"] as? Bool == true { ja.stringValue = ""; zh.stringValue = ""; return }
        if let s = o["ja"] as? String {
            ja.stringValue = s
            ja.textColor = NSColor(white: 1, alpha: (o["partial"] as? Bool == true) ? 0.55 : 0.85)
        }
        if let s = o["zh"] as? String { zh.stringValue = s }
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)   // 不进 Dock、不抢焦点；这也是能盖在全屏 App 上的前提
let delegate = AppDelegate()
app.delegate = delegate
app.run()
