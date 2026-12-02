"""A storage-only upgrade must preserve caches without hiding real producer edits."""
import ast
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'Worker'))
from core import read
import incremental

class MaintenanceRecipeTests(unittest.TestCase):
    def test_exact_reviewed_recipe_and_pipeline_keep_build45_identity(self):
        record=read(ROOT/'Worker/maintenance_recipe_compatibility.json')
        version=f'{sys.version_info.major}.{sys.version_info.minor}'
        if version not in record:self.skipTest('No compatibility mapping for this Python minor version')
        for kind,value in record[version].items():
            with self.subTest(kind=kind):self.assertEqual(incremental.worker_recipe(kind),value['producer'])
        for target,value in record['pipelines'].items():
            with self.subTest(target=target):self.assertEqual(incremental.pipeline_version(target),value['producer'])
    def test_a_real_producer_edit_invalidates_its_recipe_and_pipeline(self):
        record=read(ROOT/'Worker/maintenance_recipe_compatibility.json')
        version=f'{sys.version_info.major}.{sys.version_info.minor}'
        if version not in record:self.skipTest('No compatibility mapping for this Python minor version')
        with tempfile.TemporaryDirectory() as directory:
            worker=Path(directory)/'Worker'
            shutil.copytree(ROOT/'Worker',worker,ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
            path=worker/'build.py';text=path.read_text()
            node=next(n for n in ast.parse(text).body if isinstance(n,ast.FunctionDef) and n.name=='compile_host')
            original=ast.get_source_segment(text,node);changed=original.replace("'--strict'","'--strict-real-change'")
            self.assertNotEqual(changed,original);path.write_text(text.replace(original,changed,1))
            with patch.object(incremental,'WORKER',worker):
                self.assertNotEqual(incremental.worker_recipe('host'),record[version]['host']['producer'])
                self.assertEqual(incremental.worker_recipe('unpack'),record[version]['unpack']['producer'])
                self.assertNotEqual(incremental.pipeline_version(),record['pipelines']['macos']['producer'])
