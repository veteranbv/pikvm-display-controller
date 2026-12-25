"""Rollback images belong to the unconfirmed update only.

75fa1ee left every .bak file in place after mark_healthy. The next failed
update restored those older images, including files the new update did not
replace.
"""

import hashlib
import importlib
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def _install_stubs():
    import binascii

    if "ubinascii" not in sys.modules:
        raw = types.ModuleType("ubinascii")
        raw.hexlify = binascii.hexlify
        raw.b2a_base64 = binascii.b2a_base64
        sys.modules["ubinascii"] = raw

    machine = sys.modules.get("machine")
    if machine is None:
        machine = types.ModuleType("machine")
        sys.modules["machine"] = machine
    machine.reset = lambda: None
    machine.WDT = lambda timeout=8000: None

    network = sys.modules.get("network")
    if network is None:
        network = types.ModuleType("network")
        sys.modules["network"] = network
    network.STA_IF = 1

    class _WLAN:
        def __init__(self, _mode):
            pass

        def isconnected(self):
            return True

    network.WLAN = _WLAN
    network.hostname = lambda _name: None

    if "ntptime" not in sys.modules:
        sys.modules["ntptime"] = types.ModuleType("ntptime")

    import time

    if not hasattr(time, "sleep_ms"):
        time.sleep_ms = lambda _ms: None


_install_stubs()
boot = importlib.import_module("boot")
pikvm_client = importlib.import_module("pikvm_client")


class _Config:
    WIFI_SSID = "lab"
    WIFI_PASSWORD = "secret"
    PIKVM_HOST = "pikvm.local"
    PIKVM_USER = "admin"
    PIKVM_PASS = "secret"
    PUBLIC_TLS_VERIFY = False
    OTA_MANIFEST_URL = "http://example.test/manifest.json"


class _FakeSocket:
    def __init__(self, routes):
        self._routes = routes
        self._buf = b""
        self.closed = False

    def setblocking(self, _flag):
        return None

    def connect(self, _addr):
        return None

    def write(self, data):
        if self._buf:
            return len(data)
        line = data.split(b"\r\n", 1)[0].decode()
        path = line.split(" ")[1]
        self._buf = self._routes[path]
        return len(data)

    def read(self, size):
        if not self._buf:
            return b""
        chunk = self._buf[:size]
        self._buf = self._buf[size:]
        return chunk

    def close(self):
        self.closed = True


