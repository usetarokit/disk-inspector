import unittest
from types import SimpleNamespace
from unittest.mock import patch

import devpages
from i18n import t


class CleanupBlockedTests(unittest.TestCase):
    def page(self, job=None, cleanup_active=False):
        page = devpages.Page.__new__(devpages.Page)
        page.app = SimpleNamespace(job=job, cleanup_active=cleanup_active)
        page.root = None
        page.worker = None
        return page

    def test_a_running_scan_is_explained_instead_of_ignored(self):
        with patch.object(devpages.messagebox, 'showinfo') as shown:
            self.assertTrue(self.page(job='scan').cleanup_blocked())
        self.assertEqual(shown.call_args.args[1], t('cleanup.busy_scan'))

    def test_other_cleanups_and_tasks_are_explained(self):
        for page, key in ((self.page(job='scan', cleanup_active=True), 'cleanup.busy_cleanup'),
                          (self.page(job='compare'), 'cleanup.busy_other')):
            with patch.object(devpages.messagebox, 'showinfo') as shown:
                self.assertTrue(page.cleanup_blocked())
            self.assertEqual(shown.call_args.args[1], t(key))

    def test_nothing_running_lets_the_cleanup_go_ahead_silently(self):
        with patch.object(devpages.messagebox, 'showinfo') as shown:
            self.assertFalse(self.page().cleanup_blocked())
        shown.assert_not_called()


if __name__ == '__main__':
    unittest.main()
