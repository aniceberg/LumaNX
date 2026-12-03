"""Lossless, local rebuild archives shared by a game's offline/online workspaces.

Stage paths and checkpoint hashes stay unchanged. Restore runs under the build's
execution lock before stage validation; packing runs only after a successful build.
Neither installed runtimes nor managed sources are archive candidates.
"""
from compression import zstd
from functools import wraps
import ctypes
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import uuid

from apfs import private_bytes
from core import Failure, atomic, chain_of, read

MANIFEST = 'compact-cache.json'
MIN_BYTES = 8 << 20
BLOCK = 8 << 20
RESERVE = 64 << 20


def safe(root, relative):
    root = Path(root)
    rel = Path(relative)
    if rel.is_absolute() or not rel.parts or any(p in ('.', '..') for p in rel.parts):
        raise Failure('Invalid compact cache path; retained files were kept.')
    path = root / rel
    if root.resolve() != root or path.resolve() != path:
        raise Failure('Compact cache links are not supported; retained files were kept.')
    return path


def location(c, root):
    root = Path(root)
    relative = root.relative_to(c.library / 'cache')
    if len(relative.parts) not in (2, 3) or not re.fullmatch('[A-Fa-f0-9]{16}', relative.parts[0]):
        raise Failure('Invalid build workspace; retained files were kept.')
    if len(relative.parts) == 3 and relative.parts[1] not in ('nextendo', 'nextendo-shared'):
        raise Failure('Invalid build workspace; retained files were kept.')
    safe(c.library, str(root.relative_to(c.library)))
    return safe(c.library, f'cache/{relative.parts[0]}/.compact/objects')


def manifest(root):
    path = safe(root, MANIFEST)
    value = read(path, {'schema': 1, 'files': {}})
    if not isinstance(value, dict) or value.get('schema') != 1 or not isinstance(value.get('files'), dict):
        raise Failure('Compact cache manifest is invalid; retained files were kept.')
    for name, record in value['files'].items():
        safe(root, name)
        if (not isinstance(record, dict) or not re.fullmatch('[a-f0-9]{64}', str(record.get('sha256', '')))
                or type(record.get('size')) is not int or record['size'] < 0
                or type(record.get('mode')) is not int or not 0 <= record['mode'] <= 0o777
                or type(record.get('mtime')) is not int
                or record.get('codec', 'zstd') not in ('zstd', 'raw')):
            raise Failure('Compact cache manifest is invalid; retained files were kept.')
    return value


def stamp(path):
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns



def cleanup_temporary(c, root):
    removed = 0
    if not root.exists(): return removed
    for path in root.iterdir():
        if (re.fullmatch(r'\.(?:pack|clone|cache-restore)-[a-f0-9]{32}', path.name)
                and not path.is_symlink() and path.is_file()):
            c.check(); removed += path.stat().st_size; path.unlink()
    return removed


def verify(c, path, record, output=None):
    """Bounded-memory decompression; check the complete original before use."""
    sha = hashlib.sha256(); size = 0
    stream = path.open('rb') if record.get('codec') == 'raw' else zstd.open(path, 'rb', options={zstd.DecompressionParameter.window_log_max: 27})
    with stream:
        while block := stream.read(min(BLOCK, record['size'] - size + 1)):
            c.check(); size += len(block)
            if size > record['size']:
                raise Failure('Compact cache verification failed; retained files were kept.')
            sha.update(block)
            if output is not None: output.write(block)
            c.progress(size, record['size'])
    if size != record['size'] or sha.hexdigest() != record['sha256']:
        raise Failure('Compact cache verification failed; retained files were kept.')



def object_path(store, record):
    return safe(store, record['sha256'] + ('.raw' if record.get('codec') == 'raw' else '.zst'))


def native_clone(source, destination):
    """Only zero-copy filesystem clones qualify; never silently copy huge files."""
    library = ctypes.CDLL(None, use_errno=True)
    return hasattr(library, 'clonefile') and library.clonefile(os.fsencode(source), os.fsencode(destination), 0) == 0


def runtime_files(c, game_id):
    """Use sealed runtime hashes to find clone candidates, then verify their bytes."""
    root = safe(c.library, 'games/' + game_id); result = {}
    if not root.exists(): return result
    for path in root.rglob('manifest.json'):
        try:
            safe(root, path.relative_to(root))
            files = read(path, {}).get('artifacts', {}).get('files', {})
            for name, value in files.items():
                if (isinstance(value, list) and len(value) == 2 and type(value[0]) is int
                        and value[0] >= MIN_BYTES and re.fullmatch('[a-f0-9]{64}', str(value[1]))):
                    candidate = safe(path.parent, name)
                    if candidate.is_file() and candidate.stat().st_size == value[0]:
                        result.setdefault(value[1], []).append(candidate)
        except (Failure, OSError, ValueError, AttributeError): continue
    return result


