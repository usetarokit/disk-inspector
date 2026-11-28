import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import devpages
import projects
from i18n import t


def node_project(folder):
    (folder / 'node_modules' / 'dep').mkdir(parents=True)
    (folder / 'node_modules' / 'dep' / 'index.js').write_text('x', encoding='utf-8')
    (folder / 'package.json').write_text('{}', encoding='utf-8')


class ProjectSearchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def search(self):
        found = []
        projects.find(str(self.root), threading.Event(), found.append, lambda _: None)
        return sorted(Path(item.path).relative_to(self.root).as_posix() for item in found)

    def test_package_manager_stores_are_not_projects(self):
        node_project(self.root / 'web-app')
        # bun, npm and pnpm keep whole packages, package.json and node_modules included, in their own stores.
        for store in ('.bun/install/cache/protobufjs@6.8.8@@@1/cli', '.npm/_cacache/pkg', '.pnpm-store/v3/pkg'):
            node_project(self.root / store)
        self.assertEqual(self.search(), ['web-app/node_modules'])

    def test_a_folder_removed_since_the_search_says_so(self):
        errors = []
        self.assertFalse(projects.delete(str(self.root / 'gone' / 'node_modules'), errors))
        self.assertEqual(errors, [t('projects.err_gone', path=str(self.root / 'gone' / 'node_modules'))])

    def test_a_folder_that_is_no_longer_an_artifact_is_kept(self):
        node_project(self.root / 'app')
        (self.root / 'app' / 'package.json').unlink()
        errors = []
        self.assertFalse(projects.delete(str(self.root / 'app' / 'node_modules'), errors))
        self.assertTrue((self.root / 'app' / 'node_modules').is_dir())
        self.assertEqual(errors, [t('projects.err_not_artifact', path=str(self.root / 'app' / 'node_modules'))])


class CleanupTimingTests(unittest.TestCase):
    def test_the_summary_says_how_long_the_cleanup_took(self):
        report = devpages.CleanupReport('projects', ['a'])
        with patch.object(devpages.time, 'monotonic', side_effect=[100.0, 165.0]), \
                patch.object(devpages.CleanupReport, 'free_space', return_value={}):
            report.begin_space([])
            report.finish_space()
        self.assertEqual(report.elapsed, 65.0)
        self.assertIn(t('cleanup.took', elapsed='1:05'), report.space_summary())

    def test_a_report_that_never_started_claims_no_time(self):
        self.assertNotIn(t('cleanup.took', elapsed='0:00'), devpages.CleanupReport('quick', []).space_summary())


if __name__ == '__main__':
    unittest.main()
