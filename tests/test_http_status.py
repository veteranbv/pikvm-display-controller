"""HTTP success is the status line, and a failed request closes the socket.

a304601 treated any body containing b"200 OK" as a successful POST, and
closed the socket only after a full read in both http_get and http_post.
"""

import hashlib
import importlib
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def _install_stubs():
    import binascii

    if "ubinascii" not in sys.modules:
        raw = types.ModuleType("ubinascii")
        raw.hexlify = binascii.hexlify
        raw.b2a_base64 = binascii.b2a_base64
        sys.modules["ubinascii"] = raw
    for name in ("machine", "network", "ntptime"):
        sys.modules.setdefault(name, types.ModuleType(name))
    network = sys.modules["network"]
    network.STA_IF = 1

    class _WLAN:
        def __init__(self, _mode):
            pass

        def isconnected(self):
            return False

    network.WLAN = _WLAN
    network.hostname = lambda _name: None
    machine = sys.modules["machine"]
    machine.reset = lambda: None
    machine.WDT = lambda timeout=8000: None
    time.ticks_ms = lambda: 0


def require_closed(sock):
    if not sock.closed:
        raise AssertionError(
            "socket leaked. Close it in a finally block. "
            "a304601 closed the socket only after a successful read in http_get and http_post."
        )


def _a304601_read(sock):
    try:
        sock.read(1024)
        sock.close()
        return True
    except Exception:
        return False


class _FakeSocket:
    def __init__(self, payload=b"", fail_read=False, fail_connect=False):
        self._payload = payload
        self._fail_read = fail_read
        self._fail_connect = fail_connect
        self.closed = False

    def setblocking(self, _flag):
        return None

    def connect(self, _addr):
        if self._fail_connect:
            raise OSError("refused")

    def write(self, data):
        return len(data)

    def read(self, size):
        if self._fail_read:
            raise OSError("reset")
        if not self._payload:
            return b""
        chunk = self._payload[:size]
        self._payload = self._payload[size:]
        return chunk

    def close(self):
        self.closed = True


class _Config:
    pass


_install_stubs()
pikvm_client = importlib.import_module("pikvm_client")


class HttpStatusTest(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self._cwd = os.getcwd()
        os.chdir(self.tmp)
        self._socket = pikvm_client.socket.socket
        self._getaddrinfo = pikvm_client.socket.getaddrinfo
        self.client = pikvm_client.PiKVMClient(_Config(), "2.0.0")

    def tearDown(self):
        pikvm_client.socket.socket = self._socket
        pikvm_client.socket.getaddrinfo = self._getaddrinfo
        os.chdir(self._cwd)
        self._tmpdir.cleanup()

    def _use(self, sock):
        pikvm_client.socket.socket = lambda: sock
        pikvm_client.socket.getaddrinfo = lambda host, port: [
            (0, 0, 0, 0, (host, port))
        ]
        return sock

    def test_a304601_read_error_fails_the_close_check(self):
        sock = _FakeSocket(fail_read=True)
        self.assertFalse(_a304601_read(sock))
        with self.assertRaises(AssertionError):
            require_closed(sock)

    def test_status_500_with_200_ok_body_is_not_success(self):
        payload = b"HTTP/1.0 500 ERR\r\n\r\n200 OK"
        self.assertIn(b"200 OK", payload)
        sock = self._use(_FakeSocket(payload))
        status, body = self.client.http_request(
            "POST", "http://example.test/api/switch", verify=False
        )
        self.assertEqual(status, 500)
        self.assertEqual(body, b"200 OK")
        require_closed(sock)

        sock = self._use(_FakeSocket(payload))
        wrote = self.client._download_verified_file(
            "http://example.test/files/main.py",
            "main.py",
            "0" * 64,
            False,
            None,
        )
        self.assertFalse(wrote)
        self.assertFalse((self.tmp / "main.py").exists())
        require_closed(sock)

    def test_read_error_closes_the_socket(self):
        sock = self._use(_FakeSocket(fail_read=True))
        status, body = self.client.http_request(
            "GET", "http://example.test/api/switch", verify=False
        )
        self.assertIsNone(status)
        self.assertIsNone(body)
        require_closed(sock)

        sock = self._use(_FakeSocket(fail_read=True))
        wrote = self.client._download_verified_file(
            "http://example.test/files/main.py",
            "main.py",
            "0" * 64,
            False,
            None,
        )
        self.assertFalse(wrote)
        require_closed(sock)

    def test_connect_error_closes_the_socket(self):
        sock = self._use(_FakeSocket(fail_connect=True))
        status, body = self.client.http_request(
            "GET", "http://example.test/api/switch", verify=False
        )
        self.assertIsNone(status)
        self.assertIsNone(body)
        require_closed(sock)

    def test_verified_download_keeps_matching_bytes_only(self):
        body = b"print(1)\n"
        digest = hashlib.sha256(body).hexdigest()
        payload = b"HTTP/1.0 200 OK\r\n\r\n" + body
        sock = self._use(_FakeSocket(payload))
        wrote = self.client._download_verified_file(
            "http://example.test/files/main.py",
            "main.py",
            digest,
            False,
            None,
        )
        self.assertTrue(wrote)
        self.assertEqual((self.tmp / "main.py").read_bytes(), body)
        require_closed(sock)

        sock = self._use(_FakeSocket(payload))
        wrote = self.client._download_verified_file(
            "http://example.test/files/main.py",
            "other.py",
            "0" * 64,
            False,
            None,
        )
        self.assertFalse(wrote)
        self.assertFalse((self.tmp / "other.py").exists())
        require_closed(sock)


if __name__ == "__main__":
    unittest.main()