def shared_object(c, store, record, runtimes, verified=None):
    """Pin a runtime's existing APFS blocks with an independent immutable clone."""
    verified = verified if verified is not None else set()
    raw_record = dict(record, codec='raw'); target = object_path(store, raw_record)
    if target.exists():
        key = (str(target), stamp(target))
        if key not in verified:
            verify(c, target, raw_record); verified.add(key)
        return target
    for source in runtimes.get(record['sha256'], []):
        temporary = store / ('.clone-' + uuid.uuid4().hex)
        try:
            if not native_clone(source, temporary): continue
            verify(c, temporary, raw_record)
            with temporary.open('rb') as stream: os.fsync(stream.fileno())
            c.check(); os.replace(temporary, target)
            verified.add((str(target), stamp(target)))
            return target
        except (Failure, OSError): continue
        finally: temporary.unlink(missing_ok=True)
    return None


def restore(c, root):
    """Restore exact files, not producers; interrupted restoration is resumable."""
    root = Path(root)
    if not (root / MANIFEST).exists() and not (root / MANIFEST).is_symlink(): return 0
    store = location(c, root); value = manifest(root)
    cleanup_temporary(c, root)
    missing = sum(r['size'] for name, r in value['files'].items() if not safe(root, name).exists())
    required = missing
    raw_bytes = sum(r['size'] for name, r in value['files'].items() if r.get('codec') == 'raw' and not safe(root, name).exists())
    probe = root / ('.clone-probe-' + uuid.uuid4().hex)
    try:
        if raw_bytes and native_clone(root / MANIFEST, probe): required -= raw_bytes
    finally: probe.unlink(missing_ok=True)
    if required and shutil.disk_usage(c.library).free < required + RESERVE:
        raise Failure('Not enough space to expand the rebuild cache. The compressed cache is intact; free space and retry.')
    for name, record in list(value['files'].items()):
        c.check(); target = safe(root, name)
        if not target.exists():
            c.begin('Restore cached build files')
            source = object_path(store, record)
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = root / ('.cache-restore-' + uuid.uuid4().hex)
            try:
                if record.get('codec') == 'raw' and native_clone(source, temporary):
                    verify(c, temporary, record)
                    with temporary.open('rb') as stream: os.fsync(stream.fileno())
                else:
                    with temporary.open('xb') as out:
                        verify(c, source, record, out)
                        out.flush(); os.fsync(out.fileno())
                os.chmod(temporary, record['mode'])
                os.utime(temporary, ns=(record['mtime'], record['mtime']))
                c.check(); os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)
        elif not target.is_file():
            raise Failure('A rebuild cache destination is not a file; retained files were kept.')
        # A present workspace file wins over an older archived generation. The
        # existing stage hashes, not this manifest, decide whether it is reusable.
        del value['files'][name]
        atomic(root / MANIFEST, value)
    return missing


def candidates(c, root):
    from incremental import checkpoints
    expected = {}
    for files in checkpoints(root / 'checkpoints.json').values():
        expected.update(files)
    for folder in sorted(root.iterdir()):
        if not (folder.name in ('extract', 'shader', 'aoc', 'tools')
                or folder.name.startswith(('patched_', 'nro_'))): continue
        if folder.is_symlink() or not folder.is_dir(): continue
        for path in sorted(folder.rglob('*')):
            c.check()
            if path.is_symlink() or not path.is_file() or path.stat().st_size < MIN_BYTES: continue
            name = path.relative_to(root).as_posix()
            safe(root, name)
            # Never split a live SQLite WAL group across compact/plain storage.
            # Closed databases with no pending WAL can be archived normally.
            if path.name.endswith(('.db-wal', '.db-shm')): continue
            wal = path.with_name(path.name + '-wal')
            if path.suffix == '.db' and wal.exists() and wal.stat().st_size: continue
            yield path, expected.get(name)


def write_zstd(c, store, path, record, obj):
    """Write and verify a compressed object before it becomes visible."""
    temporary = store / ('.pack-' + uuid.uuid4().hex)
    try:
        with path.open('rb') as source, temporary.open('xb') as raw:
            with zstd.open(raw, 'wb', level=3) as out:
                done = 0
                while block := source.read(BLOCK):
                    c.check(); out.write(block); done += len(block); c.progress(done, record['size'])
            raw.flush(); os.fsync(raw.fileno())
        verify(c, temporary, record)
        c.check(); os.replace(temporary, obj)
    finally:
        temporary.unlink(missing_ok=True)


