import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import app
import engine


class ScanStateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.previous = self.make_index('scan-prior.sqlite')
        self.pending = self.make_index('scan-next.sqlite')
        self.original = {'database': self.previous.name, 'count': 3, 'total': 30, 'skipped': 0, 'date': 1}
        app.write_scan_metadata(self.directory, self.original)
        state = app.App.__new__(app.App)
        state.index_directory = self.directory
        state.database = self.previous
        state.db = engine.connect(self.previous)
        self.addCleanup(lambda: state.db.close())
        state.session_scan = None
        state.pending_scope = ('custom', str(self.directory))
        state.scan_started = time.monotonic()
        state.scan_fast, state.scan_previous = True, None
        state.mode, state.root, state.status = 'all', Mock(), Mock()
        state.schedule_auto_baseline = Mock()
        self.state = state

    def make_index(self, name):
        path = self.directory / name
        connection = sqlite3.connect(path)
        connection.executescript(engine.SCHEMA)
        connection.close()
        return path

    def test_cancel_without_preview_keeps_complete_index(self):
        with patch.object(app.messagebox, 'askyesno', return_value=False):
            self.state.finish_scan(self.pending, (1, 10, 0, True, 'scope', {}))
        self.assertEqual(self.state.database, self.previous)
        self.assertEqual(app.read_scan_metadata(self.directory), self.original)
        self.state.schedule_auto_baseline.assert_not_called()

    def test_preview_is_session_only(self):
        with patch.object(app.messagebox, 'askyesno', return_value=True):
            self.state.finish_scan(self.pending, (1, 10, 0, True, 'scope', {}))
        self.assertEqual(self.state.session_scan, self.pending)
        self.assertTrue(self.previous.is_file())
        self.assertEqual(app.read_scan_metadata(self.directory), self.original)
        self.state.schedule_auto_baseline.assert_not_called()

    def test_failed_publish_keeps_old_index_and_pointer(self):
        with patch.object(app.os, 'replace', side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.state.finish_scan(self.pending, (4, 40, 0, False, 'scope', {}))
        self.assertEqual(self.state.database, self.previous)
        self.assertTrue(self.previous.is_file())
        self.assertEqual(app.read_scan_metadata(self.directory), self.original)

    def test_full_scan_publishes_pointer_and_retires_old_index(self):
        self.state.finish_scan(self.pending, (4, 40, 0, False, 'scope', {}))
        self.assertEqual(self.state.database, self.pending)
        self.assertEqual(app.read_scan_metadata(self.directory)['database'], self.pending.name)
        self.assertFalse(self.previous.exists())
        self.state.schedule_auto_baseline.assert_called_once()

    def test_full_scan_records_how_long_it_took_for_the_next_one(self):
        self.state.scan_started = time.monotonic() - 65
        self.state.finish_scan(self.pending, (4, 40, 0, False, 'C:\\', {}))
        meta = app.read_scan_metadata(self.directory)
        self.assertAlmostEqual(meta['elapsed'], 65, delta=2)
        self.assertEqual(app.previous_scan_seconds(meta, 'C:\\', True), meta['elapsed'])
        # Another scope or method, a stopped scan, or a scan saved before timings existed: nothing to compare.
        self.assertIsNone(app.previous_scan_seconds(meta, 'D:\\', True))
        self.assertIsNone(app.previous_scan_seconds(meta, 'C:\\', False))
        self.assertIsNone(app.previous_scan_seconds(dict(meta, partial=True), 'C:\\', True))
        self.assertIsNone(app.previous_scan_seconds(self.original, 'C:\\', True))

    def test_clock_reads_minutes_and_hours(self):
        self.assertEqual([app.clock(s) for s in (0, 5, 65, 3725)], ['0:00', '0:05', '1:05', '1:02:05'])

    def test_session_only_mode_does_not_persist_metadata_or_baseline(self):
        self.state.keep_scan_db = Mock(get=lambda: False)
        self.state.finish_scan(self.pending, (4, 40, 0, False, 'scope', {}))
        self.assertEqual(self.state.database, self.pending)
        self.assertEqual(self.state.session_scan, self.pending)
        self.assertEqual(app.read_scan_metadata(self.directory), self.original)
        self.state.schedule_auto_baseline.assert_not_called()

    def test_scan_storage_stats_and_purge_preserves_settings_and_caches(self):
        self.state.db.close()
        bdir = self.directory / 'baselines'
        tdir = self.directory / 'trends'
        bdir.mkdir()
        tdir.mkdir()
        (self.directory / 'scan-prior.sqlite.seal').write_bytes(b'seal')
        (self.directory / 'mft-C-v2.sqlite').write_bytes(b'mft12345')
        (bdir / 'base1.sqlite').write_bytes(b'baseline1')
        (self.directory / 'settings.json').write_text('{"language":"zh-tw"}', encoding='utf-8')
        (self.directory / 'quick.json').write_text('{}', encoding='utf-8')
        (self.directory / 'model-audit.sqlite').write_bytes(b'mod')
        (tdir / 'scope-1.json').write_text('{}', encoding='utf-8')

        stats = app.scan_storage_stats(self.directory)
        self.assertGreater(stats['scan_bytes'], 0)
        self.assertEqual(stats['baseline_bytes'], 9)
        self.assertEqual(stats['baseline_files'], 1)
        self.assertEqual(stats['total_bytes'], stats['scan_bytes'] + stats['baseline_bytes'])

        deleted, freed = app.purge_scan_databases(self.directory)
        self.assertEqual(deleted, stats['total_files'])
        self.assertEqual(freed, stats['total_bytes'])
        self.assertEqual(app.scan_storage_stats(self.directory)['total_files'], 0)
        self.assertFalse((self.directory / 'last-scan.json').exists())
        self.assertFalse((self.directory / 'mft-C-v2.sqlite').exists())
        self.assertFalse((bdir / 'base1.sqlite').exists())
        self.assertTrue((self.directory / 'settings.json').is_file())
        self.assertTrue((self.directory / 'quick.json').is_file())
        self.assertTrue((self.directory / 'model-audit.sqlite').is_file())
        self.assertTrue((tdir / 'scope-1.json').is_file())


@unittest.skipUnless(os.name == 'nt', 'Windows path normalization')
class ShaderMigrationTests(unittest.TestCase):
    def test_v3_and_v4_match_case_even_when_cache_is_absent(self):
        with tempfile.TemporaryDirectory() as temp:
            profile = Path(temp) / 'Profile'
            cache = profile / 'd3dscache'
            self.assertFalse(cache.exists())
            for old_version in (3, 4):
                with self.subTest(old_version=old_version):
                    path = Path(temp) / f'version-{old_version}.sqlite'
                    with closing(sqlite3.connect(path)) as db:
                        db.executescript(engine.LEGACY_SCHEMA)
                        db.execute(f'PRAGMA user_version = {old_version}')
                        for folder in (cache, cache.with_name('d3dscache-other')):
                            db.execute('''INSERT INTO files(path, folder, name, ext, kind, advice, size, mtime)
                                          VALUES (?,?,?,?,?,?,?,?)''',
                                       (str(folder / 'a.bin'), str(folder), 'a.bin', '.bin', 'other', 'red', 4, 0))
                        db.execute("INSERT INTO plan VALUES (1, 1, 4, 'deletable', NULL)")
                        db.commit()
                        with patch.dict(os.environ, {'LOCALAPPDATA': str(profile)}):
                            cancel = Mock(side_effect=[False, False, True])
                            self.assertEqual(engine.upgrade_game_classification(path, cancel=cancel), 0)
                            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], old_version)
                            self.assertEqual(db.execute('SELECT count(*) FROM plan').fetchone()[0], 1)
                            self.assertEqual(engine.upgrade_game_classification(path), 1)
                            self.assertEqual(engine.upgrade_game_classification(path), 0)
                        self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], engine.SCHEMA_VERSION)
                        self.assertEqual(db.execute('SELECT kind, advice FROM files ORDER BY id').fetchall(),
                                         [('cache', 'amber'), ('other', 'red')])
                        self.assertEqual(db.execute('SELECT count(*) FROM plan').fetchone()[0], 0)
