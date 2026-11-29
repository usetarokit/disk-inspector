import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import cleaners
import dashboard_data
import devpages
import engine

GB = 1024 ** 3


def drive(root, ratio):
    return {'root': root, 'total': 100 * GB, 'free': int((1 - ratio) * 100 * GB), 'ratio': ratio}


class DashboardSummaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)

    def write(self, name, data, partial=False):
        with patch.object(devpages, 'DATA', self.data):
            self.assertTrue(devpages.save_cache(name, data, partial=partial))

    def quick_measures(self, eligible=0):
        return {target.key: {'size': eligible, 'eligible': eligible} for target in cleaners.CATALOG}

    def test_no_saved_results_are_unknown_not_zero(self):
        summary = dashboard_data.summarize(self.data, 30)
        self.assertEqual(set(summary.values()), {None})

    def test_damaged_or_unexpected_files_are_unknown(self):
        for name, content in (('quick', 'not json'), ('projects', '[1, 2]'), ('aimodels', '{"time": 1}'),
                              ('games', '{"time": "x", "data": []}'), ('last-cleanup', '{"time": 1, "data": 5}')):
            (self.data / f'{name}.json').write_text(content, encoding='utf-8')
        self.assertEqual(set(dashboard_data.summarize(self.data, 30).values()), {None})

    def test_caches_emptied_by_a_cleanup_are_unknown(self):
        self.write('quick', {})
        self.write('projects', {})
        self.assertIsNone(dashboard_data.quick_summary(self.data))
        self.assertIsNone(dashboard_data.projects_summary(self.data, 30))

    def test_a_finished_search_with_nothing_found_is_a_real_zero(self):
        self.write('projects', {'items': []})
        self.assertEqual(dashboard_data.projects_summary(self.data, 30)['total'], 0)

    def test_quick_totals_split_by_safety_and_skip_manual_items(self):
        measures = self.quick_measures()
        by_safety = {}
        for target in cleaners.CATALOG:
            by_safety.setdefault(target.safety, target.key)
        measures[by_safety[cleaners.SAFE]] = {'eligible': 3 * GB}
        measures[by_safety[cleaners.COST]] = {'eligible': 5 * GB}
        measures[by_safety[cleaners.INFO]] = {'eligible': 7 * GB}
        self.write('quick', {'measures': measures})
        result = dashboard_data.quick_summary(self.data)
        self.assertEqual((result['safe'], result['cost'], result['partial']), (3 * GB, 5 * GB, False))

    def test_stopped_runs_and_missing_targets_are_marked_partial(self):
        self.write('quick', {'measures': self.quick_measures()}, partial=True)
        self.assertTrue(dashboard_data.quick_summary(self.data)['partial'])
        measures = self.quick_measures()
        measures.popitem()
        self.write('quick', {'measures': measures})
        self.assertTrue(dashboard_data.quick_summary(self.data)['partial'])
        self.write('games', [], partial=True)
        self.assertTrue(dashboard_data.games_summary(self.data)['partial'])
        self.write('games', [])
        self.assertFalse(dashboard_data.games_summary(self.data)['partial'])

    def test_projects_count_only_artifacts_past_the_idle_limit_as_stale(self):
        self.write('projects', {'items': [{'size': 2 * GB, 'idle_days': 30}, {'size': 4 * GB, 'idle_days': 29}]})
        result = dashboard_data.projects_summary(self.data, 30)
        self.assertEqual((result['total'], result['stale'], result['stale_count']), (6 * GB, 2 * GB, 1))

    def test_cleanup_summary_reports_processed_bytes_and_completed_items(self):
        self.write('last-cleanup', {'items': [{'status': 'completed', 'bytes': 5},
                                              {'status': 'incomplete', 'bytes': 2},
                                              {'status': 'not_started', 'bytes': 0}]})
        result = dashboard_data.cleanup_summary(self.data)
        self.assertEqual((result['bytes'], result['completed'], result['total']), (7, 1, 3))

    def test_ai_searches_saved_before_0_3_1_still_count_but_claim_no_duplicates(self):
        old = {'source': 'Hugging Face', 'name': 'a', 'category': 'model', 'size': 3 * GB, 'mtime': 1.0,
               'path': 'C:\\m\\a.gguf', 'remove': 'recycle', 'note': '', 'duplicate_of': 'C:\\x\\a.gguf', 'extra': {}}
        self.write('aimodels', [old, dict(old, path='C:\\n\\a.gguf'), {'bad': 1}])
        result = dashboard_data.ai_summary(self.data)
        self.assertEqual((result['count'], result['total'], result['duplicates']), (2, 6 * GB, 0))

    def test_unreadable_drives_are_left_out(self):
        def usage(root):
            if root == 'E:\\':
                raise OSError('not ready')
            return SimpleNamespace(total=100, used=75, free=25)

        self.assertEqual([(d['root'], d['ratio']) for d in dashboard_data.drive_summary(['C:\\', 'E:\\'], usage)],
                         [('C:\\', 0.75)])