def pack(c, root, verified=None):
    """Commit and verify a compressed replacement before unlinking any original."""
    root = Path(root); store = location(c, root); value = manifest(root)
    verified = verified if verified is not None else set()
    result = dict(archivedBytes=0, storedBytes=0, files=0, skippedFiles=0)
    runtimes = runtime_files(c, root.relative_to(c.library/'cache').parts[0])
    for path, expected in candidates(c, root):
        c.check(); before = stamp(path); info = path.stat(); name = path.relative_to(root).as_posix()
        record = dict(size=info.st_size, mode=stat.S_IMODE(info.st_mode) & 0o777, mtime=info.st_mtime_ns)
        c.begin('Compact rebuild cache')
        # Hash once to locate shared objects and detect changed checkpoints.
        sha = hashlib.sha256(); done = 0
        with path.open('rb') as source:
            while block := source.read(BLOCK):
                c.check(); sha.update(block); done += len(block); c.progress(done, record['size'])
        record['sha256'] = sha.hexdigest()
        if stamp(path) != before or (expected and expected != [record['size'], record['sha256']]):
            result['skippedFiles'] += 1; continue
        store.mkdir(parents=True, exist_ok=True)
        obj = shared_object(c, store, record, runtimes, verified)
        record['codec'] = 'raw' if obj is not None else 'zstd'
        obj = obj or object_path(store, record)
        if not obj.exists():
            if shutil.disk_usage(c.library).free < record['size'] + RESERVE:
                result['skippedFiles'] += 1; continue
            write_zstd(c, store, path, record, obj)
            verified.add((str(obj), stamp(obj)))
        key = (str(obj), stamp(obj))
        if key not in verified:
            verify(c, obj, record); verified.add(key)
        if stamp(path) != before:
            raise Failure('Build cache changed during compaction; the original file was kept.')
        record['storedSize'] = obj.stat().st_size
        value['files'][name] = record
        # Persist the recovery route before removing the expanded copy. A crash
        # before unlink leaves both; a crash after unlink leaves a valid manifest.
        atomic(root / MANIFEST, value)
        c.check(); path.unlink()
        result['archivedBytes'] += record['size']; result['storedBytes'] += record['storedSize']; result['files'] += 1
    return result


def workspaces(c, game_id):
    if not re.fullmatch('[A-Fa-f0-9]{16}', game_id):
        raise Failure('Invalid game ID for cache compaction.')
    parent = safe(c.library, 'cache/' + game_id)
    if not parent.exists(): return []
    roots = []
    for base in (parent, parent/'nextendo', parent/'nextendo-shared'):
        if not base.exists() or base.is_symlink(): continue
        for root in sorted(base.iterdir()):
            if root.is_symlink() or not root.is_dir() or not (root/'identity.json').is_file(): continue
            safe(parent, root.relative_to(parent))
            identity = read(root/'identity.json', {})
            if identity.get('game') == game_id and identity.get('target') in ('macos', 'ios'):
                roots.append(root)
    return roots


def manifest_roots(c, game_id):
    parent = safe(c.library, 'cache/' + game_id)
    roots = []
    for base in (parent, parent/'nextendo', parent/'nextendo-shared'):
        if not base.exists() or base.is_symlink(): continue
        for root in base.iterdir():
            if root.is_dir() and not root.is_symlink() and (root/MANIFEST).exists():
                safe(parent, root.relative_to(parent)); roots.append(root)
    return roots


def collect(c, game_id):
    """Prune only immutable objects unreferenced by every known workspace."""
    # Read manifests even when an identity was damaged or removed; losing the
    # identity must never make a workspace's only archived copies collectible.
    roots = manifest_roots(c, game_id)
    keep = {(r['sha256'], 'raw' if r.get('codec') == 'raw' else 'zst') for root in roots for r in manifest(root)['files'].values()}
    store = safe(c.library, f'cache/{game_id}/.compact/objects')
    removed = cleanup_temporary(c, store) + sum(cleanup_temporary(c, root) for root in roots)
    if store.exists():
        for path in store.iterdir():
            if path.is_symlink() or not re.fullmatch(r'[a-f0-9]{64}\.(?:zst|raw)', path.name): continue
            if (path.stem, path.suffix[1:]) not in keep:
                c.check(); removed += path.stat().st_size; path.unlink()
    return removed



