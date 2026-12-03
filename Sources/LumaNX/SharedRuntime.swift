import Foundation
import AppKit

@MainActor extension Store {
    func confirmSharedRuntime(_ game: Game, enabled: Bool) {
        guard !executionBusy, queue.isEmpty else { return }
        let alert = NSAlert()
        alert.messageText = L(enabled ? "共用一个离线与联机运行版本？" : "允许单独的离线运行版本？")
        alert.informativeText = L(enabled
            ? "校验 Nextendo 运行版本后移除单独的离线版本。存档和回滚版本保留。"
            : "下次准备离线游戏时会另建离线版本，占用额外空间。")
        alert.addButton(withTitle: L(enabled ? "共用运行版本" : "允许单独版本"))
        alert.addButton(withTitle: L("取消"))
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        setSharedRuntime(game, enabled: enabled)
    }

    func setSharedRuntime(_ game: Game, enabled: Bool) {
        guard !executionBusy, queue.isEmpty else { return }
        let libraryID = preferences.libraryId
        selection = "tasks"
        executionTask = worker("setSharedRuntime", extra: ["gameId":game.id, "enabled":enabled]) { _ in
            guard self.preferences.libraryId == libraryID else { return }
            self.notice = enabled ? "离线与联机现在共用一个运行版本。" : "下次准备离线游戏时将创建单独版本。"
            self.refresh()
        }
    }
}
