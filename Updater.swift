import AppKit
import Foundation
import SwiftUI

// MARK: - GitHub Releases Updater (macOS)

struct ReleaseAsset: Decodable, Equatable {
    let name: String
    let browserDownloadURL: URL
    let size: Int64

    enum CodingKeys: String, CodingKey {
        case name
        case browserDownloadURL = "browser_download_url"
        case size
    }
}

struct ReleaseInfo: Decodable, Equatable {
    let tagName: String
    let htmlURL: URL
    let body: String?
    let assets: [ReleaseAsset]

    enum CodingKeys: String, CodingKey {
        case tagName = "tag_name"
        case htmlURL = "html_url"
        case body
        case assets
    }

    var version: String {
        tagName.trimmingCharacters(in: .whitespacesAndNewlines)
            .replacingOccurrences(of: "^[vV]", with: "", options: .regularExpression)
    }

    var dmgAsset: ReleaseAsset? {
        let matches = assets.filter { $0.name.lowercased().hasSuffix(".dmg") }
        return matches.first { $0.name.lowercased().hasPrefix("devnet") } ?? matches.first
    }
}

func parseSemVer(_ value: String) -> [Int] {
    let cleaned = value.trimmingCharacters(in: .whitespacesAndNewlines)
        .replacingOccurrences(of: "^[vV]", with: "", options: .regularExpression)
    let core = cleaned.split(whereSeparator: { $0 == "-" || $0 == "+" }).first.map(String.init) ?? cleaned
    var parts = core.split(separator: ".").map { token -> Int in
        let digits = token.prefix(while: \.isNumber)
        return Int(digits) ?? 0
    }
    while parts.count < 3 { parts.append(0) }
    return parts
}

func isNewerVersion(_ remote: String, than current: String) -> Bool {
    let r = parseSemVer(remote)
    let c = parseSemVer(current)
    let count = max(r.count, c.count)
    for i in 0..<count {
        let rv = i < r.count ? r[i] : 0
        let cv = i < c.count ? c[i] : 0
        if rv != cv { return rv > cv }
    }
    return false
}

enum UpdateState: Equatable {
    case idle
    case checking
    case available
    case upToDate
    case downloading
    case installing
    case error
}

final class UpdateStore: NSObject, ObservableObject, URLSessionDownloadDelegate {
    static let repo = "SajjadMohabati/DevNet"
    static let apiURL = URL(string: "https://api.github.com/repos/\(repo)/releases/latest")!
    static let checkInterval: TimeInterval = 4 * 60 * 60   // 4 hours
    static let startupDelay: TimeInterval = 15

    @Published var state: UpdateState = .idle
    @Published var latest: ReleaseInfo?
    @Published var progress: Double = 0
    @Published var statusText = ""
    @Published var error: String?

    var currentVersion: String { AppInfo.version }
    var busy: Bool { state == .checking || state == .downloading || state == .installing }
    var available: Bool {
        guard let latest else { return false }
        return isNewerVersion(latest.version, than: currentVersion)
    }

