#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在 CarWithin v1.2.1 源码树上打补丁：
1) 新增「凯越 321RR-S（思骑）」档：ThinkerRide 传输、1280x640 帧（思骑协议固定尺寸）、
   CarPlay 画布 16:7 后纵向压进仪表可见的 1280x484，蓝牙可选。
2) 蓝牙耳机呼出 Siri 导致进程被挂起的问题：音频中断期间用后台任务桥接；
   仪表连接失败后在前台自动重连。
用法: python3 kove321rrs.py <源码根目录>
"""
import sys
import pathlib

ROOT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
APPLIED = []


def rep(rel, old, new, count=1):
    p = ROOT / rel
    text = p.read_text(encoding="utf-8")
    n = text.count(old)
    if n != count:
        raise SystemExit("补丁锚点不匹配 (%s): 期望 %d 处，实际 %d 处\n---\n%s" % (rel, count, n, old[:200]))
    p.write_text(text.replace(old, new), encoding="utf-8")
    APPLIED.append(rel)


KEEPALIVE = r'''import AVFoundation
#if canImport(UIKit)
import UIKit
#endif

/// Keeps CarWithin running after the user leaves the app or locks the phone.
///
/// iOS suspends a backgrounded app about 10 seconds after it stops doing declared background
/// work, which kills the CarPlay session, the browser receiver and every socket. CarPlay audio
/// only runs while the iPhone actually plays sound, and Picture in Picture is not shown on the
/// lock screen. Looping silent audio counts as playback for the `audio` background mode.
///
/// It starts in the foreground before requesting CarPlay and stays active for the session.
/// Waiting for the app to resign active can fail once the virtual CarAudio route is selected.
/// It uses `AVAudioPlayer` rather than a second
/// `AVAudioEngine`: an extra engine that restarted on configuration changes stalled every CarPlay
/// audio stream SETUP for ~8 s and broke the connection. It never changes an audio session
/// category that CarPlay audio or PiP has already chosen.
///
/// The shared audio session is the weak point: when the last CarPlay audio stream ends (a
/// navigation prompt, paused music) `CarPlayAudio` used to deactivate the session, which also
/// stopped this player, and the app was suspended ~10 s later. `CarPlayAudio` now checks
/// `holdsAudioSession` before deactivating, and a watchdog restarts the player if anything
/// else stops it.
///
/// A Bluetooth headset (HFP) is the other weak point: asking Siri or taking a call moves the
/// iPhone to the headset route and interrupts this player. Playback cannot be resumed until iOS
/// ends the interruption, so the app is bridged with a background task instead, and playback is
/// revived as soon as the interruption ends.
final class BackgroundKeepAlive {
    private var player: AVAudioPlayer?
    private var observers: [NSObjectProtocol] = []
    private var watchdog: Timer?
    private var restarts = 0
    private var retryWork: DispatchWorkItem?
    private var retryAttempt = 0
    private var interrupted = false
    #if canImport(UIKit)
    private var bridgingTask: UIBackgroundTaskIdentifier = .invalid
    private var bridgedAt: TimeInterval = 0
    #endif
    private(set) var isRunning = false
    var isPlaying: Bool { player?.isPlaying == true }
    var onLog: ((String) -> Void)?

    private static let lock = NSLock()
    private static var holding = false
    /// True while the keep-alive needs the shared audio session active. Read from any queue.
    static var holdsAudioSession: Bool {
        lock.lock(); defer { lock.unlock() }
        return holding
    }
    private static func setHolding(_ value: Bool) { lock.lock(); holding = value; lock.unlock() }

    @discardableResult
    func start() -> Bool {
        if isRunning {
            // A route change can stop playback just before the app is suspended.
            // Do not wait for the two-second watchdog after leaving the foreground.
            if interrupted { extendBridging() } else if player?.isPlaying != true { revive(reason: CWL("检测到静音播放已停止")) }
            return interrupted || player?.isPlaying == true
        }
        Self.setHolding(true)
        guard play(reason: nil) else { Self.setHolding(false); return false }
        isRunning = true; restarts = 0
        let center = NotificationCenter.default
        observers = [
            center.addObserver(forName: AVAudioSession.interruptionNotification, object: nil, queue: .main) { [weak self] note in
                guard let self,
                      let raw = note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
                      let type = AVAudioSession.InterruptionType(rawValue: raw) else { return }
                switch type {
                case .began:
                    // 蓝牙耳机呼出 Siri 或接打电话会把音频切到 HFP 并中断静音播放；中断期间
                    // 无法重新播放，只能靠后台任务把进程顶住，否则 10 秒后整进程被挂起、
                    // CarPlay 会话与所有 socket 一起失效。
                    self.interrupted = true
                    self.beginBridging()
                    self.onLog?(CWL("音频被中断（蓝牙耳机 Siri/通话），已申请后台任务保持"))
                case .ended:
                    self.interrupted = false
                    self.retryAttempt = 0
                    self.endBridging()
                    // Resume whether or not iOS sets shouldResume: staying silent means being suspended.
                    self.onLog?(CWL("音频中断结束，正在恢复后台保持"))
                    self.revive(reason: CWL("音频中断结束"))
                @unknown default:
                    break
                }
            },
            center.addObserver(forName: AVAudioSession.mediaServicesWereResetNotification, object: nil, queue: .main) { [weak self] _ in
                // Every player is invalid after a media services reset; build a new one.
                self?.player = nil
                self?.revive(reason: CWL("系统媒体服务重置"))
            },
            center.addObserver(forName: AVAudioSession.routeChangeNotification, object: nil, queue: .main) { [weak self] _ in
                guard let self, self.isRunning, !self.interrupted, self.player?.isPlaying != true else { return }
                self.revive(reason: CWL("音频路由变化"))
            }
        ]
        // Catches every other way the player can be stopped (session deactivated, category change).
        let timer = Timer(timeInterval: 2, repeats: true) { [weak self] _ in
            guard let self, self.isRunning else { return }
            if self.interrupted { self.extendBridging(); return }
            guard self.player?.isPlaying != true else { return }
            self.revive(reason: CWL("检测到静音播放已停止"))
        }
        RunLoop.main.add(timer, forMode: .common)
        watchdog = timer
        onLog?(CWL("后台保持已开启"))
        return true
    }

    func stop() {
        guard isRunning else { return }
        isRunning = false
        Self.setHolding(false)
        watchdog?.invalidate(); watchdog = nil
        observers.forEach(NotificationCenter.default.removeObserver)
        observers = []
        retryWork?.cancel(); retryWork = nil; retryAttempt = 0
        interrupted = false
        endBridging()
        player?.stop()
        player = nil
        CarPlayAudio.endMediaSession()
        onLog?(CWL("后台保持已关闭"))
    }

    private func revive(reason: String) {
        guard isRunning else { return }
        if interrupted {
            // 中断期间播放一定失败，只续后台任务并低频重试，等 .ended 再恢复。
            extendBridging()
            if retryAttempt < 20 { scheduleRetry(reason: reason) }
            return
        }
        restarts += 1
        let ok = play(reason: reason)
        // Log the first few and then every 10th so a flapping session cannot flood the log.
        if restarts <= 3 || restarts % 10 == 0 {
            onLog?(ok ? CWL("后台保持已恢复（{1}，第 {2} 次）", [String(describing: reason), String(describing: restarts)]) : CWL("后台保持恢复失败（{1}）", [String(describing: reason)]))
        }
        if ok {
            retryAttempt = 0
        } else if retryAttempt < 20 {
            scheduleRetry(reason: reason)
        }
    }

    /// 0.5 / 1 / 2 / 4 秒递增重试，替代原来只靠 2 秒看门狗碰运气。
    private func scheduleRetry(reason: String) {
        retryWork?.cancel()
        let step = max(1, min(retryAttempt, 4))
        let delay = [0.5, 1.0, 2.0, 4.0][step - 1]
        let work = DispatchWorkItem { [weak self] in
            guard let self, self.isRunning else { return }
            self.retryAttempt += 1
            self.revive(reason: reason)
        }
        retryWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: work)
    }

    #if canImport(UIKit)
    /// 中断期间用后台任务换取运行时间；系统到期回调里立刻续一次，形成接力。
    private func beginBridging() {
        guard bridgingTask == .invalid else { return }
        bridgedAt = ProcessInfo.processInfo.systemUptime
        bridgingTask = UIApplication.shared.beginBackgroundTask(withName: "CarWithin 音频中断") { [weak self] in
            guard let self else { return }
            self.endBridging()
            if self.interrupted { self.beginBridging() }
        }
        onLog?(CWL("后台任务已开启，中断结束后自动释放"))
    }

    private func extendBridging() {
        guard interrupted else { return }
        guard ProcessInfo.processInfo.systemUptime - bridgedAt > 20 else { return }
        endBridging(); beginBridging()
    }

    private func endBridging() {
        guard bridgingTask != .invalid else { return }
        UIApplication.shared.endBackgroundTask(bridgingTask)
        bridgingTask = .invalid
    }
    #else
    private func beginBridging() {}
    private func extendBridging() {}
    private func endBridging() {}
    #endif

    private func play(reason: String?) -> Bool {
        do {
            let session = AVAudioSession.sharedInstance()
            if reason == nil {
                onLog?(CWL("后台保持准备：类别 {1}，模式 {2}，选项 {3}，路由 {4}", [String(describing: session.category.rawValue), String(describing: session.mode.rawValue), String(describing: session.categoryOptions.rawValue), String(describing: session.currentRoute.outputs.map { $0.portType.rawValue }.joined(separator: ","))]))
            }
            if !interrupted {
                if session.category != .playback && session.category != .playAndRecord {
                    try session.setCategory(.playback, mode: .default, options: [.mixWithOthers])
                } else if session.category == .playback && !session.categoryOptions.contains(.mixWithOthers) {
                    // CarPlay playback may have selected this category without mixing. Silent
                    // keep-alive must not request exclusive audio focus from the source iPhone.
                    try session.setCategory(.playback, mode: session.mode,
                                            options: session.categoryOptions.union(.mixWithOthers))
                }
                try session.setActive(true)
            }
            let player = try player ?? AVAudioPlayer(data: Self.silentWAV)
            player.numberOfLoops = -1
            player.volume = 0
            self.player = player
            guard player.play() else {
                self.player = nil
                if reason == nil {
                    onLog?(CWL("后台保持开启失败：系统拒绝播放（类别 {1}，模式 {2}，选项 {3}，路由 {4}）", [String(describing: session.category.rawValue), String(describing: session.mode.rawValue), String(describing: session.categoryOptions.rawValue), String(describing: session.currentRoute.outputs.map { $0.portType.rawValue }.joined(separator: ","))]))
                }
                return false
            }
            return true
        } catch {
            if reason == nil { onLog?(CWL("后台保持开启失败：{1}", [String(describing: error.localizedDescription)])) }
            if interrupted { beginBridging() }
            return false
        }
    }

    /// One second of 8 kHz mono 16-bit silence.
    private static let silentWAV: Data = {
        let rate: UInt32 = 8_000, samples = rate
        let dataBytes = samples * 2
        var wav = Data()
        func u32(_ v: UInt32) { withUnsafeBytes(of: v.littleEndian) { wav.append(contentsOf: $0) } }
        func u16(_ v: UInt16) { withUnsafeBytes(of: v.littleEndian) { wav.append(contentsOf: $0) } }
        wav.append(contentsOf: Array("RIFF".utf8)); u32(36 + dataBytes); wav.append(contentsOf: Array("WAVE".utf8))
        wav.append(contentsOf: Array("fmt ".utf8)); u32(16); u16(1); u16(1); u32(rate); u32(rate * 2); u16(2); u16(16)
        wav.append(contentsOf: Array("data".utf8)); u32(dataBytes)
        wav.append(Data(count: Int(dataBytes)))
        return wav
    }()

    deinit { stop() }
}
'''


def main():
    # ---- 1. 车型档位 ----
    rep("App/MotorcycleProfile.swift",
        "    case kove800XHard, voge250RR\n",
        "    case kove800XHard, voge250RR, kove321RRS\n")
    rep("App/MotorcycleProfile.swift",
        "        case .kove450Rally, .kove800X, .kove450R: return .thinkerRide",
        "        case .kove450Rally, .kove800X, .kove450R, .kove321RRS: return .thinkerRide")
    rep("App/MotorcycleProfile.swift",
        '.kove450RRHighPerf: "凯越 450RR 高性能版", .kove450RRManIsland2: "凯越 450RR 曼岛Ⅱ", .ufr150vvl: "豪爵 UFR150 VVL"]',
        '.kove450RRHighPerf: "凯越 450RR 高性能版", .kove450RRManIsland2: "凯越 450RR 曼岛Ⅱ", .ufr150vvl: "豪爵 UFR150 VVL",\n'
        '            .kove321RRS: "凯越 321RR-S（思骑）"]')
    # 1280x640：思骑协议固定帧尺寸（SiqiKoveProtocol.width/height）
    rep("App/MotorcycleProfile.swift",
        "case .kove650, .kove450R: return 640;",
        "case .kove321RRS, .kove650, .kove450R: return 640;")
    rep("App/MotorcycleProfile.swift",
        "    var byteCatBLE: Bool { self == .kove450Rally }",
        "    /// 321RR-S 允许不选蓝牙，靠仪表自行回连。\n"
        "    var usesThinkerBLE: Bool { self != .kove321RRS }\n"
        "    var byteCatBLE: Bool { self == .kove450Rally }")
    rep("App/MotorcycleProfile.swift",
        '        if transport == .thinkerRide { text += "\\n" + CWL("先扫描并选择自己的仪表蓝牙。连接会执行配对和投屏启停，请按仪表提示确认。") }',
        '        if self == .kove321RRS {\n'
        '            return CWL("先彻底退出凯越官方 App，让 iPhone 加入仪表 Wi-Fi，在仪表上进入投屏，再在这里启动 CarPlay。帧尺寸按思骑协议固定 1280×640，CarPlay 画布取 16:7（1280×560）后纵向压进仪表可见的 1280×484 区域，抵消仪表整帧缩放导致的横向拉伸。蓝牙可不选，仪表会自行回连。")\n'
        '        }\n'
        '        if transport == .thinkerRide { text += "\\n" + CWL("先扫描并选择自己的仪表蓝牙。连接会执行配对和投屏启停，请按仪表提示确认。") }')

    # ---- 2. 蓝牙可选 ----
    rep("App/ThinkerRideConnection.swift",
        "    func start(local: String, target: String, device: UUID) throws -> (Int, Int) {",
        "    func start(local: String, target: String, device: UUID?) throws -> (Int, Int) {")
    rep("App/ThinkerRideConnection.swift",
        "            ble.connect(id: device, byteCat: profile.byteCatBLE, ready: { [weak self] in\n"
        "                guard let self else { return }\n"
        "                self.condition.lock(); self.paired = true; self.condition.broadcast(); self.condition.unlock()\n"
        '                self.log("ThinkerRide 蓝牙已确认配对并请求投屏")\n'
        "            }, failure: { [weak self] message in self?.fail(ConfigurationError(message)) })",
        "            if let device {\n"
        "                ble.connect(id: device, byteCat: profile.byteCatBLE, ready: { [weak self] in\n"
        "                    guard let self else { return }\n"
        "                    self.condition.lock(); self.paired = true; self.condition.broadcast(); self.condition.unlock()\n"
        '                    self.log("ThinkerRide 蓝牙已确认配对并请求投屏")\n'
        "                }, failure: { [weak self] message in\n"
        "                    // 蓝牙失败不再终止会话：部分思骑仪表会自行回连\n"
        '                    self?.log("蓝牙投屏指令未送达：\\(message)，改为等待仪表自行回连")\n'
        "                })\n"
        "            } else {\n"
        '                self.log("未选择仪表蓝牙，改为等待仪表自行回连 17818 / 15457 / 15456")\n'
        "                // 没有蓝牙握手时，把就绪条件交给视频通道，避免一直等到 90 秒超时\n"
        "                condition.lock(); paired = true; condition.broadcast(); condition.unlock()\n"
        "            }")
    rep("App/MotorcycleOutput.swift",
        "                    else if let thinker, let device { size = try thinker.start(local: localAddress, target: targetAddress, device: device) }\n"
        '                    else { throw ConfigurationError(CWL("请先扫描并选择仪表蓝牙。")) }',
        "                    else if let thinker { size = try thinker.start(local: localAddress, target: targetAddress, device: device) }\n"
        '                    else { throw ConfigurationError(CWL("请先扫描并选择仪表蓝牙。")) }')
    rep("App/ReceiverConfiguration.swift",
        "            if profile.transport == .thinkerRide && motorcycleBluetoothID == nil {",
        "            if profile.transport == .thinkerRide && profile.usesThinkerBLE && motorcycleBluetoothID == nil {")

    # ---- 2.5 思骑画幅：16:7 画布 + 压进 1280x484 可见区 ----
    # 帧本身必须是 1280x640（思骑协议固定），CarPlay 画布留出上下各 40px 变成 1280x560，
    # 再把整帧纵向压到 640*484/560 ≈ 553 高居中放进 640 帧，等效于画布 560 -> 484。
    rep("App/DisplayViewArea.swift",
        "        case cfmoto800NKAdvancedOutputID: return DisplayViewArea(top: 22)\n",
        "        case cfmoto800NKAdvancedOutputID: return DisplayViewArea(top: 22)\n"
        "        // 凯越 321RR-S（思骑）：画布取 16:7，仪表可见区是中间 1280x484\n"
        "        case 73: return DisplayViewArea(top: 40, bottom: 40)\n")
    rep("App/MotorcycleOutput.swift",
        "import CoreImage\nimport Foundation\n",
        "import Accelerate\nimport CoreImage\nimport Foundation\n")
    rep("App/MotorcycleOutput.swift",
        '        private func fittedImage(_ image: CVPixelBuffer) throws -> CVPixelBuffer {\n'
        "            let width = encodeWidth, height = encodeHeight\n",
        '        private func fittedImage(_ image: CVPixelBuffer) throws -> CVPixelBuffer {\n'
        "            let width = encodeWidth, height = encodeHeight\n"
        "            // 凯越 321RR-S（思骑）：仪表把整帧铺到自己面板上，可见的只有中间 1280×484，\n"
        "            // 不先把 16:7 画布纵向压进去，画面会被仪表横向拉宽。\n"
        "            if profile == .kove321RRS { return try siqiSqueezed(image) }\n")
    rep("App/MotorcycleOutput.swift",
        "        private func logCodecFailure(_ stage: String, _ error: Error) {",
        '        /// 把 1280×640 帧（其中 1280×560 是 CarPlay 画布）纵向压到 640*484/560 ≈ 553 高居中，\n'
        "        /// 让画布正好落在仪表可见的 78..562 这段里，其他区域留黑。\n"
        "        private func siqiSqueezed(_ image: CVPixelBuffer) throws -> CVPixelBuffer {\n"
        "            let width = encodeWidth, height = encodeHeight\n"
        "            var buffer: CVPixelBuffer?\n"
        "            let attributes = [kCVPixelBufferIOSurfacePropertiesKey: [:]] as CFDictionary\n"
        "            guard CVPixelBufferCreate(kCFAllocatorDefault, width, height, kCVPixelFormatType_32BGRA,\n"
        "                                      attributes, &buffer) == kCVReturnSuccess, let buffer else {\n"
        '                throw ConfigurationError("\u65e0\u6cd5\u5206\u914d\\(profile.title)\u7f29\u653e\u753b\u9762")\n'
        "            }\n"
        "            CVPixelBufferLockBaseAddress(image, .readOnly)\n"
        "            CVPixelBufferLockBaseAddress(buffer, [])\n"
        "            defer {\n"
        "                CVPixelBufferUnlockBaseAddress(buffer, [])\n"
        "                CVPixelBufferUnlockBaseAddress(image, .readOnly)\n"
        "            }\n"
        "            guard let source = CVPixelBufferGetBaseAddress(image), let target = CVPixelBufferGetBaseAddress(buffer) else {\n"
        '                throw ConfigurationError("\u65e0\u6cd5\u9501\u5b9a\\(profile.title)\u753b\u9762")\n'
        "            }\n"
        "            let sourceWidth = CVPixelBufferGetWidth(image), sourceHeight = CVPixelBufferGetHeight(image)\n"
        "            let rowBytes = CVPixelBufferGetBytesPerRow(buffer)\n"
        "            let scaledHeight = Int((Double(height) * 484.0 / 560.0).rounded()) & ~1\n"
        "            let top = (height - scaledHeight) / 2\n"
        "            memset(target, 0, CVPixelBufferGetDataSize(buffer))\n"
        "            var input = vImage_Buffer(data: source, height: vImagePixelCount(sourceHeight),\n"
        "                                      width: vImagePixelCount(sourceWidth), rowBytes: CVPixelBufferGetBytesPerRow(image))\n"
        "            let scratch = UnsafeMutableRawPointer.allocate(byteCount: scaledHeight * rowBytes, alignment: 64)\n"
        "            defer { scratch.deallocate() }\n"
        "            var output = vImage_Buffer(data: scratch, height: vImagePixelCount(scaledHeight),\n"
        "                                       width: vImagePixelCount(width), rowBytes: rowBytes)\n"
        "            guard vImageScale_ARGB8888(&input, &output, nil, vImage_Flags(kvImageHighQualityResampling)) == kvImageNoError else {\n"
        '                throw ConfigurationError("\u65e0\u6cd5\u7f29\u653e\\(profile.title)\u753b\u9762")\n'
        "            }\n"
        "            memcpy(target.advanced(by: top * rowBytes), scratch, scaledHeight * rowBytes)\n"
        "            return buffer\n"
        "        }\n"
        "\n"
        "        private func logCodecFailure(_ stage: String, _ error: Error) {")

    # ---- 3. 菜单项 ----
    rep("App/ReceiverViewController.swift",
        "        case nwt150Compatible = 71, wuyangNWZ150 = 72\n",
        "        case nwt150Compatible = 71, wuyangNWZ150 = 72\n"
        "        case kove321RRS = 73\n")
    rep("App/ReceiverViewController.swift",
        ".kove450RRHighPerf, .kove450RRManIsland2, .kove800XHard]",
        ".kove450RRHighPerf, .kove450RRManIsland2, .kove800XHard, .kove321RRS]")
    rep("App/ReceiverViewController.swift",
        "            case .kove800XHard: return .kove800XHard\n",
        "            case .kove800XHard: return .kove800XHard\n"
        "            case .kove321RRS: return .kove321RRS\n")

    # ---- 4. 仪表连接断开后自动重连 ----
    rep("App/ReceiverViewController.swift",
        "            guard reason == .defunctListener, self.outputMode == .browser,\n"
        "                  self.modeControl.selectedSegmentIndex == 1, self.videoOutputSwitch.isOn,\n"
        "                  self.listenerRetries.count < 2 else { self.stop(); return }\n"
        "            self.listenerRetries.append(now)\n"
        "            self.browserBackgroundRecovery = .awaitingVideo\n"
        '            self.restartCarPlay(reason: CWL("浏览器投屏监听失效，正在恢复连接"), preservingBackgroundAudio: true)\n',
        "            if reason == .defunctListener, self.outputMode == .browser,\n"
        "               self.modeControl.selectedSegmentIndex == 1, self.videoOutputSwitch.isOn,\n"
        "               self.listenerRetries.count < 2 {\n"
        "                self.listenerRetries.append(now)\n"
        "                self.browserBackgroundRecovery = .awaitingVideo\n"
        '                self.restartCarPlay(reason: CWL("浏览器投屏监听失效，正在恢复连接"), preservingBackgroundAudio: true)\n'
        "                return\n"
        "            }\n"
        "            // 思骑仪表：音频中断（蓝牙耳机 Siri/通话）让进程被系统挂起后，所有 socket 已失效，\n"
        "            // 这里自动重连一次，省掉手动点「开始」。\n"
        "            if self.outputMode.motorcycleProfile?.transport == .thinkerRide,\n"
        "               self.listenerRetries.count < 2, self.autoRestarts < 2 {\n"
        "                self.listenerRetries.append(now)\n"
        '                self.requestRestart(reason: CWL("仪表投屏连接已断开，正在自动重连"))\n'
        "                return\n"
        "            }\n"
        "            self.stop()\n")

    # ---- 5. 思骑推流背压：仪表跟不上只丢帧，不判死会话（对齐 MoTou 的拥塞处理）----
    # 5.1 只等可写、不写字节：写不进去就整帧丢弃，不会留下半帧让仪表解析错位。
    rep("App/TailingSocket.swift",
        "    func close() {\n"
        "        lock.lock()\n"
        "        let fd = descriptor\n",
        "    /// 只等仪表 socket 可写，不写入任何字节。写不进去时调用方应整帧丢弃，\n"
        "    /// 避免半帧写出去让仪表按帧头解析错位。\n"
        "    func waitWritable(timeout: TimeInterval) throws {\n"
        "        let fd = try duplicate()\n"
        "        defer { release(fd) }\n"
        "        try wait(fd, events: Int16(POLLOUT), deadline: Self.now + timeout, operation: CWL(\"等待仪表接收视频\"))\n"
        "    }\n"
        "\n"
        "    func close() {\n"
        "        lock.lock()\n"
        "        let fd = descriptor\n")

    rep("App/ThinkerRideConnection.swift",
        "    func send(_ frame: Data) throws {\n",
        "    /// 仪表暂时不收视频时返回 false：此时尚未写入任何字节，可以安全丢弃整帧。\n"
        "    func waitVideoWritable(timeout: TimeInterval) -> Bool {\n"
        "        condition.lock(); let socket = video; condition.unlock()\n"
        "        guard let socket else { return true }\n"
        "        do { try socket.waitWritable(timeout: timeout); return true } catch { return false }\n"
        "    }\n"
        "\n"
        "    func send(_ frame: Data) throws {\n")

    rep("App/MotorcycleOutput.swift",
        "        private var skipping = false\n",
        "        private var skipping = false\n"
        "        /// 仪表写不进去的连续次数：优先丢帧，连续 8 次（约 3 秒）才让上层重连。\n"
        "        private var videoStalls = 0\n")

    rep("App/MotorcycleOutput.swift",
        "        func rejectKoveCodec() {\n",
        "        /// 仪表暂时不收视频：丢掉这一帧并请求新的关键帧，会话继续。\n"
        "        /// 返回 true 表示连续丢帧太久（约 3 秒），调用方应结束会话交给自动重连。\n"
        "        private func videoDropped() -> Bool {\n"
        "            let count = lock.withLock { () -> Int in\n"
        "                skipping = true\n"
        "                videoStalls += 1\n"
        "                return videoStalls\n"
        "            }\n"
        '            if count == 1 { onLog("\\(profile.title)仪表暂时不接收视频，已丢弃画面并请求关键帧") }\n'
        "            requestKeyframe()\n"
        "            return count >= 8\n"
        "        }\n"
        "\n"
        "        private func videoSent() { lock.withLock { videoStalls = 0 } }\n"
        "\n"
        "        func rejectKoveCodec() {\n")

    rep("App/MotorcycleOutput.swift",
        "                            if let erya { try erya.sendH264(recovered.data) }\n"
        "                            else { try thinker?.send(recovered.data) }\n",
        "                            if let erya { try erya.sendH264(recovered.data) }\n"
        "                            else if let thinker {\n"
        "                                guard thinker.waitVideoWritable(timeout: 1.5) else {\n"
        '                                    if videoDropped() { throw TailingError.timeout(CWL("仪表长时间不接收视频，重连中")) }\n'
        "                                    continue\n"
        "                                }\n"
        "                                try thinker.send(recovered.data)\n"
        "                                videoSent()\n"
        "                            }\n")

    rep("App/MotorcycleOutput.swift",
        "                        if let erya { try erya.sendH264(result.data) }\n"
        "                        else { try thinker?.send(result.data) }\n",
        "                        if let erya { try erya.sendH264(result.data) }\n"
        "                        else if let thinker {\n"
        "                            // 思骑仪表读得慢时不能阻塞等 5 秒：写不进去就丢帧，稍后再来。\n"
        "                            guard thinker.waitVideoWritable(timeout: 0.4) else {\n"
        '                                if videoDropped() { throw TailingError.timeout(CWL("仪表长时间不接收视频，重连中")) }\n'
        "                                continue\n"
        "                            }\n"
        "                            try thinker.send(result.data)\n"
        "                            videoSent()\n"
        "                        }\n")

    # ---- 6. 输出失败也接上自动重连 ----
    rep("App/ReceiverViewController.swift",
        "        receiver.onMotorcycleState = { [weak self] message in\n"
        "            guard let self, self.running, self.outputMode.motorcycleProfile != nil else { return }\n"
        "            self.updateMotorcycleStatus(message)\n"
        "        }\n",
        "        receiver.onMotorcycleState = { [weak self] message in\n"
        "            guard let self, self.running, self.outputMode.motorcycleProfile != nil else { return }\n"
        "            self.updateMotorcycleStatus(message)\n"
        "            // 输出侧失败以前只改状态文字，画面就停在仪表上；这里交给自动重连。\n"
        '            if message.contains("输出失败") || message.contains("连接失败") || message.contains("failed") {\n'
        "                self.requestRestart(reason: message)\n"
        "            }\n"
        "        }\n")

    # ---- 8. Xcode 26 兼容：拆开触发类型检查超时的表达式 ----
    # 上游 v1.2.2 的 NinebotVehicleKeyStore 用数组字面量 + allSatisfy 内联闭包，
    # Xcode 26.6 的 Swift 前端报 "unable to type-check this expression in reasonable time"（exit 65）。
    rep("App/NinebotVehicleKeyStore.swift",
        "              [record.confirmedKey, record.pendingKey].allSatisfy({ $0 == nil || $0!.count == 32 || $0!.count == 16 })\n",
        "              Self.hasValidKeyLength(record.confirmedKey),\n"
        "              Self.hasValidKeyLength(record.pendingKey)\n")
    rep("App/NinebotVehicleKeyStore.swift",
        "    func load(for id: UUID) throws -> Record {",
        "    private static func hasValidKeyLength(_ key: Data?) -> Bool {\n"
        "        guard let key else { return true }\n"
        "        return key.count == 32 || key.count == 16\n"
        "    }\n\n"
        "    func load(for id: UUID) throws -> Record {")

    # ---- 7. 后台保持：HFP 中断桥接 ----
    (ROOT / "App/BackgroundKeepAlive.swift").write_text(KEEPALIVE, encoding="utf-8")
    APPLIED.append("App/BackgroundKeepAlive.swift")

    print("patched files:")
    for f in sorted(set(APPLIED)):
        print("  " + f)


if __name__ == "__main__":
    main()
