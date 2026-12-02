"""Consolidation preserves playability, saved data and rebuild inputs."""
import io
import contextlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'Worker'))
from core import Context, Failure, Cancelled, atomic
from incremental import runtime_inventory
import shared_runtime as shared

GAME='0400C3F00006E000'

class SharedRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();base=Path(self.tmp.name).resolve()
        self.c=Context(dict(operation='setSharedRuntime',privateRoot=str(base/'private'),library=str(base/'library'),gameId=GAME,enabled=True))
        self.c.emit=lambda *a,**kw:None
        self.c.save_catalog(dict(schema=1,games=[dict(id=GAME,packages=[dict(sha256='f'*64)])]))
        self.root=self.c.library/'games'/GAME
        self.offline=self.release(self.root,'a')
        self.online=self.release(self.root/'nextendo-shared','b',online=True)
        save=self.c.library/'saves'/GAME/'save.dat';save.parent.mkdir(parents=True);save.write_bytes(b'save')
        self.save=save
        cache=self.c.library/'cache'/GAME/'checkpoint';cache.parent.mkdir(parents=True);cache.write_bytes(b'cached shaders')
        self.cache=cache
    def tearDown(self):self.tmp.cleanup()
    def release(self,slot,key,online=False):
        runtime=slot/'releases'/(key*24+'-1');runtime.mkdir(parents=True)
        (slot/'current').symlink_to(runtime.relative_to(slot))
        for folder in ['romfs','modules','shaders/b-abc']:(runtime/folder).mkdir(parents=True)
        (runtime/'romfs/asset').write_bytes(b'game asset')
        (runtime/'dmhost').write_bytes(b'host');(runtime/'Info.plist').write_bytes(b'plist')
        for ext in ['patched.bin','fixups.tsv','gates.tsv']:(runtime/'modules'/('main.'+ext)).write_bytes(b'module')
        (runtime/'shaders/b-abc/key_b.json').write_text('{"chain":"abc"}')
        (runtime/'shaders/b-abc/key_b.metallib').write_bytes(b'shader')
        if online:
            (runtime/'online').mkdir();(runtime/'online/routes.tsv').write_bytes(b'routes')
        m=dict(schema=1,gameId=GAME,sourceHashes=['f'*64],chain='abc',created=1,
               graphics='nvn',preparationMode='registered',onlineImageReader=online)
        atomic(runtime/'manifest.json',m)
        m['artifacts']=runtime_inventory(self.c,runtime);atomic(runtime/'manifest.json',m)
        return runtime
    def test_consolidation_removes_only_active_offline_runtime_and_is_repeatable(self):
        result=shared.configure(self.c)
        self.assertTrue(result['offlineRuntimeRemoved']);self.assertFalse(self.offline.exists())
        self.assertFalse((self.root/'current').is_symlink())
        self.assertEqual(shared.candidate(self.c,self.c.game()),self.online)
        self.assertTrue(self.c.game()['sharedRuntimeRequested'])
        self.assertEqual(self.save.read_bytes(),b'save');self.assertEqual(self.cache.read_bytes(),b'cached shaders')
        self.assertFalse(shared.configure(self.c)['offlineRuntimeRemoved'])
    def test_corrupt_online_payload_keeps_offline_files_and_preference(self):
        (self.online/'romfs/asset').write_bytes(b'corrupted')
        with self.assertRaises(Failure):shared.configure(self.c)
        self.assertTrue(self.offline.exists());self.assertTrue((self.root/'current').is_symlink())
        self.assertNotIn('sharedRuntimeRequested',self.c.game())
    def test_mismatched_sources_and_legacy_slots_are_not_consolidated(self):
        cat=self.c.catalog();cat['games'][0]['packages'][0]['sha256']='e'*64;self.c.save_catalog(cat)
        with self.assertRaises(Failure):shared.configure(self.c)
        self.assertTrue(self.offline.exists())
        cat['games'][0]['packages'][0]['sha256']='f'*64;self.c.save_catalog(cat)
        (self.root/'current').unlink();(self.root/'current').mkdir()
        with self.assertRaises(Failure):shared.configure(self.c)
        self.assertTrue(self.offline.exists())
    def test_rollback_link_and_nas_pin_keep_the_referenced_release(self):
        for pin in ('rollback','nas'):
            with self.subTest(pin=pin):
                if not (self.root/'current').exists():(self.root/'current').symlink_to(self.offline.relative_to(self.root))
                if pin=='rollback':(self.root/'rollback').symlink_to(self.offline.relative_to(self.root))
                else:
                    (self.root/'rollback').unlink()
                    cat=self.c.catalog();cat['games'][0]['nasRuntime']=dict(localRelease=self.offline.name);self.c.save_catalog(cat)
                self.assertTrue(shared.configure(self.c)['offlineRuntimeRetained'])
                self.assertTrue(self.offline.exists());self.assertTrue(self.online.exists())
    def test_catalog_failure_cancellation_and_busy_execution_keep_active_offline(self):
        with patch.object(self.c,'save_catalog',side_effect=OSError('disk full')):
            with self.assertRaises(OSError):shared.configure(self.c)
        with patch.object(shared,'verify',side_effect=Cancelled()):
            with self.assertRaises(Cancelled):shared.configure(self.c)
        with self.c.lock('execution'):
            with self.assertRaises(Failure):shared.configure(self.c)
        self.assertEqual((self.root/'current').resolve(),self.offline)
    def test_shared_offline_prepare_never_invokes_build_producers(self):
        shared.configure(self.c)
        with patch('build.build',side_effect=AssertionError('unnecessary producer')):
            self.assertEqual(shared.build(self.c)['path'],str(self.online))
        self.assertFalse(self.offline.exists())
    def test_online_build_defaults_to_sharing_and_opt_out_allows_separate_builds(self):
        self.c.r['network']='nextendo'
        with patch('build.build',return_value=dict(path=str(self.online))):
            self.assertIn('sharedRuntime',shared.build(self.c))
        self.c.r['enabled']=False;shared.configure(self.c)
        self.assertFalse(self.c.game()['sharedRuntimeRequested'])
        with patch('build.build',return_value=dict(path='separate')) as producer:
            self.assertEqual(shared.build(self.c),dict(path='separate'))
            producer.assert_called_once()
    def test_failed_or_partial_online_build_does_not_retire_offline(self):
        self.c.r['network']='nextendo'
        with patch('build.build',side_effect=Failure('build failed')):
            with self.assertRaises(Failure):shared.build(self.c)
        self.c.job['diagnostics']=[dict(code='shader_partial')]
        with patch('build.build',return_value=dict(path=str(self.online))):shared.build(self.c)
        self.assertTrue(self.offline.exists());self.assertTrue((self.root/'current').exists())
    def test_unusable_shared_runtime_does_not_fall_back_to_duplicating_a_build(self):
        shared.configure(self.c);(self.online/'online/routes.tsv').unlink()
        with patch('build.build',side_effect=AssertionError('unnecessary producer')):
            with self.assertRaises(Failure):shared.build(self.c)