def share_existing(c, root, verified=None):
    """Upgrade earlier compressed records without expanding their stage files."""
    store = location(c, root); value = manifest(root)
    runtimes = runtime_files(c, root.relative_to(c.library/'cache').parts[0]); changed = 0
    for name, record in value['files'].items():
        if record.get('codec') == 'raw': continue
        obj = shared_object(c, store, record, runtimes, verified)
        if obj is not None:
            raw = dict(record, codec='raw', storedSize=obj.stat().st_size)
            value['files'][name] = raw
            atomic(root/MANIFEST, value); changed += 1
    return changed


def compact(c):
    """User-authorized maintenance operation for existing games."""
    with c.lock('execution'):
        game = c.game(); results = []; verified = set()
        for root in workspaces(c, game['id']):
            share_existing(c, root, verified)
            results.append(dict(workspace=str(root.relative_to(c.library)), **pack(c, root, verified)))
        removed = collect(c, game['id'])
        return dict(workspaces=results, prunedBytes=removed)


# ---- Storage maintenance -------------------------------------------------
# Each step returns the items it removed (or, with dry_run, would remove):
# {kind, path, bytes, action}. bytes are APFS-private bytes, i.e. real space.

CAPTURES = ('glslc_capture', 'vk_capture', 'gl_capture', 'ue_shaders')


def game_data(name):
    """Stage files re-extracted from the source on the next rebuild."""
    parts = Path(name).parts
    return bool(parts) and parts[0] in ('extract', 'aoc') and not set(parts) & set(CAPTURES)


def object_store(c, game_id):
    return safe(c.library, f'cache/{game_id}/.compact/objects')


def relink(c, game_id, dry_run=False):
    """Make each raw object share blocks with the runtime file it duplicates."""
    store = object_store(c, game_id); items = []
    if not store.is_dir(): return items
    runtimes = runtime_files(c, game_id)
    for obj in sorted(store.glob('*.raw')):
        sha = obj.stem
        if obj.is_symlink() or sha not in runtimes: continue
        held = private_bytes(obj)
        if held < MIN_BYTES: continue
        for source in runtimes[sha]:
            if dry_run:
                items.append(dict(kind='duplicate', path=str(obj), bytes=held, action='relink')); break
            temporary = store / ('.clone-' + uuid.uuid4().hex)
            try:
                if not native_clone(source, temporary): continue
                verify(c, temporary, dict(codec='raw', size=obj.stat().st_size, sha256=sha))
                c.check(); os.replace(temporary, obj)
                items.append(dict(kind='duplicate', path=str(obj), bytes=held, action='relink')); break
            except (Failure, OSError): continue
            finally: temporary.unlink(missing_ok=True)
    return items


def recompress(c, game_id, dry_run=False):
    """Compress raw objects that no runtime shares any more (e.g. after asset compression)."""
    store = object_store(c, game_id); items = []
    if not store.is_dir(): return items
    runtimes = runtime_files(c, game_id); roots = manifest_roots(c, game_id)
    for obj in sorted(store.glob('*.raw')):
        sha = obj.stem
        if obj.is_symlink() or sha in runtimes or not re.fullmatch('[a-f0-9]{64}', sha): continue
        held = private_bytes(obj)
        if held < MIN_BYTES: continue
        item = dict(kind='uncompressed', path=str(obj), bytes=held, action='recompress', estimate=True)
        if dry_run: items.append(item); continue
        size = obj.stat().st_size
        if shutil.disk_usage(c.library).free < size + RESERVE: continue
        record = dict(size=size, sha256=sha, codec='zstd')
        target = object_path(store, record)
        if not target.exists(): write_zstd(c, store, obj, record, target)
        else: verify(c, target, record)
        stored = target.stat().st_size
        for root in roots:
            value = manifest(root); changed = False
            for entry in value['files'].values():
                if entry['sha256'] == sha and entry.get('codec') == 'raw':
                    entry['codec'] = 'zstd'; entry['storedSize'] = stored; changed = True
            if changed: atomic(root / MANIFEST, value)
        c.check(); obj.unlink()
        items.append(dict(item, bytes=max(held - stored, 0), estimate=False))
    return items


def has_local_runtime(c, game_id):
    root = safe(c.library, 'games/' + game_id)
    return any((base / 'current').exists() for base in (root, root / 'nextendo', root / 'nextendo-shared'))


