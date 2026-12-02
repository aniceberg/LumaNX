"""One verified shared-chain runtime for offline and Nextendo play.

This is installation policy, outside producer recipes. Rebuild caches, saves,
rollback links and NAS publication pins are never discarded here.
"""
import re
import shutil

from core import Cancelled, Failure, read


def candidate(c, game):
    from online import offline_runtime, SHARED
    from recovery import game_root
    root = game_root(c, 'games', game['id'])
    if (root/SHARED).is_symlink() or (root/SHARED/'releases').is_symlink(): return None
    runtime = offline_runtime(c, game['id'])
    if runtime is None: return None
    manifest = read(runtime/'manifest.json', {})
    sources = sorted(p['sha256'] for p in game['packages'])
    if (not sources or manifest.get('sourceHashes') != sources
            or manifest.get('assetCompression') or not manifest.get('onlineImageReader')
            or not (runtime/'online/routes.tsv').is_file()):
        return None
    return runtime


def verify(c, game):
    from build import validate_runtime
    from incremental import runtime_inventory
    runtime = candidate(c, game)
    if runtime is None:
        raise Failure('Prepare a matching Nextendo shared runtime before using it for both play modes.')
    c.begin('Verify shared offline and online runtime')
    manifest = read(runtime/'manifest.json', {})
    validate_runtime(runtime)
    sealed = manifest.get('artifacts')
    if not sealed or runtime_inventory(c, runtime) != sealed:
        raise Failure('Shared runtime integrity check failed; existing offline files were kept.')
    return runtime


def set_preference(c, enabled):
    with c.lock():
        catalog = c.catalog()
        game = next(g for g in catalog['games'] if g['id'] == c.r['gameId'])
        game['sharedRuntimeRequested'] = enabled
        c.save_catalog(catalog)


def consolidate(c):
    """Validate first, commit the preference, then retire only the active offline release."""
    with c.lock('execution'):
        game = c.game()
        runtime = verify(c, game)
        from recovery import game_root
        root = game_root(c, 'games', game['id'])
        current = root/'current'
        source = None
        if current.exists() or current.is_symlink():
            if not current.is_symlink() or (root/'releases').is_symlink():
                raise Failure('Prepare this legacy offline runtime before consolidating play modes.')
            source = current.resolve(strict=True)
            if (source.parent != root/'releases' or source.is_symlink()
                    or not re.fullmatch(r'(?:(?:[0-9a-f]{24}|assets)-[0-9]+|(?:restored|nas-local)-[0-9a-f]{32})', source.name)):
                raise Failure('Offline runtime path is not a managed release; files were kept.')
            # Do not unexpectedly change the game's selected version.
            old = read(source/'manifest.json', {})
            new = read(runtime/'manifest.json', {})
            if old.get('gameId') != game['id'] or old.get('sourceHashes') != new.get('sourceHashes'):
                raise Failure('Offline and Nextendo runtimes use different game sources; files were kept.')
        c.check()
        set_preference(c, True)
        retained = False
        removed = False
        if source is not None:
            # Every other alias and NAS registration still owns its target.
            links = [p.resolve() for slot in (root, root/'nextendo', root/'nextendo-shared')
                     if slot.is_dir() and not slot.is_symlink()
                     for p in slot.iterdir() if p.is_symlink() and p != current]
            nas = game.get('nasRuntime') or {}
            retained = (any(p.is_relative_to(source) for p in links)
                        or not nas.get('slot') and nas.get('localRelease') == source.name)
            # No cancellation between detaching the old active pointer and retiring
            # its files. An interruption afterwards still leaves shared play ready.
            try:
                current.unlink()
            except OSError:
                set_preference(c, game.get('sharedRuntimeRequested', False))
                raise
            if not retained:
                try:
                    shutil.rmtree(source)
                    removed = True
                except OSError:
                    c.emit('message', 'Shared play is ready; some previous offline files could not be removed.')
        return dict(path=str(runtime), sharedRuntimeRequested=True,
                    offlineRuntimeRemoved=removed, offlineRuntimeRetained=retained)


def configure(c):
    enabled = c.r.get('enabled')
    if type(enabled) is not bool: raise Failure('Choose whether to use one shared runtime.')
    if enabled: return consolidate(c)
    with c.lock('execution'):
        set_preference(c, False)
    return dict(sharedRuntimeRequested=False, requiresPreparation=True)


def build(c, target='macos'):
    from build import build as producer
    from online import enabled
    game = c.game()
    if target == 'macos' and not enabled(c) and game.get('sharedRuntimeRequested') is True:
        # An explicit preference must not silently recreate a second huge runtime.
        return consolidate(c)
    result = producer(c, target)
    if (target == 'macos' and enabled(c) and game.get('sharedRuntimeRequested', True) is True
            and not any(d.get('code') == 'shader_partial' for d in c.job.get('diagnostics', []))
            and candidate(c, c.game()) is not None):
        try:
            result = dict(result, sharedRuntime=consolidate(c))
        except (Failure, OSError, Cancelled) as error:
            # The producer already succeeded. Keep both working runtimes if optional
            # consolidation fails; retrying the preference performs verification again.
            c.emit('message', 'Build completed; shared runtime consolidation was deferred: '+str(error))
    return result
