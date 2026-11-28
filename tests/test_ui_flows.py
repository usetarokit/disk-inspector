import os
import subprocess
import sys
import unittest
from pathlib import Path

ROBOT = Path(__file__).resolve().parents[1] / 'tools' / 'ui_robot.py'


@unittest.skipIf(os.environ.get('SKIP_UI_TESTS'), 'SKIP_UI_TESTS is set')
@unittest.skipUnless(os.name == 'nt', 'the app is Windows-only')
class UiFlowTests(unittest.TestCase):
    def test_clicking_through_the_app_in_a_sandbox(self):
        """Runs tools/ui_robot.py in its own process, so its sandboxed data folder cannot leak into other tests."""
        result = subprocess.run([sys.executable, '-u', str(ROBOT)], capture_output=True, text=True,
                                encoding='utf-8', errors='replace', timeout=600)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr[-4000:])


if __name__ == '__main__':
    unittest.main()
