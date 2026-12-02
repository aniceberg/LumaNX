"""Bounded retention for logs, job records, save backups and leftovers, plus the
library-wide storage report and cleanup behind Settings › Storage.

Every step returns the items it removed (or, with dry_run, would remove) as
{kind, path, bytes, action}; bytes are APFS-private bytes, i.e. space freed.
Saves, managed sources, mappings, benchmarks and anything on the NAS are never touched.
"""
from contextlib import nullcontext, suppress
from pathlib import Path
import re
import shutil
import time

from apfs import private_bytes
from core import Failure, read

LOG_LIMIT = 20 << 20
LOG_DAYS = 30
JOBS_KEPT = 200
QUIET_JOBS_KEPT = 5            # catalog/preflight refreshes run on every library reload
QUIET_OPERATIONS = ('catalog', 'preflight', 'fetchCovers', 'replaceCover')
FINISHED = ('completed', 'failed', 'cancelled')
BACKUPS_KEPT = 10
BACKUP_DAYS = 7
REQUEST_DAYS = 7
DAY = 86400


def held(path):
    path = Path(path)
    if path.is_symlink(): return 0
    if path.is_file(): return private_bytes(path)
    return sum(private_bytes(p) for p in path.rglob('*') if p.is_file() and not p.is_symlink())


def remove(path, items, kind, dry_run, bytes=None):
    path = Path(path)
    items.append(dict(kind=kind, path=str(path), bytes=held(path) if bytes is None else bytes, action='delete'))
    if dry_run: return
    if path.is_dir() and not path.is_symlink(): shutil.rmtree(path)
    else: path.unlink(missing_ok=True)


def roll(path, limit=LOG_LIMIT, items=None, dry_run=False):
    """Keep one previous generation of an append-only log once it passes the limit."""
    path = Path(path)
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size <= limit: return
        previous = path.with_name(path.name + '.1')
        if items is not None:
            items.append(dict(kind='logs', path=str(previous), bytes=held(previous) if previous.exists() else 0, action='rotate'))
        if not dry_run: path.replace(previous)
    except OSError: pass


def logs(c, dry_run=False):
    items = []; folder = c.private / 'logs'; now = time.time()
    if folder.is_dir() and not folder.is_symlink():
        for path in sorted(folder.iterdir()):
            if path.is_symlink() or not path.is_file(): continue
            if path.name.startswith('game-') and path.suffix == '.log': roll(path, items=items, dry_run=dry_run)
            elif now - path.stat().st_mtime > LOG_DAYS * DAY: remove(path, items, 'logs', dry_run)
    cache = c.library / 'cache'
    if cache.is_dir():
        for pattern in ('*/*/logs/*.log', '*/*/*/logs/*.log'):
            for path in sorted(cache.glob(pattern)): roll(path, items=items, dry_run=dry_run)
    return items


def jobs(c, dry_run=False):
    folder = c.private / 'jobs'; items = []
    if not folder.is_dir() or folder.is_symlink(): return items
    finished = []
    for path in folder.glob('*.json'):
        if path.name.startswith('queued-') or path == getattr(c, 'jobpath', None): continue
        record = read(path, {}) or {}
        if record.get('state') in FINISHED:
            finished.append((record.get('ended') or record.get('started') or 0, record.get('operation'), path))
    finished.sort(reverse=True)
    quiet = [row for row in finished if row[1] in QUIET_OPERATIONS]
    other = [row for row in finished if row[1] not in QUIET_OPERATIONS]
    for _, _, path in quiet[QUIET_JOBS_KEPT:] + other[JOBS_KEPT:]:
        remove(path, items, 'jobs', dry_run)
    return items


def backups(c, game_id, dry_run=False):
    """Automatic save backups: the newest ten plus a week; manual ones are kept."""
    root = c.library / 'backups' / game_id; items = []
    if not root.is_dir() or root.is_symlink(): return items
    rows = []
    for path in root.iterdir():
        if path.is_symlink() or not re.fullmatch('[0-9a-f]{32}', path.name): continue
        manifest = read(path / 'manifest.json', {}) or {}
        if manifest.get('reason', 'manual') == 'manual' or not isinstance(manifest.get('created'), (int, float)): continue
        rows.append((manifest['created'], path))
    rows.sort(reverse=True)
    cutoff = time.time() - BACKUP_DAYS * DAY
    for created, path in rows[BACKUPS_KEPT:]:
        if created < cutoff: remove(path, items, 'backups', dry_run)
    return items