    private var timer: Timer?
    private var notifiedVersion = ""
    private var downloadTask: URLSessionDownloadTask?
    private lazy var downloadSession: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.httpAdditionalHeaders = ["User-Agent": "DevNet/\(AppInfo.version) (macOS)"]
        return URLSession(configuration: config, delegate: self, delegateQueue: nil)
    }()

    func startSchedule() {
        guard timer == nil else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + Self.startupDelay) { [weak self] in
            self?.check(manual: false)
        }
        timer = Timer.scheduledTimer(withTimeInterval: Self.checkInterval, repeats: true) { [weak self] _ in
            self?.check(manual: false)
        }
    }

    func check(manual: Bool = true) {
        guard !busy else { return }
        error = nil
        if manual {
            state = .checking
            statusText = "Checking for updates…"
        }
        var request = URLRequest(url: Self.apiURL, timeoutInterval: 12)
        request.setValue("application/vnd.github+json", forHTTPHeaderField: "Accept")
        request.setValue("DevNet/\(currentVersion) (macOS)", forHTTPHeaderField: "User-Agent")

        URLSession.shared.dataTask(with: request) { [weak self] data, response, err in
            guard let self else { return }
            if let http = response as? HTTPURLResponse, http.statusCode == 404 {
                onMain { self.finishCheck(release: nil, error: "No GitHub releases published yet.", manual: manual) }
                return
            }
            guard err == nil, let data else {
                onMain { self.finishCheck(release: nil, error: "Couldn’t reach GitHub to check for updates.", manual: manual) }
                return
            }
            do {
                let release = try JSONDecoder().decode(ReleaseInfo.self, from: data)
                onMain { self.finishCheck(release: release, error: nil, manual: manual) }
            } catch {
                onMain { self.finishCheck(release: nil, error: "Couldn’t parse GitHub release metadata.", manual: manual) }
            }
        }.resume()
    }

    private func finishCheck(release: ReleaseInfo?, error: String?, manual: Bool) {
        if let error {
            if manual {
                self.state = .error
                self.error = error
                self.statusText = error
            }
            return
        }
        guard let release else { return }
        UserDefaults.standard.set(Date().timeIntervalSince1970, forKey: "updateLastChecked")
        self.latest = release
        self.error = nil

        if isNewerVersion(release.version, than: currentVersion) {
            self.state = .available
            self.statusText = "DevNet \(release.version) is available"
            if notifiedVersion != release.version {
                notifiedVersion = release.version
                notifyUser(release)
            }
        } else if manual {
            self.state = .upToDate
            self.statusText = "Up to date (\(currentVersion))"
            DispatchQueue.main.asyncAfter(deadline: .now() + 5) { [weak self] in
                if self?.state == .upToDate {
                    self?.state = .idle
                    self?.statusText = ""
                }
            }
        } else {
            self.state = .idle
            self.statusText = ""
        }
    }

    private func notifyUser(_ release: ReleaseInfo) {
        background {
            let safeVer = release.version.replacingOccurrences(of: "\"", with: "")
            let script = "display notification \"DevNet \(safeVer) is ready to install.\" with title \"DevNet Update Available\""
            _ = sh("/usr/bin/osascript", "-e", script)
        }
    }

    // MARK: - Download & seamless install

    func install() {
        guard !busy, let release = latest else { return }
        guard let asset = release.dmgAsset else {
            NSWorkspace.shared.open(release.htmlURL)
            return
        }
        error = nil
        state = .downloading
        progress = 0
        statusText = "Downloading \(release.version)…"

        let task = downloadSession.downloadTask(with: asset.browserDownloadURL)
        downloadTask = task
        task.resume()
    }

    func urlSession(_ session: URLSession, downloadTask: URLSessionDownloadTask,
                    didWriteData bytesWritten: Int64, totalBytesWritten: Int64, totalBytesExpectedToWrite: Int64) {
        let total = totalBytesExpectedToWrite > 0 ? totalBytesExpectedToWrite : (latest?.dmgAsset?.size ?? 0)
        guard total > 0 else { return }
        let frac = min(0.95, Double(totalBytesWritten) / Double(total))
        onMain {
            if self.state == .downloading { self.progress = frac }
        }
    }

    func urlSession(_ session: URLSession, downloadTask: URLSessionDownloadTask, didFinishDownloadingTo location: URL) {
        let dmgURL = FileManager.default.temporaryDirectory.appendingPathComponent("DevNet-update-\(UUID().uuidString).dmg")
        do {
            try? FileManager.default.removeItem(at: dmgURL)
            try FileManager.default.moveItem(at: location, to: dmgURL)
        } catch {
            onMain { self.failInstall("Couldn’t save update download.") }
            return
        }
        onMain {
            self.state = .installing
            self.progress = 1.0
            self.statusText = "Installing \(self.latest?.version ?? "")…"
        }
        background { self.applyDMG(dmgURL) }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        guard let error else { return }
        onMain { self.failInstall("Download failed: \(error.localizedDescription)") }
    }

    private func applyDMG(_ dmgURL: URL) {
        defer { try? FileManager.default.removeItem(at: dmgURL) }

        let plistXML = sh("/usr/bin/hdiutil", "attach", "-nobrowse", "-noverify", "-noautoopen", "-plist", dmgURL.path)
        guard let data = plistXML.data(using: .utf8),
              let plist = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any],
              let entities = plist["system-entities"] as? [[String: Any]],
              let mountPoint = entities.compactMap({ $0["mount-point"] as? String }).first
        else {
            onMain { self.failInstall("Couldn’t mount the downloaded update DMG.") }
            return
        }
        defer { _ = sh("/usr/bin/hdiutil", "detach", "-quiet", mountPoint) }

        let sourceApp = URL(fileURLWithPath: mountPoint).appendingPathComponent("DevNet.app")
        guard FileManager.default.fileExists(atPath: sourceApp.path) else {
            onMain { self.failInstall("DevNet.app was not found inside the downloaded DMG.") }
            return
        }

        // Replace the running bundle if it lives in /Applications, otherwise install into /Applications/DevNet.app.
        let targetApp: URL = {
            let current = Bundle.main.bundleURL
            return current.pathExtension == "app" && current.path.hasPrefix("/Applications/")
                ? current
                : URL(fileURLWithPath: "/Applications/DevNet.app")
        }()

        let fm = FileManager.default
        let staging = targetApp.deletingLastPathComponent().appendingPathComponent(".DevNet-new-\(UUID().uuidString).app")
        var installed = false

        if fm.isWritableFile(atPath: targetApp.deletingLastPathComponent().path) {
            do {
                try? fm.removeItem(at: staging)
                try fm.copyItem(at: sourceApp, to: staging)
                if fm.fileExists(atPath: targetApp.path) {
                    _ = try fm.replaceItemAt(targetApp, withItemAt: staging)
                } else {
                    try fm.moveItem(at: staging, to: targetApp)
                }
                installed = true
            } catch {
                try? fm.removeItem(at: staging)
            }
        }

        if !installed {
            let err = runAdmin([
                ["/bin/rm", "-rf", targetApp.path],
                ["/usr/bin/ditto", sourceApp.path, targetApp.path],
            ])
            if let err {
                onMain { self.failInstall(err.isEmpty ? "Update cancelled." : err) }
                return
            }
        }

        // Relaunch the updated app after a brief delay and quit the old instance.
        onMain {
            self.statusText = "Restarting DevNet…"
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/bin/sh")
            p.arguments = ["-c", "sleep 0.6 && /usr/bin/open -n \"\(targetApp.path)\""]
            try? p.run()
            NSApp.terminate(nil)
        }
    }

    private func failInstall(_ message: String) {
        self.error = message
        self.statusText = message
        self.progress = 0
        self.state = available ? .available : .error
    }
}
