"""The OTA marker "booted" means the update was already tried, so roll it back.

75fa1ee used that word for the second boot. Reading it as success skips
the rollback. ARMED is the value check_ota writes. TRIED is the value
check_ota_state writes after that first boot.
"""

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
boot = importlib.import_module("boot")


class OtaBootStateTest(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self._cwd = os.getcwd()
        os.chdir(self.tmp)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmpdir.cleanup()

    def test_tried_marker_restores_the_previous_files(self):
        (self.tmp / "main.py").write_bytes(b"update")
        (self.tmp / "main.py.bak").write_bytes(b"previous")
        (self.tmp / boot.PENDING_FILE).write_text(boot.TRIED)

        boot.check_ota_state()

        self.assertEqual((self.tmp / "main.py").read_bytes(), b"previous")
        self.assertFalse((self.tmp / boot.PENDING_FILE).exists())

    def test_armed_marker_keeps_the_update_and_marks_it_tried(self):
        (self.tmp / "main.py").write_bytes(b"update")
        (self.tmp / "main.py.bak").write_bytes(b"previous")
        (self.tmp / boot.PENDING_FILE).write_text(boot.ARMED)

        boot.check_ota_state()

        self.assertEqual((self.tmp / "main.py").read_bytes(), b"update")
        self.assertEqual((self.tmp / boot.PENDING_FILE).read_text(), boot.TRIED)

    def test_client_arms_the_marker_boot_expects(self):
        client = (ROOT / "src" / "pikvm_client.py").read_text()
        self.assertIn('f.write("%s")' % boot.ARMED, client)
        self.assertNotEqual(boot.ARMED, boot.TRIED)


if __name__ == "__main__":
    unittest.main()
