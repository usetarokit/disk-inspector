import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import aimodels
import app
import cleaners
import devpages


@unittest.skipUnless(os.name == 'nt', 'Windows cleanup handles')
class QuickCleanupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'cache'
        self.root.mkdir()
        self.target = cleaners.Target('test', 'windows', (str(self.root),), cleaners.SAFE)
        self.cancel = threading.Event()

    def test_execution_uses_only_unchanged_files_from_preview(self):
        approved = self.root / 'subfolder' / 'approved.txt'
        approved.parent.mkdir()
        approved.write_bytes(b'cache')
        changed = self.root / 'changed.txt'
        changed.write_bytes(b'original')
        plan = cleaners.prepare(self.target, self.cancel)
        self.assertEqual(plan.files, 2)

        changed.write_bytes(b'updated since preview')
        later = self.root / 'new-folder' / 'keep.txt'
        later.parent.mkdir()
        later.write_bytes(b'new cache')
        with patch.object(cleaners, 'resolve', side_effect=AssertionError('re-resolved confirmed scope')):
            size, count, errors = cleaners.clean(plan, self.cancel, Mock())

        self.assertEqual((size, count, len(errors)), (5, 1, 1))
        self.assertFalse(approved.exists())
        self.assertTrue(self.root.is_dir())
        self.assertEqual(changed.read_bytes(), b'updated since preview')
        self.assertEqual(later.read_bytes(), b'new cache')

    def test_cancelled_plan_leaves_cache_untouched(self):
        approved = self.root / 'approved.txt'
        approved.write_bytes(b'cache')
        plan = cleaners.prepare(self.target, self.cancel)
        self.cancel.set()
        self.assertEqual(cleaners.clean(plan, self.cancel, Mock()), (0, 0, []))
        self.assertTrue(approved.is_file())

    def test_replaced_cache_root_is_left_untouched(self):
        approved = self.root / 'approved.txt'
        approved.write_bytes(b'cache')
        plan = cleaners.prepare(self.target, self.cancel)
        previous = self.root.with_name('previous-cache')
        self.root.rename(previous)
        self.root.mkdir()
        approved.write_bytes(b'replacement')

        size, count, errors = cleaners.clean(plan, self.cancel, Mock())
        self.assertEqual((size, count, len(errors)), (0, 0, 1))
        self.assertEqual(approved.read_bytes(), b'replacement')
        self.assertEqual((previous / approved.name).read_bytes(), b'cache')

    def test_cleanup_rejects_reparse_metadata(self):
        metadata = SimpleNamespace(st_mode=stat.S_IFDIR, st_ino=1, st_file_attributes=cleaners.REPARSE)
        with self.assertRaises(OSError):
            cleaners.cleanup_identity(self.root, metadata)


@unittest.skipUnless(os.name == 'nt', 'Windows model removal handles')
class ModelDuplicateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cancel = threading.Event()

    def inventory(self):
        for directory, content in (('a', b'a'), ('b', b'a'), ('c', b'b')):
            folder = self.root / directory
            folder.mkdir()
            (folder / 'model.safetensors').write_bytes(content * aimodels.MIN_FILE)
        models = []
        with patch.multiple(aimodels, huggingface=Mock(), ollama=Mock(), lmstudio=Mock(), torch_hub=Mock()):
            aimodels.find([], self.cancel, models.append, Mock(), image_roots=[self.root])
        return sorted(models, key=lambda model: model.path)

    def test_only_identical_contents_are_marked_duplicate(self):
        a, b, c = self.inventory()
        self.assertEqual(a.digest, b.digest)
        self.assertNotEqual(a.digest, c.digest)
        self.assertEqual(sum(bool(model.duplicate_of) for model in (a, b)), 1)
        self.assertFalse(c.duplicate_of)

    def test_removal_requires_an_unselected_verifiable_survivor(self):
        a, b, c = self.inventory()
        group = max(aimodels.duplicate_groups((a, b, c)).values(), key=len)
        selected = {os.path.normcase(b.path)}
        with aimodels.verified_removal(b, group, selected, self.cancel):
            pass
        with self.assertRaises(OSError), aimodels.verified_removal(
                b, group, {os.path.normcase(a.path), *selected}, self.cancel):
            self.fail('Removing every verified copy must be refused')

        Path(a.path).write_bytes(b'x' * aimodels.MIN_FILE)
        with self.assertRaises(OSError), aimodels.verified_removal(b, group, selected, self.cancel):
            self.fail('A changed copy cannot serve as the survivor')


