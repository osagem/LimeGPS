// LimeGPS 地图选点窗口（原生 macOS WKWebView 宿主）
// 由 limegps_gui.py 启动，加载本地地图页面；页面确认后通过 JS 消息请求关闭窗口。
import Cocoa
import WebKit

final class MapWindowController: NSObject, NSApplicationDelegate, NSWindowDelegate,
                                WKUIDelegate, WKNavigationDelegate, WKScriptMessageHandler {
    private var window: NSWindow!
    private var webView: WKWebView!
    private let targetURL: URL
    private let windowTitle: String
    private let windowWidth: CGFloat
    private let windowHeight: CGFloat

    init(url: URL, title: String, width: CGFloat, height: CGFloat) {
        self.targetURL = url
        self.windowTitle = title
        self.windowWidth = width
        self.windowHeight = height
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupMainMenu()

        let config = WKWebViewConfiguration()
        config.userContentController.add(self, name: "limegps")

        let rect = NSRect(x: 0, y: 0, width: windowWidth, height: windowHeight)
        window = NSWindow(contentRect: rect,
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered,
                          defer: false)
        window.title = windowTitle
        window.minSize = NSSize(width: 420, height: 600)
        window.isReleasedWhenClosed = false
        window.delegate = self
        window.center()

        webView = WKWebView(frame: rect, configuration: config)
        webView.autoresizingMask = [.width, .height]
        webView.uiDelegate = self
        webView.navigationDelegate = self
        window.contentView = webView

        window.makeKeyAndOrderFront(nil)
        webView.load(URLRequest(url: targetURL))
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return true
    }

    func windowWillClose(_ notification: Notification) {
        NSApp.terminate(nil)
    }

    // 页面确认回填后，通过 messageHandlers.limegps 请求关闭窗口
    func userContentController(_ userContentController: WKUserContentController,
                               didReceive message: WKScriptMessage) {
        guard message.name == "limegps" else { return }
        DispatchQueue.main.async { [weak self] in
            self?.window.close()
        }
    }

    // 若页面调用 window.close()，同样关闭窗口
    func webViewDidClose(_ webView: WKWebView) {
        window.close()
    }

    // 归因链接等 target="_blank" 链接交由系统默认浏览器打开
    func webView(_ webView: WKWebView,
                 createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction,
                 windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = navigationAction.request.url {
            NSWorkspace.shared.open(url)
        }
        return nil
    }

    func webView(_ webView: WKWebView,
                 didFailProvisionalNavigation navigation: WKNavigation!,
                 withError error: Error) {
        FileHandle.standardError.write("页面加载失败: \(error.localizedDescription)\n".data(using: .utf8)!)
    }

    private func setupMainMenu() {
        let mainMenu = NSMenu()

        let appItem = NSMenuItem()
        mainMenu.addItem(appItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "关闭窗口", action: Selector(("performClose:")), keyEquivalent: "w")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "退出 LimeGPS 地图",
                        action: #selector(NSApplication.terminate(_:)),
                        keyEquivalent: "q")
        appItem.submenu = appMenu

        let editItem = NSMenuItem()
        mainMenu.addItem(editItem)
        let editMenu = NSMenu(title: "编辑")
        editMenu.addItem(withTitle: "复制", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu

        NSApp.mainMenu = mainMenu
    }
}

func parseArguments() -> (URL, String, CGFloat, CGFloat)? {
    let args = Array(CommandLine.arguments.dropFirst())
    guard let first = args.first, let url = URL(string: first) else { return nil }
    var title = "LimeGPS · 地图选点"
    var width: CGFloat = 560
    var height: CGFloat = 780
    var index = 1
    while index < args.count {
        switch args[index] {
        case "--title":
            if index + 1 < args.count { title = args[index + 1]; index += 1 }
        case "--width":
            if index + 1 < args.count, let value = Double(args[index + 1]) {
                width = CGFloat(value); index += 1
            }
        case "--height":
            if index + 1 < args.count, let value = Double(args[index + 1]) {
                height = CGFloat(value); index += 1
            }
        default:
            break
        }
        index += 1
    }
    return (url, title, max(420, width), max(600, height))
}

guard let (url, title, width, height) = parseArguments() else {
    FileHandle.standardError.write("用法: LimeGPSMap <url> [--title 标题] [--width 560] [--height 780]\n".data(using: .utf8)!)
    exit(2)
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let controller = MapWindowController(url: url, title: title, width: width, height: height)
app.delegate = controller
app.run()
