"""Offline compatibility for runtimes saved by previous releases."""

from core import Failure, contained, read

LEGACY_SHARED_SLOT = "nextendo-shared"
LEGACY_ROOTS = 'nextendo-roots.pem'


def legacy_runtime(c, game_id):
    """Find an older shared runtime that supports an offline launch."""
    root = c.library/'games'/game_id/LEGACY_SHARED_SLOT
    current = root/'current'
    try:
        if root.is_symlink() or root.parent.is_symlink() or (root/'releases').is_symlink():
            return None
        if not current.is_symlink() or not current.is_dir(): return None
        runtime = contained(root/'releases', current.resolve(strict=True))
        if read(runtime/'manifest.json', {}).get('gameId') != game_id: return None
        if not (runtime/'dmhost').is_file() or not (runtime/'Info.plist').is_file(): return None
        return runtime
    except (Failure, OSError, ValueError, RuntimeError):
        return None
