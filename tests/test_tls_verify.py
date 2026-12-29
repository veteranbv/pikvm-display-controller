"""Verified TLS stays the only HTTPS path.

a304601 called ssl.wrap_socket in http_get and http_post, which does not
check the server certificate. The README network section still shows that
call. ctx.wrap_socket on an SSLContext is the verified path and is allowed.
"""

import importlib
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

_WRAP = re.compile(r"(?<![\w.])ssl\.wrap_socket\s*\(")


def unverified_wrap_calls(text):
    return _WRAP.findall(text)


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


_install_stubs()
pikvm_client = importlib.import_module("pikvm_client")
ssl = importlib.import_module("ssl")


def _der_ca(directory):
    pem = directory / "ca.pem"
    key = directory / "ca.key"
    der = directory / "ca.der"
    subprocess.check_call(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key),
            "-out",
            str(pem),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=pikvm-test",
            "-addext",
            "subjectAltName=DNS:pikvm.test",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.check_call(
        ["openssl", "x509", "-in", str(pem), "-outform", "DER", "-out", str(der)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return der


class _MicroTls:
    """Python's TLS socket with MicroPython's manners: None instead of an exception while nothing is ready."""

    def __init__(self, sock):
        self.sock = sock
        self.fileno, self.close = sock.fileno, sock.close

    def _call(self, method, argument):
        try:
            return method(argument)
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
            return None

    def write(self, data):
        return self._call(self.sock.write, data)

    def read(self, size):
        return self._call(self.sock.read, size)


class TlsVerifyTest(unittest.TestCase):
    def _request(self, host, cert, trusted, headers=None):
        """Ask a real TLS server. Returns the answer and what the server received."""
        received = []
        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ctx.load_cert_chain(cert / "ca.pem", cert / "ca.key")

        def serve():
            conn = server.accept()[0]
            conn.settimeout(5)
            try:
                with server_ctx.wrap_socket(conn, server_side=True) as tls:
                    received.append(tls.recv(1000))
                    tls.sendall(b"HTTP/1.0 200 OK\r\n\r\nhello")
                    tls.unwrap()
            except OSError:
                conn.close()

        real_context, opened = pikvm_client._load_ssl_context, []

        def context(verify, ca_file):
            def wrap_socket(*args, **kwargs):
                opened.append(_MicroTls(ctx.wrap_socket(*args, **kwargs)))
                return opened[-1]

            ctx = real_context(verify, ca_file)
            return types.SimpleNamespace(wrap_socket=wrap_socket)

        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            address = server.getsockname()
            thread = threading.Thread(target=serve)
            thread.start()
            with (
                mock.patch.object(pikvm_client, "_load_ssl_context", context),
                mock.patch.object(pikvm_client.socket, "getaddrinfo", lambda *a: [(0, 0, 0, "", address)]),
                mock.patch.object(time, "ticks_ms", lambda: int(time.monotonic() * 1000), create=True),
                mock.patch.object(time, "ticks_diff", lambda a, b: a - b, create=True),
            ):
                client = pikvm_client.PiKVMClient(types.SimpleNamespace(), "1.0")
                answer = client.http_request(
                    "GET", "https://%s/secret" % host, headers=headers, ca_file=str(trusted / "ca.der")
                )
            thread.join(10)
        self.assertEqual([tls.fileno() for tls in opened], [-1], "a socket was left open")
        return answer, b"".join(received)

    def test_the_request_goes_only_to_a_verified_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            pikvm, stranger = Path(tmp, "pikvm"), Path(tmp, "stranger")
            for folder in (pikvm, stranger):
                folder.mkdir()
                _der_ca(folder)
            auth = {"Authorization": "Basic YWRtaW46c2VjcmV0"}
            answer, received = self._request("pikvm.test", pikvm, trusted=pikvm, headers=auth)
            self.assertEqual(answer, (200, b"hello"))
            self.assertTrue(received.startswith(b"GET /secret HTTP/1.0\r\n"))
            self.assertIn(b"Authorization: Basic YWRtaW46c2VjcmV0", received)
            for name, host, cert in (("wrong CA", "pikvm.test", stranger), ("wrong name", "other.test", pikvm)):
                with self.subTest(name):
                    self.assertEqual(self._request(host, cert, trusted=pikvm, headers=auth), ((None, None), b""))

    def test_a304601_wrap_socket_is_rejected(self):
        snippet = "sock = ssl.wrap_socket(sock, server_hostname=host)"
        self.assertTrue(
            unverified_wrap_calls(snippet),
            "the checker no longer flags ssl.wrap_socket. "
            "a304601 used it in http_get and http_post.",
        )
        self.assertFalse(unverified_wrap_calls("sock = ctx.wrap_socket(raw, server_hostname=host)"))

    def test_src_and_readme_do_not_call_ssl_wrap_socket(self):
        paths = list((ROOT / "src").rglob("*.py")) + [ROOT / "README.md"]
        for path in paths:
            hits = unverified_wrap_calls(path.read_text())
            self.assertFalse(
                hits,
                "%s calls ssl.wrap_socket, which skips certificate checks. "
                "Use ssl.SSLContext and CERT_REQUIRED in pikvm_client._load_ssl_context. "
                "a304601 did this in http_get and http_post, and the README still shows that call."
                % path,
            )

    def test_verify_true_fails_closed_without_ca(self):
        with self.assertRaises(OSError):
            pikvm_client._load_ssl_context(True, "missing-ca.der")

    def test_verify_true_fails_closed_with_empty_ca(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "empty.der"
            empty.write_bytes(b"")
            with self.assertRaises(OSError):
                pikvm_client._load_ssl_context(True, str(empty))

    def test_pikvm_tls_opts_defaults_to_verified(self):
        for cfg in (types.SimpleNamespace(), types.SimpleNamespace(PIKVM_TLS_VERIFY=None)):
            client = pikvm_client.PiKVMClient(cfg, "2.0.2")
            verify, ca_file = client._pikvm_tls_opts()
            self.assertTrue(verify)
            self.assertEqual(ca_file, "ca_pikvm.der")

    def test_verify_true_requires_a_certificate(self):
        with tempfile.TemporaryDirectory() as tmp:
            der = _der_ca(Path(tmp))
            ctx = pikvm_client._load_ssl_context(True, str(der))
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)


if __name__ == "__main__":
    unittest.main()
