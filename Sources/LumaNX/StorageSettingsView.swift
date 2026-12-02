import SwiftUI

/// Disk usage by category, as the worker measures it: APFS clones count once.
struct StorageUsage: Codable {
    var runtimes: Int64?; var buildCache: Int64?; var sources: Int64?; var engines: Int64?
    var logs: Int64?; var backups: Int64?; var other: Int64?; var total: Int64?; var free: Int64?
}

struct StorageItem: Codable {
    var kind: String; var path: String; var bytes: Int64; var action: String; var estimate: Bool?
}

struct StorageReport: Codable {
    var report: StorageUsage
    var items: [StorageItem]
    var totals: [String:Int64]
    var bytes: Int64
}

extension Store {
    private var storageRequest: [String:Any] { ["onlineEngineDir":preferences.onlineEngineDir ?? ""] }

    func loadStorage(completion: @escaping (StorageReport?) -> Void) {
        let libraryId = preferences.libraryId
        worker("storageReport", extra:storageRequest, visible:false) { result in
            guard libraryId == self.preferences.libraryId else { return }
            completion(Self.decode(StorageReport.self,result))
        }
    }

    func cleanStorage(completion: @escaping () -> Void) {
        guard !executionBusy, queue.isEmpty else { error = "请先结束游戏及准备任务，再清理存储空间。"; return }
        let libraryId = preferences.libraryId
        var request = storageRequest; request["dryRun"] = false
        executionTask = worker("storageCleanup", extra:request) { result in
            guard libraryId == self.preferences.libraryId else { return }
            let freed = (result["bytes"] as? NSNumber)?.int64Value ?? 0
            self.notice = String(format:L("已释放 %@。"), ByteCountFormatter.string(fromByteCount:freed,countStyle:.file))
            self.refresh(); completion()
        }
    }
}

struct StorageSettingsPanel: View {
    @EnvironmentObject var store: Store
    @State private var report: StorageReport?
    @State private var loading = false
    @State private var confirming = false

    private static let categories: [(String, KeyPath<StorageUsage, Int64?>)] = [
        ("游戏运行文件", \.runtimes), ("构建缓存", \.buildCache), ("源文件", \.sources),
        ("引擎副本", \.engines), ("日志与任务记录", \.logs), ("存档备份", \.backups), ("其他", \.other)]

    /// What each cleanup step removes, in the order the confirmation lists them.
    private static let kinds: [(String, String)] = [
        ("duplicate", "重复的游戏数据"), ("gameData", "NAS 游戏的本地游戏数据"), ("uncompressed", "未压缩的构建缓存"),
        ("engine", "旧引擎副本"), ("engineCopies", "重复的引擎文件"), ("staleShaders", "过期的着色器缓存"),
        ("workspace", "已替换的构建目录"), ("backups", "旧的自动存档备份"), ("logs", "日志"),
        ("jobs", "任务记录"), ("leftovers", "残留文件")]

    private func size(_ bytes: Int64?) -> String {
        bytes.map { ByteCountFormatter.string(fromByteCount:$0,countStyle:.file) } ?? "—"
    }

    var body: some View {
        GlassPanel(title:"存储空间",symbol:"internaldrive") {
            if let report {
                Grid(alignment:.leading,horizontalSpacing:16,verticalSpacing:6) {
                    ForEach(Self.categories, id:\.0) { name, path in
                        GridRow {
                            Text(L(name)).foregroundStyle(.secondary)
                            Text(size(report.report[keyPath:path])).monospacedDigit().gridColumnAlignment(.trailing)
                        }
                    }
                    Divider()
                    GridRow {
                        Text(L("合计")).bold()
                        Text(size(report.report.total)).monospacedDigit().bold()
                    }
                    GridRow {
                        Text(L("磁盘可用")).foregroundStyle(.secondary)
                        Text(size(report.report.free)).monospacedDigit()
                    }
                }.font(.callout).frame(maxWidth:360,alignment:.leading)
                .help(L("按实际占用计算，APFS 克隆共享的数据只计一次。"))
                HStack {
                    Text(report.bytes > 0 ? String(format:L("可释放约 %@"), size(report.bytes)) : L("没有可清理的内容"))
                        .font(.callout).foregroundStyle(.secondary)
                    Spacer()
                    Button(L("重新计算")) { load() }.disabled(loading)
                    Button(L("清理…")) { confirming = true }
                        .disabled(loading || report.bytes == 0 || store.executionBusy || !store.queue.isEmpty)
                        .help(L("不会删除存档、源文件、键位映射或 NAS 上的内容。"))
                }
            } else {
                HStack(spacing:8) {
                    if loading { ProgressView().controlSize(.small) }
                    Text(L(loading ? "正在计算存储空间…" : "无法读取存储空间。")).font(.callout).foregroundStyle(.secondary)
                    Spacer()
                    if !loading { Button(L("重新计算")) { load() } }
                }
            }
        }
        .onAppear { if report == nil { load() } }
        // A failed report reaches the shared error banner; stop the spinner with it.
        .onChange(of: store.error) { _, value in if value != nil { loading = false } }
        .alert(L("清理存储空间？"), isPresented:$confirming) {
            Button(L("清理"), role:.destructive) { store.cleanStorage { load() } }
            Button(L("取消"), role:.cancel) {}
        } message: {
            Text(summary)
        }
    }

    private var summary: String {
        guard let report else { return "" }
        let lines = Self.kinds.compactMap { kind, name -> String? in
            guard let bytes = report.totals[kind], bytes > 0 else { return nil }
            return L(name) + "：" + size(bytes)
        }
        return (lines + [L("存档、源文件和 NAS 上的内容不受影响。")]).joined(separator:"\n")
    }

    private func load() {
        loading = true
        store.loadStorage { value in report = value; loading = false }
    }
}