class OtaRollbackTest(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self._cwd = os.getcwd()
        os.chdir(self.tmp)
        self._socket = pikvm_client.socket.socket
        self._getaddrinfo = pikvm_client.socket.getaddrinfo

    def tearDown(self):
        pikvm_client.socket.socket = self._socket
        pikvm_client.socket.getaddrinfo = self._getaddrinfo
        os.chdir(self._cwd)
        self._tmpdir.cleanup()

    def _route_manifest(self, new_main):
        digest = hashlib.sha256(new_main).hexdigest()
        body = json.dumps(
            {
                "version": "3.0.0",
                "files": {
                    "main.py": {
                        "url": "http://example.test/files/main.py",
                        "sha256": digest,
                    }
                },
            }
        ).encode()
        routes = {
            "/manifest.json": b"HTTP/1.0 200 OK\r\n\r\n" + body,
            "/files/main.py": b"HTTP/1.0 200 OK\r\n\r\n" + new_main,
        }

        def _socket():
            return _FakeSocket(routes)

        pikvm_client.socket.socket = _socket
        pikvm_client.socket.getaddrinfo = lambda host, port: [
            (0, 0, 0, 0, (host, port))
        ]

    def test_failed_update_does_not_restore_older_images(self):
        new_main = b"v3-main"
        (self.tmp / "main.py").write_bytes(b"v2-main")
        (self.tmp / "main.py.bak").write_bytes(b"v1-main")
        (self.tmp / "pikvm_client.py").write_bytes(b"v2-client")
        (self.tmp / "pikvm_client.py.bak").write_bytes(b"v1-client")
        self._route_manifest(new_main)

        real_rename = os.rename

        def _rename(src, dst):
            base_src = os.path.basename(src)
            base_dst = os.path.basename(dst)
            if base_src == "main.py" or base_dst == "main.py":
                marker = ""
                pending = self.tmp / ".ota_pending"
                if pending.exists():
                    marker = pending.read_text()
                if marker != "applying":
                    raise AssertionError(
                        "moved %s -> %s while .ota_pending was %r. "
                        "Write .ota_pending as 'applying' before replacing a live file. "
                        "boot.py rolls back any interrupted applying state."
                        % (base_src, base_dst, marker)
                    )
            return real_rename(src, dst)

        os.rename = _rename
        try:
            client = pikvm_client.PiKVMClient(_Config(), "2.0.0")
            client.ensure_wifi = lambda: True
            applied = client.check_ota()
        finally:
            os.rename = real_rename

        self.assertTrue(applied)
        self.assertEqual((self.tmp / "main.py").read_bytes(), new_main)
        self.assertEqual((self.tmp / ".ota_pending").read_text(), "new")

        boot.check_ota_state()
        boot.check_ota_state()

        self.assertEqual(
            (self.tmp / "main.py").read_bytes(),
            b"v2-main",
            "the failed update should restore the main.py it replaced",
        )
        self.assertEqual(
            (self.tmp / "pikvm_client.py").read_bytes(),
            b"v2-client",
            "rollback restored a stale pikvm_client.py.bak from an older update. "
            "Delete .bak files for allowlisted files this update does not replace, "
            "and delete them again in mark_healthy. "
            "75fa1ee left every .bak in place after a healthy boot.",
        )

    def test_a_failed_swap_restarts_the_board_and_rolls_back(self):
        """main.py catches errors and polls on. A good poll would then confirm half an update."""

        class Restart(BaseException):
            pass

        (self.tmp / "main.py").write_bytes(b"v2-main")
        self._route_manifest(b"v3-main")
        real_rename = os.rename

        def rename(src, dst):
            if dst == "main.py":
                raise OSError(28, "no space left")
            return real_rename(src, dst)

        client = pikvm_client.PiKVMClient(_Config(), "2.0.0")
        client.ensure_wifi = lambda: True
        with mock.patch.object(pikvm_client.machine, "reset", side_effect=Restart):
            with mock.patch.object(os, "rename", rename), self.assertRaises(Restart):
                client.check_ota()

        boot.check_ota_state()
        self.assertEqual((self.tmp / "main.py").read_bytes(), b"v2-main")
        self.assertFalse((self.tmp / ".ota_pending").exists())

    def test_mark_healthy_drops_rollback_images(self):
        (self.tmp / "main.py").write_bytes(b"v2-main")
        (self.tmp / "main.py.bak").write_bytes(b"v1-main")
        (self.tmp / "pikvm_client.py.bak").write_bytes(b"v1-client")
        (self.tmp / ".ota_pending").write_text("booted")

        pikvm_client.PiKVMClient.mark_healthy()
        (self.tmp / ".ota_pending").write_text("booted")
        boot.check_ota_state()

        self.assertEqual(
            (self.tmp / "main.py").read_bytes(),
            b"v2-main",
            "mark_healthy left main.py.bak, so a later rollback undid a confirmed boot. "
            "Delete allowlisted .bak files in mark_healthy after removing .ota_pending.",
        )
        self.assertFalse((self.tmp / "pikvm_client.py.bak").exists())


    def test_power_cut_during_applying_rolls_back_and_cleans_new_files(self):
        (self.tmp / "main.py").write_bytes(b"v2-main")
        (self.tmp / "main.py.bak").write_bytes(b"v1-main")
        (self.tmp / "pikvm_client.py").write_bytes(b"v1-client")
        (self.tmp / "pikvm_client.py.new").write_bytes(b"v2-client")
        (self.tmp / ".ota_pending").write_text("applying")

        boot.check_ota_state()

        self.assertEqual((self.tmp / "main.py").read_bytes(), b"v1-main")
        self.assertEqual((self.tmp / "pikvm_client.py").read_bytes(), b"v1-client")
        self.assertFalse((self.tmp / "pikvm_client.py.new").exists())
        self.assertFalse((self.tmp / "main.py.bak").exists())
        self.assertFalse((self.tmp / ".ota_pending").exists())


if __name__ == "__main__":
    unittest.main()