class DashboardSuggestionTests(unittest.TestCase):
    empty = {'quick': None, 'projects': None, 'ai': None, 'games': None}

    def test_nothing_measured_only_suggests_a_scan(self):
        self.assertEqual([code for code, _, _ in dashboard_data.suggestions(self.empty, [], None, None)], ['need_scan'])

    def test_full_drive_comes_first_and_list_is_capped(self):
        summary = {'quick': {'safe': 10}, 'projects': {'stale': 2 * GB, 'stale_count': 1},
                   'ai': {'duplicates': 2 * GB}, 'games': {'by_drive': {'C:\\': 50 * GB}}}
        found = dashboard_data.suggestions(summary, [drive('C:\\', 0.95)], None, None)
        self.assertEqual([code for code, _, _ in found], ['full_drive', 'stale_projects', 'ai_duplicates'])

    def test_small_amounts_are_not_suggested_and_compare_follows_a_scan(self):
        summary = dict(self.empty, quick={'safe': GB - 1})
        found = dashboard_data.suggestions(summary, [drive('C:\\', 0.5)], {'time': 1}, None)
        self.assertEqual([code for code, _, _ in found], ['need_compare'])
        self.assertEqual(dashboard_data.suggestions(summary, [], {'time': 1}, 0), [])


class DashboardTrendTests(unittest.TestCase):
    MB = 1024 ** 2

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def scan(self, captured, folders, root='c:\\\\'):
        """folders: {path: (parent, total size including subfolders)}"""
        connection = engine.connect(self.directory / f'{captured}.sqlite')
        connection.executescript(engine.SCHEMA)
        ordered = [root] + [p for p in folders if p != root]
        ids = {path: idx for idx, path in enumerate(ordered)}
        rows = [(ids[path], path, ids.get(folders[path][0]) if path != root else None, folders[path][1], 0)
                for path in ordered]
        connection.executemany('INSERT INTO folders_raw(id, path, parent_id, size, count) VALUES (?,?,?,?,?)', rows)
        connection.commit()
        engine.save_trend_summary(connection, self.directory, captured)
        connection.close()

    def tree(self, extra):
        return {'c:\\\\': (None, (10 + extra) * self.MB), 'c:\\\\a': ('c:\\\\', (8 + extra) * self.MB),
                'c:\\\\a\\\\b': ('c:\\\\a', (8 + extra) * self.MB),
                'c:\\\\a\\\\b\\\\c': ('c:\\\\a\\\\b', (6 + extra) * self.MB),
                'c:\\\\a\\\\b\\\\c\\\\too-deep': ('c:\\\\a\\\\b\\\\c', (6 + extra) * self.MB)}

    def test_summary_counts_each_byte_once_and_stops_at_the_depth_limit(self):
        self.scan(100, self.tree(0))
        record = json.loads(next(engine.trends_dir(self.directory).glob('*-100.json')).read_text(encoding='utf-8'))
        self.assertEqual(record['total'], 10 * self.MB)
        self.assertEqual(record['folders'], {'c:\\\\': 2 * self.MB, 'c:\\\\a\\\\b': 2 * self.MB,
                                             'c:\\\\a\\\\b\\\\c': 6 * self.MB})

    def test_growth_compares_the_two_latest_scans_of_the_same_scope(self):
        self.scan(100, self.tree(0))
        self.scan(150, {'d:\\\\': (None, 999 * self.MB)}, root='d:\\\\')
        self.scan(200, self.tree(5))
        self.scan(300, self.tree(50))
        files = dashboard_data.trend_files(self.directory, 200)
        self.assertEqual([captured for captured, _ in files], [100, 200])
        result = dashboard_data.trend(files)
        self.assertEqual(result['points'], [(100, 10 * self.MB), (200, 15 * self.MB)])
        self.assertEqual((result['since'], result['growth']), (100, [('c:\\\\a\\\\b\\\\c', 5 * self.MB)]))

    def test_only_the_latest_summaries_are_kept(self):
        for captured in range(1, engine.BASELINE_KEEP + 3):
            self.scan(captured, self.tree(captured))
        self.assertEqual(len(list(engine.trends_dir(self.directory).glob('*.json'))), engine.BASELINE_KEEP)

    def test_no_trend_until_the_current_scan_has_a_summary(self):
        self.scan(100, self.tree(0))
        self.assertEqual(dashboard_data.trend_files(self.directory, 200), [])
        self.assertEqual(dashboard_data.trend_files(self.directory, None), [])


if __name__ == '__main__':
    unittest.main()