def lean(c, game_id, dry_run=False):
    """Keep only shader work for a game that plays from the NAS.

    Game-data stage files are dropped; their checkpoints stay, so the next build
    re-extracts them from the source and, with identical bytes, reuses shaders."""
    items = []; dropped = set(); kept = set()
    for root in manifest_roots(c, game_id) + [r for r in workspaces(c, game_id) if not (r / MANIFEST).exists()]:
        value = manifest(root) if (root / MANIFEST).exists() else {'schema': 1, 'files': {}}
        for name, record in list(value['files'].items()):
            key = (record['sha256'], 'raw' if record.get('codec') == 'raw' else 'zst')
            if game_data(name):
                dropped.add(key)
                if not dry_run: del value['files'][name]
            else: kept.add(key)
        for folder in ('extract', 'aoc'):
            base = root / folder
            if base.is_symlink() or not base.is_dir(): continue
            for path in sorted(base.rglob('*')):
                name = path.relative_to(root).as_posix()
                if path.is_symlink() or not path.is_file() or not game_data(name): continue
                held = private_bytes(path)
                if held >= MIN_BYTES: items.append(dict(kind='gameData', path=str(path), bytes=held, action='delete'))
                if not dry_run: c.check(); path.unlink()
        if not dry_run and (root / MANIFEST).exists(): atomic(root / MANIFEST, value)
    store = object_store(c, game_id)
    for sha, suffix in sorted(dropped - kept):
        obj = store / f'{sha}.{suffix}'
        if obj.is_file() and not obj.is_symlink():
            items.append(dict(kind='gameData', path=str(obj), bytes=private_bytes(obj), action='delete'))
    if not dry_run: collect(c, game_id)
    return items


def stale_shaders(c, root, dry_run=False):
    """Drop shader caches of chains this workspace's engine no longer produces."""
    cache = root / 'shader/cache'; items = []
    chain = chain_of(root / 'engine')
    if chain is None or cache.is_symlink() or not cache.is_dir(): return items
    from incremental import checkpoints
    referenced = {name for files in checkpoints(root / 'checkpoints.json').values() for name in files}
    if (root / MANIFEST).exists(): referenced |= set(manifest(root)['files'])
    for path in sorted(cache.iterdir()):
        match = re.fullmatch(r'(?:cas|b)-([0-9a-f]{12})(?:\.db(?:-wal|-shm)?|\.img)?', path.name)
        if not match or match[1] == chain or path.relative_to(root).as_posix() in referenced: continue
        if path.is_symlink(): continue
        held = private_bytes(path) if path.is_file() else sum(private_bytes(p) for p in path.rglob('*') if p.is_file() and not p.is_symlink())
        items.append(dict(kind='staleShaders', path=str(path), bytes=held, action='delete'))
        if not dry_run:
            c.check(); shutil.rmtree(path) if path.is_dir() else path.unlink()
    return items


def unused_workspaces(c, game_id, dry_run=False):
    """Workspaces a newer one for the same slot and target replaced."""
    parent = safe(c.library, 'cache/' + game_id); items = []
    for base in (parent, parent/'nextendo', parent/'nextendo-shared'):
        if not base.is_dir() or base.is_symlink(): continue
        active = {read(m, {}).get('directory') for m in base.glob('workspace-*.json')}
        if not active - {None}: continue
        for root in sorted(base.iterdir()):
            if root.is_symlink() or not root.is_dir() or root.name in active or root.name.startswith('.'): continue
            if not (root / 'identity.json').is_file(): continue
            held = sum(private_bytes(p) for p in root.rglob('*') if p.is_file() and not p.is_symlink())
            items.append(dict(kind='workspace', path=str(root), bytes=held, action='delete'))
            if not dry_run: c.check(); shutil.rmtree(root)
    return items


def maintain(c, game, dry_run=False):
    """All cache maintenance for one game, cheapest and safest first."""
    game_id = game['id']; items = []
    if not (c.library / 'cache' / game_id).is_dir(): return items
    items += unused_workspaces(c, game_id, dry_run)
    for root in workspaces(c, game_id): items += stale_shaders(c, root, dry_run)
    if game.get('nasRuntime') and not has_local_runtime(c, game_id): items += lean(c, game_id, dry_run)
    items += relink(c, game_id, dry_run)
    items += recompress(c, game_id, dry_run)
    if not dry_run: collect(c, game_id)
    return items


def after_build(producer):
    @wraps(producer)
    def wrapped(c, *args, **kwargs):
        result = producer(c, *args, **kwargs)
        # The producer has already installed/exported successfully. A concurrent
        # build can claim the lock first; skip optional maintenance in that case.
        try:
            graph = getattr(c, 'buildGraph', None)
            if graph is not None:
                with c.lock('execution'):
                    report = pack(c, graph.root)
                    maintain(c, c.game())
                result = dict(result, cacheCompaction=report)
            import housekeeping
            housekeeping.automatic(c, c.game())
        except (Failure, OSError, EOFError, ValueError, zstd.ZstdError) as error:
            c.emit('message', 'Build completed; cache compaction was deferred: ' + str(error))
        return result
    return wrapped
