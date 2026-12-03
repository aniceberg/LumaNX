"""Storage maintenance must free real space without touching user data or build identity."""
import contextlib
import ctypes
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'Worker'))
from core import atomic, read
from apfs import clone_info
import compact_cache as cache
import housekeeping

TITLE = '0400000000010000'
CHAIN = 'aaaaaaaaaaaa'
DATA = b'romfs bytes ' * 20000


def clonefile(source, destination):
    return ctypes.CDLL(None).clonefile(os.fsencode(source), os.fsencode(destination), 0) == 0


class Library:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='maintenance-')
        base = Path(self.tmp.name).resolve()
        self.library = base/'library'; self.private = base/'private'
        self.library.mkdir(); self.private.mkdir()
        messages = self.messages = []
        @contextlib.contextmanager
        def lock(*a, **k): yield
        self.catalog = {'schema': 1, 'games': [dict(id=TITLE, name='Test', packages=[])]}
        self.c = SimpleNamespace(library=self.library, private=self.private, check=lambda: None,
                                 progress=lambda *a: None, begin=lambda *a: None,
                                 emit=lambda kind, message='', **k: messages.append(message),
                                 lock=lock, toolchain_lock=lock, r={}, engine=None, jobpath=None,
                                 catalog=lambda: self.catalog,
                                 save_catalog=lambda value: setattr(self, 'catalog', value))
        self.threshold = patch.object(cache, 'MIN_BYTES', 1); self.threshold.start()
    def tearDown(self):
        self.threshold.stop(); self.tmp.cleanup()

    def workspace(self, name='offline', chain=CHAIN):
        root = self.library/'cache'/TITLE/name; root.mkdir(parents=True)
        atomic(root/'identity.json', dict(game=TITLE, target='macos'))
        atomic(root.parent/'workspace-macos.json', dict(schema=1, directory=name))
        header = root/'engine/dm/gfx/nvn/dmsh_chain.h'; header.parent.mkdir(parents=True)
        header.write_text(f'#define DMSH_CHAIN "{chain}"\n')
        return root

    def write(self, path, data=DATA):
        path = Path(path); path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(data); return path

    def runtime(self, data=DATA, current=True):
        release = self.library/'games'/TITLE/'releases/r1'
        romfs = self.write(release/'romfs.img', data)
        atomic(release/'manifest.json', dict(artifacts=dict(files={'romfs.img': [len(data), hashlib.sha256(data).hexdigest()]})))
        if current: (self.library/'games'/TITLE/'current').symlink_to(release, target_is_directory=True)
        return romfs

    def raw_object(self, root, data=DATA, name='extract/v0/RomFS.img', source=None):
        sha = hashlib.sha256(data).hexdigest()
        store = self.library/'cache'/TITLE/'.compact/objects'; store.mkdir(parents=True, exist_ok=True)
        obj = store/(sha + '.raw')
        if source is None or not clonefile(source, obj): self.write(obj, data)
        value = read(root/cache.MANIFEST, {'schema': 1, 'files': {}})
        value['files'][name] = dict(size=len(data), sha256=sha, mode=0o644, mtime=0, codec='raw', storedSize=len(data))
        atomic(root/cache.MANIFEST, value)
        return obj


@unittest.skipUnless(sys.platform == 'darwin', 'APFS clones')
class CacheMaintenanceTests(Library, unittest.TestCase):
    def test_relink_turns_a_real_duplicate_into_a_clone_and_leaves_clones_alone(self):
        romfs = self.runtime(); root = self.workspace()
        obj = self.raw_object(root)
        self.assertNotEqual(clone_info(obj)[1], clone_info(romfs)[1])
        self.assertEqual([i['action'] for i in cache.relink(self.c, TITLE, dry_run=True)], ['relink'])
        self.assertNotEqual(clone_info(obj)[1], clone_info(romfs)[1])
        cache.relink(self.c, TITLE)
        self.assertEqual(clone_info(obj)[1], clone_info(romfs)[1])
        self.assertEqual(obj.read_bytes(), DATA)
        self.assertEqual(cache.relink(self.c, TITLE), [])

    def test_orphaned_raw_object_is_recompressed_and_still_restores(self):
        root = self.workspace(); obj = self.raw_object(root)
        items = cache.recompress(self.c, TITLE)
        self.assertEqual(len(items), 1); self.assertFalse(obj.exists())
        record = read(root/cache.MANIFEST)['files']['extract/v0/RomFS.img']
        self.assertEqual(record['codec'], 'zstd')
        cache.restore(self.c, root)
        self.assertEqual((root/'extract/v0/RomFS.img').read_bytes(), DATA)

    def test_lean_keeps_shader_work_and_drops_game_data_only_for_nas_games(self):
        root = self.workspace(); obj = self.raw_object(root)
        live = self.write(root/'extract/v0/ExeFS/main', b'code' * 100)
        capture = self.write(root/'extract/v0/glslc_capture/s.bin', b'capture')
        shader = self.write(root/f'shader/cache/b-{CHAIN}.img', b'shader' * 100)
        game = dict(id=TITLE, nasRuntime=dict(id='x'))
        self.assertTrue(cache.maintain(self.c, game, dry_run=True))
        self.assertTrue(obj.exists() and live.exists())
        cache.maintain(self.c, game)
        self.assertFalse(obj.exists()); self.assertFalse(live.exists())
        self.assertTrue(shader.exists()); self.assertTrue(capture.exists())
        self.assertEqual(read(root/cache.MANIFEST)['files'], {})
        # A game with a local runtime keeps its game data.
        root2 = self.library/'cache'/TITLE/'offline'
        self.write(root2/'extract/v0/ExeFS/main', b'code')
        self.runtime(b'other' * 100)
        cache.maintain(self.c, game)
        self.assertTrue((root2/'extract/v0/ExeFS/main').exists())

    def test_stale_chain_caches_go_but_current_and_checkpointed_ones_stay(self):
        root = self.workspace()
        stale = self.write(root/'shader/cache/cas-bbbbbbbbbbbb.db', b'old')
        wal = self.write(root/'shader/cache/cas-bbbbbbbbbbbb.db-wal', b'old')
        current = self.write(root/f'shader/cache/cas-{CHAIN}.db', b'new')
        kept = self.write(root/'shader/cache/b-cccccccccccc.img', b'kept')
        atomic(root/'checkpoints.json', {'转换并编译 Metal 着色器': {'shader/cache/b-cccccccccccc.img': [4, 'f' * 64]}})
        cache.stale_shaders(self.c, root)
        self.assertFalse(stale.exists()); self.assertFalse(wal.exists())
        self.assertTrue(current.exists()); self.assertTrue(kept.exists())

    def test_replaced_workspaces_are_removed_active_one_kept(self):
        active = self.workspace('new')
        old = self.library/'cache'/TITLE/'old'; old.mkdir()
        atomic(old/'identity.json', dict(game=TITLE, target='macos'))
        cache.unused_workspaces(self.c, TITLE)
        self.assertTrue(active.exists()); self.assertFalse(old.exists())

    def test_workspace_engine_files_share_the_prepared_engine(self):
        fingerprint = 'bundled-' + 'a' * 64
        prepared = self.write(self.private/'engines'/fingerprint/'source/dm/tool.py', b'tool' * 2000)
        root = self.workspace()
        copy = self.write(root/'engine/dm/tool.py', b'tool' * 2000)
        edited = self.write(root/'engine/dm/edited.py', b'mine')
        self.write(self.private/'engines'/fingerprint/'source/dm/edited.py', b'base')
        (root/'engine/.source-ready').write_text(fingerprint)
        housekeeping.engine_copies(self.c, TITLE)
        self.assertEqual(clone_info(copy)[1], clone_info(prepared)[1])
        self.assertEqual(edited.read_bytes(), b'mine')


