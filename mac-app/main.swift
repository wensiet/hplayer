// hplayer for macOS: the admin page in a native window, plus a menu bar item (server, TV, downloads)
// and notifications when a download finishes. One file, built with `swiftc` (see build.sh), no Xcode.
// The server stays the source of truth: this app only shows its pages and calls its API.

import Cocoa
import ServiceManagement
import UserNotifications
import WebKit

// The repository this app was built from (written into Info.plist by build.sh).
let root = Bundle.main.object(forInfoDictionaryKey: "HPlayerRoot") as? String ?? ""

// Same rule as ./hplayer: state/env wins over the environment, the default port is 8080.
func serverPort() -> Int {
    if let env = try? String(contentsOfFile: root + "/state/env", encoding: .utf8) {
        for line in env.split(separator: "\n") where line.hasPrefix("HPLAYER_PORT=") {
            if let p = Int(line.dropFirst("HPLAYER_PORT=".count).trimmingCharacters(in: .whitespaces)) { return p }
        }
    }
    return Int(ProcessInfo.processInfo.environment["HPLAYER_PORT"] ?? "") ?? 8080
}

let base = URL(string: "http://localhost:\(serverPort())")!
let bg = NSColor(srgbRed: 0x0f / 255.0, green: 0x11 / 255.0, blue: 0x14 / 255.0, alpha: 1)   // the admin page's --bg

func api(_ path: String, _ body: [String: Any]? = nil, _ done: @escaping ([String: Any]?) -> Void) {
    var req = URLRequest(url: base.appendingPathComponent(path), timeoutInterval: 4)
    if let body = body {
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)
    }
    URLSession.shared.dataTask(with: req) { data, resp, _ in
        let ok = (resp as? HTTPURLResponse)?.statusCode == 200
        let json = ok ? data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } : nil
        DispatchQueue.main.async { done(json) }
    }.resume()
}

func clock(_ s: Double) -> String {
    let t = Int(s)
    return t >= 3600 ? String(format: "%d:%02d:%02d", t / 3600, t / 60 % 60, t % 60) : String(format: "%d:%02d", t / 60, t % 60)
}

