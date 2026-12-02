import Foundation
import AppKit

@MainActor extension Store {
    func confirmAssetCompression(_ game:Game,enabled:Bool) {
        guard !executionBusy,queue.isEmpty else {return}
        let alert=NSAlert()
        alert.messageText=L(enabled ? "使用压缩游戏资源？" : "使用未压缩游戏资源？")
        alert.informativeText=L(game.assetCompressionCapable==true ? "校验新版本后移除旧版本以释放空间，期间需要临时可用空间。存档保留。" : "下次准备时生效，当前游戏仍可运行。")
        alert.addButton(withTitle:L(enabled ? "使用压缩" : "保持未压缩"));alert.addButton(withTitle:L("取消"))
        guard alert.runModal() == .alertFirstButtonReturn else {return}
        setAssetCompression(game,enabled:enabled)
    }
    func setAssetCompression(_ game:Game,enabled:Bool) {
        guard !executionBusy,queue.isEmpty else {return}
        let libraryId=preferences.libraryId;selection="tasks"
        executionTask=worker(enabled ? "compressAssets" : "uncompressAssets",extra:["gameId":game.id]) {result in
            guard self.preferences.libraryId==libraryId else {return}
            self.notice=result["requiresPreparation"] as? Bool==true ? "已为下次准备选择压缩。当前游戏文件已保留。" : "资源存储偏好已更新。"
            self.refresh()
        }
    }
}