class HousekeepingTests(Library, unittest.TestCase):
    def test_engine_prune_keeps_current_and_newest_previous(self):
        engines = self.private/'engines'; names = ['bundled-' + c * 64 for c in 'abc']
        for index, name in enumerate(names):
            atomic(engines/name/'ready.json', {}); os.utime(engines/name/'ready.json', (index, index))
        # names[0] is still used by a workspace; names[2] is the newest other one.
        root = self.workspace(); (root/'engine/.source-ready').write_text(names[0])
        housekeeping.prune_engines(self.c)
        self.assertEqual(sorted(p.name for p in engines.iterdir()), [names[0], names[2]])

    def test_job_retention_keeps_quiet_refreshes_short(self):
        jobs = self.private/'jobs'
        for i in range(12): atomic(jobs/f'c{i}.json', dict(operation='catalog', state='completed', ended=i))
        atomic(jobs/'b.json', dict(operation='build', state='completed', ended=1))
        atomic(jobs/'running.json', dict(operation='catalog', state='running', started=0))
        atomic(jobs/'queued-x.json', dict(operation='build'))
        housekeeping.jobs(self.c)
        names = {p.name for p in jobs.iterdir()}
        self.assertEqual(len([n for n in names if n.startswith('c')]), housekeeping.QUIET_JOBS_KEPT)
        self.assertTrue({'b.json', 'running.json', 'queued-x.json', 'c11.json'} <= names)

    def test_backup_retention_keeps_manual_recent_and_newest_ten(self):
        root = self.library/'backups'/TITLE; old = time.time() - 30 * 86400
        for i in range(14):
            atomic(root/f'{i:032x}'/'manifest.json', dict(reason='build', created=old + i))
        atomic(root/('f' * 32)/'manifest.json', dict(reason='manual', created=0))
        atomic(root/('e' * 32)/'manifest.json', dict(reason='build', created=time.time()))
        housekeeping.backups(self.c, TITLE)
        left = {p.name for p in root.iterdir()}
        self.assertIn('f' * 32, left); self.assertIn('e' * 32, left)
        self.assertEqual(len(left), 11)  # the ten newest automatic backups plus the manual one
        self.assertNotIn(f'{0:032x}', left)

    def test_game_log_rolls_once_past_the_limit(self):
        log = self.write(self.private/'logs/game-x.log', b'x' * 50)
        housekeeping.roll(log, limit=10)
        self.assertFalse(log.exists()); self.assertTrue((self.private/'logs/game-x.log.1').exists())

    def test_cleanup_never_touches_saves_sources_or_mappings_and_dry_run_deletes_nothing(self):
        keep = [self.write(self.library/'saves'/TITLE/'save.bin', b's'),
                self.write(self.library/'sources'/TITLE/'game.nup', b'n'),
                self.write(self.library/'mappings'/f'{TITLE}.json', b'{}'),
                self.write(self.library/'benchmarks'/TITLE/'s/summary.json', b'{}')]
        stale = self.write(self.private/'requests/old.json', b'{}'); os.utime(stale, (0, 0))
        self.c.r = {'dryRun': True}
        result = housekeeping.storage_cleanup(self.c)
        self.assertTrue(result['dryRun']); self.assertTrue(stale.exists())
        self.assertIn('leftovers', result['totals'])
        self.c.r = {'dryRun': False}
        housekeeping.storage_cleanup(self.c)
        self.assertFalse(stale.exists())
        self.assertTrue(all(p.exists() for p in keep))


if __name__ == '__main__':
    unittest.main()