class CloseDuringCleanupTests(unittest.TestCase):
    def setUp(self):
        self.window = app.App.__new__(app.App)
        self.page = SimpleNamespace(busy=True, cleanup_running=True, cancel=threading.Event(), status=Mock())
        self.window.pages = {'quick': self.page}
        self.window.worker = None
        self.window.job = None
        self.window.cancel = threading.Event()
        self.window.closing = False
        self.window.close_prompt = False
        self.window.root = Mock()
        self.window.status = Mock()
        self.window.events = Mock()
        self.window.events.get_nowait.side_effect = app.queue.Empty
        self.window.destroy = Mock()

    def test_wait_finishes_cleanup_before_destroying_window(self):
        with patch.object(app.messagebox, 'askyesnocancel', return_value=True):
            self.window.close()
        self.assertTrue(self.window.closing)
        self.assertFalse(self.page.cancel.is_set())
        self.window.poll()
        self.window.destroy.assert_not_called()
        self.page.busy = False
        self.window.poll()
        self.window.destroy.assert_called_once()

    def test_stop_signals_cleanup_and_keeps_window_until_worker_finishes(self):
        with patch.object(app.messagebox, 'askyesnocancel', return_value=False):
            self.window.close()
        self.assertTrue(self.page.cancel.is_set())
        self.window.poll()
        self.window.destroy.assert_not_called()

    def test_cancel_keeps_the_window_open(self):
        with patch.object(app.messagebox, 'askyesnocancel', return_value=None):
            self.window.close()
        self.assertFalse(self.window.closing)
        self.assertFalse(self.page.cancel.is_set())

    def test_saved_report_lists_completed_skipped_and_unstarted_targets(self):
        report = devpages.CleanupReport('quick', ['first', 'second', 'third'])
        report.start(0)
        report.finish(0, 10, ())
        report.start(1)
        report.finish(1, 0, ('unavailable',))
        with patch.object(devpages, 'save_cache', return_value=True) as save:
            self.assertTrue(report.save())
        name, data = save.call_args.args
        self.assertEqual(name, 'last-cleanup')
        self.assertEqual([item['status'] for item in data['items']], ['completed', 'skipped', 'not_started'])

    def test_free_space_reports_observed_change_per_volume(self):
        report = devpages.CleanupReport('ai', ['some-model'])
        with patch.object(devpages.windows, 'volume_root', side_effect=['C:\\', 'D:\\', 'C:\\']), \
                patch.object(report, 'free_space', side_effect=[{'C:\\': 4000, 'D:\\': 8000},
                                                              {'C:\\': 8000, 'D:\\': 6000}]) as free:
            report.begin_space(['first', 'second', 'third'])
            report.finish_space()
        self.assertEqual(free.call_args_list[0].args[0], {'C:\\', 'D:\\'})
        self.assertEqual(report.space_delta, {'C:\\': 4000, 'D:\\': -2000})
        self.assertIn('+3.9 KB', report.space_summary())
        self.assertIn('−2.0 KB', report.space_summary())

    def test_discovery_does_not_select_stale_project_artifacts(self):
        page = devpages.ProjectArtifacts.__new__(devpages.ProjectArtifacts)
        page.checked = set()
        page.found = {}
        page.tree = Mock()
        page.render = Mock()
        page.update_summary = Mock()
        stale = SimpleNamespace(path='project', idle_days=365, size=10)
        page.handle('found', stale)
        self.assertEqual(list(page.found.values()), [stale])
        self.assertFalse(page.checked)
