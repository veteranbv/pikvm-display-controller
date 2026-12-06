"""Verified TLS stays the only HTTPS path.

a304601 called ssl.wrap_socket in http_get and http_post, which does not
check the server certificate. The README network section still shows that
call. ctx.wrap_socket on an SSLContext is the verified path and is allowed.
"""

import importlib
import re
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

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


class TlsVerifyTest(unittest.TestCase):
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

    def test_verify_true_requires_a_certificate(self):
        with tempfile.TemporaryDirectory() as tmp:
            der = _der_ca(Path(tmp))
            ctx = pikvm_client._load_ssl_context(True, str(der))
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)


if __name__ == "__main__":
    unittest.main()