def leftovers(c, game, dry_run=False):
    """Host binaries of superseded NAS publications, and finished install staging."""
    items = []; root = c.library / 'games' / game['id']
    if not root.is_dir() or root.is_symlink(): return items
    current = (game.get('nasRuntime') or {}).get('id')
    for base in (root, root / 'nextendo', root / 'nextendo-shared'):
        hosts = base / 'nas-hosts'
        if hosts.is_dir() and not hosts.is_symlink():
            for path in sorted(hosts.iterdir()):
                installed = (c.private / 'nas-code' / game['id'] / path.name).is_dir()
                if path.name != current or installed: remove(path, items, 'leftovers', dry_run)
            if not dry_run:
                with suppress(OSError): hosts.rmdir()
    return items


def engine_copies(c, game_id, dry_run=False, doomed=()):
    """Share a workspace's engine files with the prepared engine they were copied from."""
    import filecmp, os, uuid
    from compact_cache import native_clone, workspaces
    items = []
    for root in workspaces(c, game_id):
        engine = root / 'engine'; marker = engine / '.source-ready'
        if engine.is_symlink() or not marker.is_file(): continue
        fingerprint = marker.read_text().strip()
        # Sharing with a snapshot the same cleanup removes would free nothing.
        if not re.fullmatch(r'(bundled|external)-[a-f0-9]{64}', fingerprint) or fingerprint in doomed: continue
        source = c.private / 'engines' / fingerprint / 'source'
        if not source.is_dir() or source.is_symlink(): continue
        shared = 0
        for path in engine.rglob('*'):
            if path.is_symlink() or not path.is_file() or path == marker: continue
            original = source / path.relative_to(engine)
            if original.is_symlink() or not original.is_file(): continue
            try:
                if original.stat().st_size != path.stat().st_size: continue
                held_bytes = private_bytes(path)
                if held_bytes <= 0 or not filecmp.cmp(original, path, shallow=False): continue
                if not dry_run:
                    temporary = path.with_name('.clone-' + uuid.uuid4().hex)
                    try:
                        if not native_clone(original, temporary): continue
                        shutil.copystat(path, temporary); c.check(); os.replace(temporary, path)
                    finally: temporary.unlink(missing_ok=True)
                shared += held_bytes
            except OSError: continue
        if shared: items.append(dict(kind='engineCopies', path=str(engine), bytes=shared, action='relink'))
    return items


def current_engines(c):
    """Fingerprints this worker would use now (bundled and online)."""
    import contextlib
    from engine import inspect_source
    found = set()
    if c.engine is not None:
        with contextlib.suppress(Exception): found.add(inspect_source(c)['fingerprint'])
    if c.r.get('onlineEngineDir'):
        with contextlib.suppress(Exception):
            from online import select_engine
            saved = c.engine
            try:
                c.engine = select_engine(dict(c.r, network='nextendo')); found.add(inspect_source(c)['fingerprint'])
            finally: c.engine = saved
    return found


def referenced_engines(c):
    """Fingerprints build workspaces were last refreshed from. Another LumaNX
    version (whose worker hashes differently) may still use these."""
    found = set(); cache = c.library / 'cache'
    if cache.is_dir():
        for pattern in ('*/*/engine/.source-ready', '*/*/*/engine/.source-ready'):
            for marker in cache.glob(pattern):
                with suppress(OSError): found.add(marker.read_text().strip())
    return found


def prune_engines(c, dry_run=False):
    """Remove prepared engine snapshots nothing uses; keep the newest other one.

    The snapshot name hashes this worker's own engine code, so an app of another
    version names its snapshots differently: keep every snapshot a workspace
    references as well as the current ones. Callers hold the exclusive toolchain
    lock (or only list, with dry_run), so no build reads a snapshot being removed."""
    engines = c.private / 'engines'
    if not engines.is_dir() or engines.is_symlink(): return []
    keep = current_engines(c) | referenced_engines(c)
    ready = sorted((p for p in engines.iterdir() if p.is_dir() and not p.is_symlink() and (p / 'ready.json').is_file()),
                   key=lambda p: (p / 'ready.json').stat().st_mtime_ns, reverse=True)
    keep |= {p.name for p in [p for p in ready if p.name not in keep][:1]}
    items = []
    for path in sorted(engines.iterdir()):
        if path.is_symlink() or not path.is_dir() or path.name in keep: continue
        if not (re.fullmatch(r'(bundled|external)-[a-f0-9]{64}', path.name) or path.name.startswith(('.partial-', '.previous-'))): continue
        remove(path, items, 'engine', dry_run)
    return items


