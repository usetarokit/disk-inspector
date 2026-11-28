"""Removing unused ComfyUI models: only files still unused on a second look are recycled."""

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import comfyclean


class RecycleUnusedTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='comfyclean_')).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.models = self.root / 'models' / 'loras'
        self.flows = self.root / 'user'
        self.models.mkdir(parents=True)
        self.flows.mkdir()
        self.old = self.model('old.safetensors')
        self.other = self.model('other.safetensors')
        self.workflow('base.json', 'something-else.safetensors')
        self.recycled = []
        patcher = patch.object(comfyclean.windows, 'recycle', side_effect=self.fake_recycle)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_recycle(self, path, hwnd):
        self.recycled.append(Path(path).name)
        os.remove(path)

    def model(self, name):
        path = self.models / name
        path.write_bytes(b'weights')
        return {'path': str(path), 'size': 7}

    def workflow(self, name, model):
        graph = {'nodes': [{'widgets_values': [model]}]}
        (self.flows / name).write_text(json.dumps(graph), encoding='utf-8')

    def run_cleanup(self, rows, accepted_issues=0, workflow_roots=None):
        return comfyclean.recycle_unused(
            rows, [str(self.root / 'models')], workflow_roots or [str(self.flows)], 0, threading.Event(),
            accepted_issues, Mock(), Mock())

    def test_recycles_only_the_rows_asked_for(self):
        removed, errors = self.run_cleanup([self.old])
        self.assertEqual((removed, errors, self.recycled), ([self.old], [], ['old.safetensors']))
        self.assertTrue(Path(self.other['path']).exists())

    def test_keeps_a_model_a_new_workflow_now_uses(self):
        self.workflow('new.json', 'old.safetensors')
        removed, errors = self.run_cleanup([self.old, self.other])
        self.assertEqual(removed, [self.other])
        self.assertEqual(len(errors), 1)
        self.assertTrue(Path(self.old['path']).exists())

    def test_keeps_a_file_that_changed_size(self):
        Path(self.old['path']).write_bytes(b'downloaded again')
        removed, errors = self.run_cleanup([self.old])
        self.assertEqual((removed, len(errors), self.recycled), ([], 1, []))

    def test_keeps_a_hard_linked_file(self):
        os.link(self.old['path'], self.root / 'shared.bin')
        removed, errors = self.run_cleanup([self.old])
        self.assertEqual((removed, len(errors), self.recycled), ([], 1, []))

    def test_removes_nothing_when_a_workflow_folder_is_gone(self):
        with self.assertRaises(OSError):
            self.run_cleanup([self.old], workflow_roots=[str(self.flows), str(self.root / 'unplugged')])
        self.assertEqual(self.recycled, [])

    def test_removes_nothing_when_a_new_workflow_cannot_be_read(self):
        (self.flows / 'broken.json').write_text('{not json', encoding='utf-8')
        with self.assertRaises(OSError):
            self.run_cleanup([self.old])
        self.assertEqual(self.recycled, [])

    def test_without_workflow_evidence_nothing_is_unused(self):
        (self.flows / 'base.json').unlink()
        removed, errors = self.run_cleanup([self.old])
        self.assertEqual((removed, len(errors), self.recycled), ([], 1, []))


if __name__ == '__main__':
    unittest.main()