final class App: NSObject, NSApplicationDelegate, NSMenuDelegate, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate,
    WKScriptMessageHandler, UNUserNotificationCenterDelegate {
    var window: NSWindow!
    var web: WKWebView!
    var item: NSStatusItem!
    var up: Bool?                      // nil: not checked yet
    var tv: [String: Any]?
    var jobs: [[String: Any]] = []
    var queued = 0
    var seen: [String: String] = [:]   // download key -> last status, to notice "done"
    var seenNew: Set<String> = []      // new episodes already announced
    var lastStart: Date?               // when the app last ran ./hplayer start

    func applicationDidFinishLaunching(_ n: Notification) {
        NSApp.appearance = NSAppearance(named: .darkAqua)
        NSApp.mainMenu = mainMenu()
        makeWindow()
        // Opened by macOS at login: only the menu bar item, the window waits until it is asked for.
        let e = NSAppleEventManager.shared().currentAppleEvent
        if e?.paramDescriptor(forKeyword: AEKeyword(keyAEPropData))?.enumCodeValue != OSType(keyAELaunchedAsLogInItem) { showWindow() }
        item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.button?.image = NSImage(systemSymbolName: "play.tv", accessibilityDescription: "hplayer")
        item.button?.imagePosition = .imageLeading
        item.menu = NSMenu()
        item.menu?.delegate = self
        UNUserNotificationCenter.current().delegate = self
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound]) { _, _ in }
        poll()
        Timer.scheduledTimer(withTimeInterval: 4, repeats: true) { [weak self] _ in self?.poll() }
    }

    // Closing the window (⌘W, ⌘Q, the red button) keeps the menu bar item, which keeps the server up. Without a
    // window the app also leaves the Dock and ⌘Tab; "Open hplayer" in the menu bar or opening the app again brings
    // both back. Really quitting: "Quit hplayer" in the menu bar.
    func windowWillClose(_ n: Notification) { NSApp.setActivationPolicy(.accessory) }
    @objc func closeWindow() { window.performClose(nil) }
    func applicationShouldTerminateAfterLastWindowClosed(_ app: NSApplication) -> Bool { false }
    func applicationShouldHandleReopen(_ app: NSApplication, hasVisibleWindows: Bool) -> Bool {
        showWindow()
        return true
    }

    // ------------------------------------------------------------------ window

    func makeWindow() {
        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .default()
        // The page's toolbar looks like the window's title bar, so a double click on it does the same: zoom.
        cfg.userContentController.add(self, name: "titlebar")
        cfg.userContentController.addUserScript(WKUserScript(source: """
            addEventListener("dblclick", (e) => {
              if (!e.target.closest(".toolbar") || e.target.closest("button, input, select, textarea, a, label")) return;
              getSelection().removeAllRanges();
              webkit.messageHandlers.titlebar.postMessage("zoom");
            });
            """, injectionTime: .atDocumentEnd, forMainFrameOnly: true))
        web = WKWebView(frame: .zero, configuration: cfg)
        web.navigationDelegate = self
        web.uiDelegate = self
        web.underPageBackgroundColor = bg
        // Zoom like a browser (the page reflows), not a pinch: a pinch scales the page like a picture
        // and pushes its right column out of the window.
        web.allowsMagnification = false
        web.pageZoom = CGFloat(UserDefaults.standard.object(forKey: "zoom") as? Double ?? 1)
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1240, height: 820),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = "hplayer"
        window.titlebarAppearsTransparent = true   // the title bar takes the page's colour
        window.titleVisibility = .hidden             // the page has its own "hplayer" header
        window.backgroundColor = bg
        window.contentView = web
        window.minSize = NSSize(width: 720, height: 480)
        window.isReleasedWhenClosed = false
        window.delegate = self
        window.center()
        window.setFrameAutosaveName("main")
        // The strip above the page: zoom on a double click here too, and keep the event from AppKit (no second zoom).
        NSEvent.addLocalMonitorForEvents(matching: .leftMouseDown) { [weak self] e in
            guard let w = self?.window, e.window === w, e.clickCount == 2, w.attachedSheet == nil,
                  !w.styleMask.contains(.fullScreen), e.locationInWindow.y >= w.contentLayoutRect.maxY,
                  e.locationInWindow.x > (w.standardWindowButton(.zoomButton)?.frame.maxX ?? 0) + 8 else { return e }
            w.performZoom(nil)
            return nil
        }
        showPlaceholder("Starting hplayer…")
    }

    func userContentController(_ c: WKUserContentController, didReceive m: WKScriptMessage) { window.performZoom(nil) }

    @objc func showWindow() {
        if up == true, web.url?.host == nil { loadAdmin() }
        NSApp.setActivationPolicy(.regular)
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func loadAdmin() { web.load(URLRequest(url: base.appendingPathComponent("admin"))) }

    func showPlaceholder(_ text: String) {
        web.loadHTMLString("""
            <body style="margin:0;height:100vh;display:flex;align-items:center;justify-content:center;
            background:#0f1114;color:#8b8a86;font:15px -apple-system,system-ui">\(text)</body>
            """, baseURL: nil)
    }

    @objc func reload() { up == true ? loadAdmin() : poll() }

    func zoom(_ z: CGFloat) {
        web.pageZoom = min(2, max(0.5, z))
        UserDefaults.standard.set(Double(web.pageZoom), forKey: "zoom")
    }
    @objc func zoomIn() { zoom(web.pageZoom + 0.1) }
    @objc func zoomOut() { zoom(web.pageZoom - 0.1) }
    @objc func zoomReset() { zoom(1) }

    // The server's own pages stay here; any other link (a series' site page, docs) opens in the browser.
    func webView(_ w: WKWebView, decidePolicyFor a: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let u = a.request.url, u.scheme == "http" || u.scheme == "https" else { return decisionHandler(.allow) }
        if u.host == base.host && u.port == base.port { return decisionHandler(.allow) }
        NSWorkspace.shared.open(u)
        decisionHandler(.cancel)
    }

    func webView(_ w: WKWebView, createWebViewWith c: WKWebViewConfiguration, for a: WKNavigationAction,
                 windowFeatures f: WKWindowFeatures) -> WKWebView? {
        if let u = a.request.url { NSWorkspace.shared.open(u) }   // target="_blank"
        return nil
    }

    func webView(_ w: WKWebView, didFail n: WKNavigation!, withError e: Error) { serverLost() }
    func webView(_ w: WKWebView, didFailProvisionalNavigation n: WKNavigation!, withError e: Error) { serverLost() }

    // A web view shows no alert(), confirm() or file picker by itself: the admin page needs all three.
    func webView(_ w: WKWebView, runJavaScriptAlertPanelWithMessage m: String, initiatedByFrame f: WKFrameInfo,
                 completionHandler: @escaping () -> Void) {
        let a = NSAlert()
        a.messageText = m
        a.beginSheetModal(for: window) { _ in completionHandler() }
    }

    func webView(_ w: WKWebView, runJavaScriptConfirmPanelWithMessage m: String, initiatedByFrame f: WKFrameInfo,
                 completionHandler: @escaping (Bool) -> Void) {
        let a = NSAlert()
        a.messageText = m
        a.addButton(withTitle: "OK")
        a.addButton(withTitle: "Cancel")
        a.beginSheetModal(for: window) { completionHandler($0 == .alertFirstButtonReturn) }
    }

    func webView(_ w: WKWebView, runJavaScriptTextInputPanelWithPrompt p: String, defaultText d: String?,
                 initiatedByFrame f: WKFrameInfo, completionHandler: @escaping (String?) -> Void) {
        let a = NSAlert()
        a.messageText = p
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 280, height: 24))
        field.stringValue = d ?? ""
        a.accessoryView = field
        a.addButton(withTitle: "OK")
        a.addButton(withTitle: "Cancel")
        a.beginSheetModal(for: window) { completionHandler($0 == .alertFirstButtonReturn ? field.stringValue : nil) }
    }

    func webView(_ w: WKWebView, runOpenPanelWith p: WKOpenPanelParameters, initiatedByFrame f: WKFrameInfo,
                 completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = p.allowsMultipleSelection
        panel.canChooseDirectories = p.allowsDirectories
        panel.beginSheetModal(for: window) { completionHandler($0 == .OK ? panel.urls : nil) }
    }

    // ------------------------------------------------------------------ server state

    func poll() {
        api("api/grabs") { [weak self] g in
            guard let self = self else { return }
            guard let g = g else { return self.serverLost() }
            let wasUp = self.up
            self.up = true
            self.jobs = g["items"] as? [[String: Any]] ?? []
            self.queued = ((g["queue"] as? [String: Any])?["items"] as? [Any])?.count ?? 0
            self.notifyFinished(first: wasUp != true)
            self.notifyNew(g["new"] as? [String] ?? [], first: wasUp != true)
            if wasUp != true { self.loadAdmin() }
            api("api/remote/status") { self.tv = $0?["tv"] as? [String: Any]; self.updateIcon() }
        }
    }

    // The server is down: start it again, at most every 30 s. Started from here it runs with this app's
    // "Local Network" permission; started from a terminal or an agent without that permission, macOS
    // answers every connection to the TV with "No route to host".
    func serverLost() {
        let was = up
        up = false
        tv = nil
        jobs = []
        updateIcon()
        if let t = lastStart, Date().timeIntervalSince(t) < 30 {
            if was != false { showPlaceholder("Starting the hplayer server…") }
            return
        }
        lastStart = Date()
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/bash")
        p.arguments = [root + "/hplayer", "start"]
        try? p.run()
        showPlaceholder("Starting the hplayer server…")
    }

    func notifyFinished(first: Bool) {
        for j in jobs {
            guard let key = j["key"] as? String, let st = j["status"] as? String else { continue }
            if !first, st == "done", let old = seen[key], old != "done", old != "cancelled" {
                notify("Downloaded", name(j), id: key)
            }
            seen[key] = st
        }
    }

    // New episodes of the series being watched; one notification per series, however many came at once.
    func notifyNew(_ ids: [String], first: Bool) {
        let fresh = ids.filter { seenNew.insert($0).inserted }
        if first { return }
        for eps in Dictionary(grouping: fresh, by: { ($0 as NSString).deletingLastPathComponent }).values {
            notify("New episode", name(["id": eps[0]]) + (eps.count > 1 ? " and \(eps.count - 1) more" : ""), id: "new:" + eps[0])
        }
    }

    func notify(_ title: String, _ body: String, id: String) {
        let c = UNMutableNotificationContent()
        c.title = title
        c.body = body
        c.sound = .default
        UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: id, content: c, trigger: nil))
    }

    // Banners also while the app is in front.
    func userNotificationCenter(_ c: UNUserNotificationCenter, willPresent n: UNNotification,
                                withCompletionHandler h: @escaping (UNNotificationPresentationOptions) -> Void) {
        h([.banner, .sound])
    }

    func name(_ j: [String: Any]) -> String {
        let id = j["id"] as? String ?? ""
        return ((id as NSString).lastPathComponent as NSString).deletingPathExtension
    }

    var active: [[String: Any]] { jobs.filter { ["downloading", "queued"].contains($0["status"] as? String ?? "") } }
    var playing: Bool { (tv?["view"] as? String) == "player" && ((tv?["age"] as? Double) ?? 99) < 15 }

    func updateIcon() {
        let n = active.count
        item.button?.title = n > 0 ? " \(n)" : ""
        item.button?.appearsDisabled = up != true
    }

    // ------------------------------------------------------------------ menu bar

    func menuNeedsUpdate(_ menu: NSMenu) {
        menu.removeAllItems()
        func info(_ t: String) { let i = NSMenuItem(title: t, action: nil, keyEquivalent: ""); i.isEnabled = false; menu.addItem(i) }
        func act(_ t: String, _ s: Selector, _ k: String = "") { menu.addItem(withTitle: t, action: s, keyEquivalent: k).target = self }

        if up == true {
            info("hplayer is running · port \(base.port ?? 8080)")
        } else {
            info("hplayer is not running")
            act("Start the server", #selector(startServer))
        }
        if playing, let tv = tv {
            menu.addItem(.separator())
            let pos = tv["position"] as? Double ?? 0, dur = tv["duration"] as? Double ?? 0
            info("\((tv["paused"] as? Bool ?? false) ? "⏸" : "▶") \(tv["title"] as? String ?? "") · \(clock(pos)) / \(clock(dur))")
            act((tv["paused"] as? Bool ?? false) ? "Resume" : "Pause", #selector(togglePlay))
            act("Next episode", #selector(nextEpisode))
        }
        if !active.isEmpty || queued > 0 {
            menu.addItem(.separator())
            for j in active.prefix(6) {
                let have = j["have"] as? Double ?? 0, total = j["total"] as? Double ?? 0, speed = j["speed"] as? Double ?? 0
                let pct = total > 0 ? String(format: "%.0f%%", have / total * 100) : "starting"
                info("⬇ \(name(j)) · \(pct)" + (speed > 0 ? String(format: " · %.1f MB/s", speed / 1_048_576) : ""))
            }
            if queued > 0 { info("\(queued) more queued") }
        }
        menu.addItem(.separator())
        act("Open hplayer", #selector(showWindow), "o")
        if up == true { act("Open the player on the TV", #selector(openOnTV)) }
        let login = NSMenuItem(title: "Open at login", action: #selector(toggleLogin), keyEquivalent: "")
        login.target = self
        login.state = SMAppService.mainApp.status == .enabled ? .on : .off
        menu.addItem(login)
        menu.addItem(.separator())
        menu.addItem(NSMenuItem(title: "Quit hplayer", action: #selector(NSApplication.terminate(_:)), keyEquivalent: ""))
    }

    @objc func startServer() { lastStart = nil; up = nil; serverLost() }
    @objc func togglePlay() { api("api/remote/cmd", ["cmd": "toggle"]) { _ in self.poll() } }
    @objc func nextEpisode() { api("api/remote/cmd", ["cmd": "next"]) { _ in self.poll() } }
    @objc func openOnTV() { api("api/tv/open", ["path": "/"]) { _ in } }

    @objc func toggleLogin() {
        do {
            if SMAppService.mainApp.status == .enabled { try SMAppService.mainApp.unregister() }
            else { try SMAppService.mainApp.register() }
        } catch {
            let a = NSAlert()
            a.messageText = "Could not change “Open at login”"
            a.informativeText = error.localizedDescription
            a.runModal()
        }
    }

    // Copy, paste and friends reach the web view only through a main menu that has them.
    func mainMenu() -> NSMenu {
        let bar = NSMenu()
        func sub(_ title: String, _ items: [NSMenuItem]) {
            let m = NSMenu(title: title)
            items.forEach { m.addItem($0) }
            bar.addItem(withTitle: title, action: nil, keyEquivalent: "").submenu = m
        }
        func mi(_ t: String, _ s: Selector?, _ k: String, _ mods: NSEvent.ModifierFlags = .command) -> NSMenuItem {
            let i = NSMenuItem(title: t, action: s, keyEquivalent: k)
            i.keyEquivalentModifierMask = mods
            return i
        }
        let view = [mi("Reload", #selector(App.reload), "r"), .separator(), mi("Actual Size", #selector(App.zoomReset), "0"),
                    mi("Zoom In", #selector(App.zoomIn), "="), mi("Zoom Out", #selector(App.zoomOut), "-")]
        view.forEach { $0.target = self }
        let close = mi("Close hplayer (stays in the menu bar)", #selector(App.closeWindow), "q")
        close.target = self
        sub("hplayer", [mi("Hide hplayer", #selector(NSApplication.hide(_:)), "h"), .separator(),
                        close])
        sub("Edit", [mi("Undo", Selector(("undo:")), "z"), mi("Redo", Selector(("redo:")), "z", [.command, .shift]), .separator(),
                     mi("Cut", #selector(NSText.cut(_:)), "x"), mi("Copy", #selector(NSText.copy(_:)), "c"),
                     mi("Paste", #selector(NSText.paste(_:)), "v"), mi("Select All", #selector(NSText.selectAll(_:)), "a")])
        sub("View", view)
        sub("Window", [mi("Close", #selector(NSWindow.performClose(_:)), "w"),
                       mi("Minimize", #selector(NSWindow.performMiniaturize(_:)), "m")])
        return bar
    }
}

let app = NSApplication.shared
let delegate = App()
app.delegate = delegate
app.setActivationPolicy(.accessory)   // showWindow() adds the Dock icon
app.run()
