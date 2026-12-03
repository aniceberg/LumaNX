"""Storage reports must explain files without counting aliases or containers twice."""
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'Worker'))
import storage

TITLE='0400000000010000'
B=4096

class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.c=SimpleNamespace(library=self.root,check=lambda:None)
    def tearDown(self): self.tmp.cleanup()
    def write(self,path,size):
        p=self.root/path;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(b'x'*size);return p
    def test_source_container_once_and_runtime_current_alias_not_followed(self):
        # Block-aligned sizes: the report counts allocated disk space.
        source=self.write(f'sources/{TITLE}/shared.nup',3*B)
        self.write(f'sources/{TITLE}/orphan.nup',B)
        self.write(f'cache/{TITLE}/build/extract.img',25*B)
        release=self.write(f'games/{TITLE}/releases/v1/game.img',15*B)
        self.write(f'games/{TITLE}/nextendo-shared/pso_user/shader',2*B)
        (self.root/f'games/{TITLE}/current').symlink_to(release.parent,target_is_directory=True)
        game=dict(id=TITLE,packages=[dict(path=str(source.relative_to(self.root)))]*3)
        self.assertEqual(storage.describe(self.c,game),dict(managedSources=4*B,buildCache=25*B,gameFiles=17*B,total=46*B))
    @unittest.skipUnless(sys.platform=='darwin','APFS clones')
    def test_clone_of_runtime_file_in_cache_counts_once(self):
        import ctypes,os
        release=self.write(f'games/{TITLE}/releases/v1/romfs.img',40*B)
        obj=self.root/f'cache/{TITLE}/.compact/objects/x.raw';obj.parent.mkdir(parents=True)
        if ctypes.CDLL(None).clonefile(os.fsencode(release),os.fsencode(obj),0)!=0: self.skipTest('no clonefile here')
        values=storage.describe(self.c,dict(id=TITLE,packages=[]))
        self.assertEqual((values['gameFiles'],values['buildCache']),(40*B,0))
    def test_missing_files_and_parent_links_are_not_counted(self):
        outside=self.write('outside/file',100)
        (self.root/'linked').symlink_to(outside.parent,target_is_directory=True)
        self.assertEqual(storage.file_bytes(self.c,[self.root/'missing',self.root/'linked/file']),0)
        self.assertIsNone(storage.file_bytes(self.c,[self.root/'../elsewhere']))
    def test_dump_sizes_and_unsafe_game_id(self):
        self.write(f'sources/{TITLE}/base.dump/romfs/data',81)
        p=dict(path=f'sources/{TITLE}/base.dump',sourceKind='dump')
        storage.package_contents(self.c,dict(packages=[p]))
        self.assertEqual(p['contentSize'],81)
        self.assertEqual(p['contentSizeKind'],'expanded')
        self.assertEqual(storage.describe(self.c,dict(id='../outside',packages=[])),{})