def requests(c, dry_run=False):
    folder = c.private / 'requests'; items = []; now = time.time()
    if folder.is_dir() and not folder.is_symlink():
        for path in folder.glob('*.json'):
            if not path.is_symlink() and now - path.stat().st_mtime > REQUEST_DAYS * DAY:
                remove(path, items, 'leftovers', dry_run)
    return items


def stale_publish_records(c, catalog, dry_run=False):
    """Forget a finished publication's local release once nothing local refers to it."""
    changed = False
    for game in catalog.get('games', []):
        entry = game.get('nasRuntime') or {}; name = entry.get('localRelease')
        if not isinstance(name, str) or Path(name).name != name: continue
        base = c.library / 'games' / game['id']
        if entry.get('slot'): base = base / entry['slot']
        current = base / 'current'
        pointed = current.is_symlink() and current.resolve().name == name
        if not (base / 'releases' / name).exists() and not pointed:
            if not dry_run: entry.pop('localRelease'); changed = True
    return changed


def automatic(c, game=None):
    """Cheap, best-effort pass after builds and launches."""
    try:
        logs(c); jobs(c); requests(c)
        if game is not None:
            backups(c, game['id']); leftovers(c, game); engine_copies(c, game['id'])
    except (Failure, OSError, ValueError) as error:
        c.emit('message', 'Housekeeping was deferred: ' + str(error))


# ---- Settings › Storage ----------------------------------------------------

def report(c):
    """Real (APFS-private) bytes per category across the library and app data."""
    from storage import category_bytes
    lib = c.library; private = c.private; seen = set()
    # Runtimes first, so cache objects cloned from runtime files count as free.
    order = (('runtimes', [lib / 'games']), ('buildCache', [lib / 'cache']), ('sources', [lib / 'sources']),
             ('engines', [private / 'engines']), ('logs', [private / 'logs', private / 'jobs']),
             ('backups', [lib / 'backups']),
             ('other', [lib / 'saves', lib / 'benchmarks', lib / 'temp', private / 'nas-code', private / 'app-updates']))
    values = {name: category_bytes(paths, seen) for name, paths in order}
    values['total'] = sum(v for v in values.values() if v is not None)
    values['free'] = shutil.disk_usage(lib if lib.exists() else private).free
    return values


def cleanup_items(c, dry_run):
    import compact_cache
    items = []
    # A dry run only reads, so the Storage panel works while a game runs or builds.
    with (nullcontext() if dry_run else c.lock('execution')):
        catalog = c.catalog()
        doomed = {Path(item['path']).name for item in prune_engines(c, dry_run=True)}
        for game in catalog.get('games', []):
            if not re.fullmatch('[0-9A-Fa-f]{16}', game.get('id', '')): continue
            c.begin(('Measure ' if dry_run else 'Clean up ') + game.get('name', game['id']))
            items += compact_cache.maintain(c, game, dry_run)
            items += engine_copies(c, game['id'], dry_run, doomed)
            items += backups(c, game['id'], dry_run)
            items += leftovers(c, game, dry_run)
        if not dry_run:
            with c.lock():
                catalog = c.catalog()
                if stale_publish_records(c, catalog): c.save_catalog(catalog)
        items += logs(c, dry_run) + jobs(c, dry_run) + requests(c, dry_run)
        if dry_run: items += prune_engines(c, dry_run=True)
        else:
            # Engines are only removed while no game runs and no build uses the toolchain.
            try:
                with c.toolchain_lock(exclusive=True): items += prune_engines(c)
            except Failure: c.emit('message', 'Engine snapshots were kept because a game or build is running.')
    return items


def summarize(items):
    totals = {}
    for item in items:
        totals[item['kind']] = totals.get(item['kind'], 0) + item['bytes']
    return dict(items=items, totals=totals, bytes=sum(totals.values()))


def storage_report(c):
    return dict(report=report(c), **summarize(cleanup_items(c, dry_run=True)))


def storage_cleanup(c):
    dry_run = c.r.get('dryRun') is not False
    result = summarize(cleanup_items(c, dry_run))
    return dict(result, dryRun=dry_run, report=report(c))
