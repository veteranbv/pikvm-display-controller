"""A host that does not answer must not stop the board. The watchdog fires after 8 seconds."""

import contextlib
import errno
import hashlib
import importlib
import io
import os
import socket
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

WATCHDOG_MS = 8000


class Display:
    def get_bounds(self):
        return 128, 64

    def __getattr__(self, _name):
        return lambda *args, **kwargs: 0


def _load(name):
    import binascii

    pack = types.SimpleNamespace(display=Display(), set_backlight=lambda *color: None)
    stubs = {
        "gfx_pack": {"GfxPack": lambda: pack, **{"SWITCH_" + key: key for key in "ABCDE"}},
        "config": {},
        "machine": {},
        "network": {"STA_IF": 1},
        "ntptime": {},
        "ubinascii": {"b2a_base64": binascii.b2a_base64, "hexlify": binascii.hexlify},
    }
    for module_name, attributes in stubs.items():
        if module_name not in sys.modules:
            module = types.ModuleType(module_name)
            module.__dict__.update(attributes)
            sys.modules[module_name] = module
    return importlib.import_module(name)


pikvm_client = _load("pikvm_client")
main = _load("main")


class Clock:
    """Fake board time. Remembers the longest gap between two watchdog feeds."""

    def __init__(self):
        self.ms = self.fed_at = self.longest = 0

    def feed(self):
        self.longest = max(self.longest, self.ms - self.fed_at)
        self.fed_at = self.ms

    def wait(self, ms):
        self.ms += ms


class SilentSocket:
    """A host that is switched off: the connect never finishes."""

    def __init__(self, clock):
        self.clock, self.blocking, self.closed = clock, True, False

    def setblocking(self, flag):
        self.blocking = flag

    def connect(self, _addr):
        if self.blocking:
            self.clock.wait(60000)
            raise OSError(errno.ETIMEDOUT, "timed out")
        # Two arguments: with one, CPython leaves errno empty. MicroPython sets it.
        raise OSError(errno.EINPROGRESS, "in progress")

    def close(self):
        self.closed = True


class SlowSocket:
    """A server whose answer arrives in pieces, one every 2 seconds."""

    def __init__(self, clock, pieces):
        self.clock, self.pieces, self.buffer = clock, list(pieces), b""
        self.closed, self.next_at = False, 2000

    def read(self, size):
        while self.pieces and self.pieces[0] is not None and self.clock.ms >= self.next_at:
            self.buffer += self.pieces.pop(0)
            self.next_at += 2000
        data, self.buffer = self.buffer[:size], self.buffer[size:]
        return data or (None if self.pieces else b"")

    def close(self):
        self.closed = True


class HandshakeSocket:
    """TLS as MicroPython does it: write() returns None until the handshake is done. ready=None: the server is silent."""

    def __init__(self, clock, ready):
        self.clock, self.ready, self.closed = clock, ready, False
        self.received, self.answer = b"", b"HTTP/1.0 200 OK\r\n\r\nbody"

    def wrap_socket(self, _raw, server_hostname, do_handshake_on_connect=True):
        self.hostname = server_hostname
        if do_handshake_on_connect:
            self.clock.wait(60000 if self.ready is None else self.ready)
        return self

    def write(self, data):
        if self.ready is None or self.clock.ms < self.ready:
            return None
        self.received += data[:30]
        return len(data[:30])

    def read(self, size):
        data, self.answer = self.answer[:size], self.answer[size:]
        return data

    def close(self):
        self.closed = True


class NetworkTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.ntp = types.SimpleNamespace(asked=0, answers=True)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)

        def settime():
            self.ntp.asked += 1
            if not self.ntp.answers:
                self.clock.wait(4000)
                raise OSError(errno.ETIMEDOUT)

        wlan = types.SimpleNamespace(isconnected=lambda: True)
        for target, name, value in (
            (sys.modules["network"], "WLAN", lambda _mode: wlan),
            (sys.modules["ntptime"], "settime", settime),
            (time, "ticks_ms", lambda: self.clock.ms),
            (time, "ticks_diff", lambda a, b: a - b),
            (time, "ticks_add", lambda a, b: a + b),
            (time, "sleep_ms", self.clock.wait),
        ):
            patch = mock.patch.object(target, name, value, create=True)
            patch.start()
            self.addCleanup(patch.stop)
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def client(self, **config):
        config = {"PIKVM_HOST": "pikvm.invalid", "PIKVM_USER": "a", "PIKVM_PASS": "b", **config}
        return pikvm_client.PiKVMClient(types.SimpleNamespace(**config), "1.0", self.clock.feed)

    def test_a_silent_host_is_offline_before_the_watchdog_fires(self):
        sock = SilentSocket(self.clock)
        poller = types.SimpleNamespace(register=lambda *a: None)
        poller.poll = lambda ms: self.clock.wait(ms) or []

        def lookup(_host, _port):
            self.clock.wait(7000)  # DNS retries cannot feed the watchdog.
            return [(0, 0, 0, "", ("192.0.2.1", 443))]

        with (
            mock.patch.object(pikvm_client.socket, "socket", lambda: sock),
            mock.patch.object(pikvm_client.socket, "getaddrinfo", lookup),
            mock.patch.object(pikvm_client.select, "poll", lambda: poller),
        ):
            port = self.client().poll_pikvm()[0]
        self.clock.feed()
        self.assertIsNone(port)
        self.assertTrue(sock.closed)
        self.assertLess(self.clock.longest, WATCHDOG_MS)
        self.assertEqual(self.clock.ms, 7000 + 5000, "the connect gives up after 5 seconds")

    def test_a_server_that_goes_silent_is_given_up(self):
        head = b"HTTP/1.0 200 OK\r\n\r\n"
        long = [head] + [b"x" * 700] * 30
        cases = {  # Each piece arrives 2 seconds after the one before it. None: the server says nothing more.
            "no answer": ([None], (None, None), 8000),
            "half an answer": ([head + b'{"ok"', None], (None, None), 8000),
            "one byte at a time": ([head] + [b"."] * 60, (None, None), 8000),
            "slow": ([head, b"a", b"b"], (200, b"ab"), 6000),
            "long": (long, (200, b"x" * 21000), 62000),
        }
        for name, (pieces, answer, took) in cases.items():
            for download in (False, True):
                with self.subTest(name, download=download):
                    self.clock.ms = self.clock.fed_at = self.clock.longest = 0
                    sock = SlowSocket(self.clock, pieces)
                    poller = mock.Mock(poll=self.clock.wait)
                    with (
                        mock.patch.object(pikvm_client.PiKVMClient, "_open_socket", lambda *a: sock),
                        mock.patch.object(pikvm_client.select, "poll", lambda: poller),
                    ):
                        if download:
                            digest = hashlib.sha256(answer[1] or b"").hexdigest()
                            got = self.client()._download_verified_file("http://a.invalid/f", "f.new", digest, True, None)
                            self.assertIs(got, answer[0] == 200)
                            self.assertIs(Path("f.new").exists(), answer[0] == 200)
                            Path("f.new").unlink(missing_ok=True)
                        else:
                            self.assertEqual(self.client().http_request("GET", "http://a.invalid/f"), answer)
                    poller.register.assert_called_with(sock, pikvm_client.select.POLLIN)
                    self.assertTrue(sock.closed)
                    self.clock.feed()
                    self.assertLess(self.clock.longest, 1000, "the watchdog was not fed")
                    self.assertLessEqual(self.clock.ms, took + 2000)

    def test_a_server_that_goes_silent_in_the_handshake_is_given_up(self):
        poller = mock.Mock(poll=self.clock.wait)
        for ready, answer in ((None, (None, None)), (6000, (200, b"body"))):
            with self.subTest(ready=ready):
                self.clock.ms = self.clock.fed_at = self.clock.longest = 0
                tls, raw = HandshakeSocket(self.clock, ready), mock.Mock()
                with (
                    mock.patch.object(pikvm_client.socket, "socket", lambda: raw),
                    mock.patch.object(pikvm_client.socket, "getaddrinfo", lambda *a: [(0, 0, 0, "", None)]),
                    mock.patch.object(pikvm_client.select, "poll", lambda: poller),
                    mock.patch.object(pikvm_client, "_load_ssl_context", lambda *a: tls),
                ):
                    self.assertEqual(self.client().http_request("GET", "https://pikvm.invalid/x"), answer)
                self.clock.feed()
                self.assertLess(self.clock.longest, 1000, "the watchdog was not fed")
                self.assertEqual(self.clock.ms, 8000 if ready is None else 6000)
                self.assertTrue(tls.closed)
                self.assertEqual(tls.hostname, "pikvm.invalid")
                if ready is None:
                    raw.close.assert_called_with()
                else:
                    self.assertTrue(tls.received.startswith(b"GET /x HTTP/1.0\r\nHost: pikvm.invalid\r\n"))
                    self.assertTrue(tls.received.endswith(b"Connection: close\r\n\r\n"))

    def test_a_static_address_needs_no_dhcp_server(self):
        class Wlan:
            """The Pico W counts as connected once it has joined the WiFi and has an address."""

            joined, address = False, None

            def ifconfig(self, address=None):
                self.address = address or self.address
                return self.address

            def connect(self, _ssid, _password):
                self.joined = True

            def isconnected(self):
                return self.joined and self.address is not None

            def active(self, _on):
                pass

            def disconnect(self):
                self.joined = False

        wifi = {"WIFI_SSID": "s", "WIFI_PASSWORD": "p"}
        static = {"STATIC_IP": "192.0.2.5", "SUBNET": "255.255.255.128", "GATEWAY": "192.0.2.1", "DNS": "192.0.2.2"}
        for config, address in (
            (static, ("192.0.2.5", "255.255.255.128", "192.0.2.1", "192.0.2.2")),
            ({"STATIC_IP": "192.0.2.5", "GATEWAY": "192.0.2.1"}, ("192.0.2.5", "255.255.255.0", "192.0.2.1", "192.0.2.1")),
            ({**static, "STATIC_IP": None}, None),
            ({"STATIC_IP": "192.0.2.5"}, None),
        ):
            with self.subTest(config=config):
                client = self.client(**wifi, **config)
                client.wlan = Wlan()
                self.assertIs(client.ensure_wifi(), address is not None)
                self.assertEqual(client.wlan.address, address)

    def test_connect_to_real_sockets(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            address = server.getsockname()
            with socket.socket() as sock:
                self.client()._connect(sock, address)
                self.assertFalse(sock.getblocking(), "a silent server would block the handshake")
                self.assertEqual(sock.getpeername(), address)
        with socket.socket() as sock, self.assertRaises(OSError):
            self.client()._connect(sock, address)

    def test_a_connect_that_fails_at_once_is_not_waited_for(self):
        sock = SilentSocket(self.clock)
        sock.connect = mock.Mock(side_effect=OSError(errno.EHOSTUNREACH, "no route"))
        with self.assertRaises(OSError) as caught:
            self.client()._connect(sock, None)
        self.assertEqual(caught.exception.errno, errno.EHOSTUNREACH)

    def test_an_unreachable_time_server_is_not_asked_on_every_poll(self):
        client = self.client()
        client.sync_ntp(force=True)
        self.clock.wait(11 * 3600 * 1000)
        client.sync_ntp()
        self.assertEqual(self.ntp.asked, 1, "synced again before 12 hours")
        self.ntp.answers = False
        self.clock.wait(3600 * 1000)
        for _ in range(100):
            self.assertTrue(client.sync_ntp(), "the clock is still set")
            self.clock.wait(2000)
        self.assertEqual(self.ntp.asked, 4, "one round of three servers in 200 seconds")
        self.ntp.answers = True
        self.clock.wait(600 * 1000)
        client.sync_ntp()
        self.assertEqual(self.ntp.asked, 5, "tried again after 10 minutes")

    def test_a_reply_that_is_not_an_object_keeps_the_cached_config(self):
        client = self.client(REMOTE_CONFIG_URL="https://config.invalid/c.json")
        for body, accepted in ((b'{"server_ips": {"0": "host-a"}}', True), (b"[]", False)):
            client.http_request = lambda *a, body=body, **k: (200, body)
            self.assertIs(client.fetch_remote_config(), accepted)
        self.assertEqual(self.client(REMOTE_CONFIG_URL="https://config.invalid/c.json").server_ips, {0: "host-a"})
        local = self.client(SERVER_IPS={0: "host-b"})
        self.assertEqual(local.server_ips, {0: "host-b"}, "without a URL config.py decides")

    def test_a_lost_wifi_is_not_shown_as_an_offline_pikvm(self):
        class Stop(BaseException):
            pass

        polls = [(False, None), (False, None), (True, None), (True, None), (True, 2), (False, None)]
        client = mock.Mock(poll_interval_ms=0, server_ips={}, total_ports=8)

        def poll():
            if not polls:
                raise Stop
            client.wlan.isconnected.return_value, port = polls.pop(0)
            return port, None, 8, 5

        client.poll_pikvm = poll
        shown = []
        with (
            mock.patch.object(main, "startup", lambda *steps: (client, self.clock.feed)),
            mock.patch.object(main.machine, "WDT", None, create=True),
            mock.patch.object(main, "render_status", lambda title, subtitle="": shown.append(title)),
            mock.patch.object(main, "render", lambda port, *rest: shown.append(port)),
            mock.patch.object(main, "handle_buttons", lambda *args: (None, False)),
            self.assertRaises(Stop),
        ):
            main.main()
        self.assertEqual(shown, ["NO WIFI", "OFFLINE", 2, "NO WIFI"])

    def test_a_failed_update_does_not_stay_on_the_screen(self):
        class Stop(BaseException):
            pass

        polls = [2, 2, None, None]
        client = mock.Mock(poll_interval_ms=0, server_ips={}, total_ports=8)
        client.wlan.isconnected.return_value = True
        shown = []

        def poll():
            if not polls:
                raise Stop
            return polls.pop(0), None, 8, 5

        client.poll_pikvm = poll
        client.check_ota = lambda status_cb: status_cb("OTA 9.9.9")
        with (
            mock.patch.object(main, "startup", lambda *steps: (client, self.clock.feed)),
            mock.patch.object(main.machine, "WDT", None, create=True),
            mock.patch.object(main.config, "OTA_CHECK_INTERVAL_MS", 0, create=True),
            mock.patch.object(main, "render_status", lambda title, subtitle="": shown.append(title)),
            mock.patch.object(main, "render", lambda port, *rest: shown.append(port)),
            mock.patch.object(main, "handle_buttons", lambda *args: (None, False)),
            self.assertRaises(Stop),
        ):
            main.main()
        self.assertEqual(shown, [2, "UPDATING", 2, "UPDATING", "OFFLINE", "UPDATING", "OFFLINE", "UPDATING"])

    def start(self, wifi=(True,), **steps):
        """Run startup() with a client whose steps take the given time or raise."""
        answers = list(wifi)

        def factory(_config, _version, feed):
            def step(name):
                def run(*args, **kwargs):
                    feed()
                    result = steps.get(name)
                    if isinstance(result, Exception):
                        raise result
                    return True

                return run

            client = types.SimpleNamespace(
                **{n: step(n) for n in ("sync_ntp", "fetch_remote_config", "check_ota")}
            )
            client.ensure_wifi = lambda: feed() or answers.pop(0)
            return client

        watchdogs = []

        def watchdog(timeout):
            watchdogs.append(timeout)
            return types.SimpleNamespace(feed=self.clock.feed)

        main.startup(watchdog, factory, lambda seconds: self.clock.wait(seconds * 1000))
        return watchdogs

    def test_the_watchdog_runs_before_the_first_network_call(self):
        self.assertEqual(self.start(wifi=(False, False, True)), [WATCHDOG_MS])
        self.assertGreater(self.clock.fed_at, 0, "startup did not feed the watchdog")
        self.assertLess(self.clock.longest, WATCHDOG_MS)

    def test_the_watchdog_can_be_turned_off(self):
        with mock.patch.object(main.config, "ENABLE_WATCHDOG", False, create=True):
            self.assertEqual(self.start(), [])

    def test_a_failed_update_check_does_not_end_the_program(self):
        for step in ("fetch_remote_config", "check_ota"):
            with self.subTest(step=step):
                self.start(**{step: AttributeError("'list' object has no attribute 'get'")})

    def test_reconnecting_to_same_port_after_offline_or_error_redraws_name(self):
        class Stop(BaseException):
            pass

        # P1-8: (4, "Lab") -> OFFLINE -> (4, "Lab") -> NO WIFI -> (4, "Lab") -> ERROR -> (4, "Lab")
        steps = [
            (True, (4, "Lab", 8, 5)),
            (True, (None, None, 8, None)),
            (True, (4, "Lab", 8, 5)),
            (False, (None, None, 8, None)),
            (True, (4, "Lab", 8, 5)),
            (True, RuntimeError("boom")),
            (True, (4, "Lab", 8, 5)),
        ]
        client = mock.Mock(poll_interval_ms=0, server_ips={}, total_ports=8)

        def poll():
            if not steps:
                raise Stop
            wifi_up, outcome = steps.pop(0)
            client.wlan.isconnected.return_value = wifi_up
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        client.poll_pikvm = poll
        frames = []
        with (
            mock.patch.object(main, "startup", lambda *a: (client, self.clock.feed)),
            mock.patch.object(main.machine, "WDT", None, create=True),
            mock.patch.object(main, "render_status", lambda title, subtitle="": frames.append(("STATUS", title))),
            mock.patch.object(main, "render", lambda port, total, name, ip=None: frames.append(("RENDER", port, name))),
            mock.patch.object(main, "handle_buttons", lambda *a: (None, False)),
            self.assertRaises(Stop),
        ):
            main.main()
        self.assertEqual(
            frames,
            [
                ("RENDER", 4, "Lab"),
                ("STATUS", "OFFLINE"),
                ("RENDER", 4, "Lab"),
                ("STATUS", "NO WIFI"),
                ("RENDER", 4, "Lab"),
                ("STATUS", "ERROR"),
                ("RENDER", 4, "Lab"),
            ],
        )

    def test_boot_wifi_oserror_retries_with_bounded_backoff_and_feeds_watchdog(self):
        # P1-9: OSError from ensure_wifi() during startup must not crash out of main().
        attempts = [OSError("CYW43 init failure"), OSError("radio busy"), False, False, False, False, True]
        sleeps = []

        def factory(_config, _version, feed):
            client = types.SimpleNamespace(
                sync_ntp=lambda **k: True,
                fetch_remote_config=lambda: False,
                check_ota=lambda **k: False,
            )

            def ensure_wifi():
                feed()
                nxt = attempts.pop(0)
                if isinstance(nxt, Exception):
                    raise nxt
                return nxt

            client.ensure_wifi = ensure_wifi
            return client

        def watchdog(timeout):
            return types.SimpleNamespace(feed=self.clock.feed)

        def fake_sleep(seconds):
            sleeps.append(seconds)
            self.clock.wait(seconds * 1000)

        main.startup(watchdog, factory, fake_sleep)
        self.assertEqual(attempts, [])
        # Backoff sequence: 2, 4, 8, 16, 30, 30 (total 90s), slept in 1s watchdog-fed chunks.
        self.assertEqual(sum(sleeps), 2 + 4 + 8 + 16 + 30 + 30)
        self.assertTrue(all(step <= 1 for step in sleeps))
        self.assertLess(self.clock.longest, WATCHDOG_MS)

    def test_ensure_wifi_catches_radio_oserror_and_recovers(self):
        # P1-9: OSError inside network.WLAN / active / isconnected / ifconfig / connect is caught.
        class FlakyWlan:
            def __init__(self):
                self.stage = 0
                self.connected = False

            def active(self, _on):
                if self.stage == 0:
                    self.stage += 1
                    raise OSError("active fail")

            def isconnected(self):
                if self.stage == 1:
                    self.stage += 1
                    raise OSError("isconnected fail")
                return self.connected

            def disconnect(self):
                pass

            def ifconfig(self, addr=None):
                if addr is not None and self.stage == 2:
                    self.stage += 1
                    raise OSError("ifconfig fail")
                return addr or ("192.0.2.5", "255.255.255.0", "192.0.2.1", "192.0.2.1")

            def connect(self, _ssid, _pw):
                if self.stage == 3:
                    self.stage += 1
                    raise OSError("connect fail")
                self.connected = True

        # Also prove OSError from network.WLAN(STA_IF) in __init__ does not crash.
        wlan = FlakyWlan()
        wlan_calls = {"n": 0}

        def make_wlan(_mode):
            wlan_calls["n"] += 1
            if wlan_calls["n"] == 1:
                raise OSError("CYW43 init")
            return wlan

        with mock.patch.object(sys.modules["network"], "WLAN", make_wlan):
            client = self.client(
                WIFI_SSID="lab",
                WIFI_PASSWORD="secret",
                STATIC_IP="192.0.2.5",
                GATEWAY="192.0.2.1",
            )
            self.assertIsNone(client.wlan)
            self.assertFalse(client.wifi_connected())

            # Call 1: creates wlan, hits active OSError (stage 0 -> 1), schedules 2s backoff.
            self.assertFalse(client.ensure_wifi())
            self.assertIs(client.wlan, wlan)
            self.assertEqual(wlan.stage, 1)

            # Call 2 during backoff: wifi_connected() catches isconnected OSError (stage 1 -> 2), backoff skips connect.
            self.assertFalse(client.ensure_wifi())
            self.assertEqual(wlan.stage, 2)

            # Advance past 2s backoff -> hits ifconfig OSError (stage 2 -> 3), schedules 4s backoff.
            self.clock.wait(2000)
            self.assertFalse(client.ensure_wifi())
            self.assertEqual(wlan.stage, 3)

            # Advance past 4s backoff -> hits connect OSError (stage 3 -> 4), schedules 8s backoff.
            self.clock.wait(4000)
            self.assertFalse(client.ensure_wifi())
            self.assertEqual(wlan.stage, 4)

            # Advance past 8s backoff -> connects cleanly and resets backoff.
            self.clock.wait(8000)
            self.assertTrue(client.ensure_wifi())
            self.assertEqual(client._wifi_backoff_ms, 0)
            self.assertIsNone(client._wifi_retry_at_ms)

        # main._wifi_connected also handles None wlan and OSError from isconnected() cleanly.
        self.assertFalse(main._wifi_connected(types.SimpleNamespace(wlan=None)))
        bad_wlan = types.SimpleNamespace(isconnected=mock.Mock(side_effect=OSError("radio dead")))
        self.assertFalse(main._wifi_connected(types.SimpleNamespace(wlan=bad_wlan)))

    def test_wifi_reconnects_after_mid_session_drop_and_persistent_poll_failures(self):
        # P1-10: Dropping WiFi mid-session triggers reconnect with backoff; stale-link failures force reassociation.
        class DropWlan:
            def __init__(self):
                self.connected = True
                self.can_join = False
                self.connect_calls = 0

            def isconnected(self):
                return self.connected

            def active(self, _on):
                pass

            def disconnect(self):
                self.connected = False

            def ifconfig(self, _addr=None):
                return ("192.0.2.5", "255.255.255.0", "192.0.2.1", "192.0.2.1")

            def connect(self, _ssid, _pw):
                self.connect_calls += 1
                self.connected = self.can_join

        wlan = DropWlan()
        client = self.client(WIFI_SSID="lab", WIFI_PASSWORD="secret")
        client.wlan = wlan
        body = b'{"ok":true,"result":{"summary":{"active_port":2,"active_id":"1.3"},"model":{"ports":[]}}}'
        client.http_request = lambda *a, **k: (200, body)

        # Healthy poll first.
        self.assertEqual(client.poll_pikvm()[0], 2)
        self.assertEqual(wlan.connect_calls, 0)

        # WiFi drops while AP is down -> first poll tries reconnect (1), immediate next poll backs off.
        wlan.connected = False
        self.assertIsNone(client.poll_pikvm()[0])
        self.assertEqual(wlan.connect_calls, 1)
        self.assertIsNone(client.poll_pikvm()[0])
        self.assertEqual(wlan.connect_calls, 1, "backoff must avoid hammering AP on every poll")

        # AP recovers after backoff expires -> poll_pikvm() reconnects and succeeds.
        wlan.can_join = True
        self.clock.wait(2000)
        self.assertEqual(client.poll_pikvm()[0], 2)
        self.assertEqual(wlan.connect_calls, 2)

        # Stale link: wlan.isconnected() stays True, but every HTTPS poll fails with transport error (status=None).
        client.http_request = lambda *a, **k: (None, None)
        for _ in range(pikvm_client.WIFI_RECONNECT_AFTER_FAILURES - 1):
            self.assertIsNone(client.poll_pikvm()[0])
        self.assertEqual(wlan.connect_calls, 2, "must not flap WiFi on transient poll errors")

        # Threshold failure triggers forced WiFi reassociation.
        self.assertIsNone(client.poll_pikvm()[0])
        self.assertEqual(wlan.connect_calls, 3)

        # Repeated failures inside force-reconnect backoff window do not flap WiFi again.
        for _ in range(pikvm_client.WIFI_RECONNECT_AFTER_FAILURES):
            self.assertIsNone(client.poll_pikvm()[0])
        self.assertEqual(wlan.connect_calls, 3)

        # After force-reconnect backoff expires, another threshold forces reconnect again.
        self.clock.wait(pikvm_client.WIFI_FORCE_RECONNECT_MIN_MS)
        self.assertIsNone(client.poll_pikvm()[0])
        self.assertEqual(wlan.connect_calls, 4)

    def test_content_length_bounds_reads_on_keepalive_socket(self):
        # P1-11: A server sending Content-Length and keeping the connection open must NOT stall or read past body.
        class KeepAliveSocket:
            def __init__(self, chunks):
                self.chunks = list(chunks)
                self.reads = 0
                self.closed = False

            def read(self, size):
                self.reads += 1
                if not self.chunks:
                    raise AssertionError("read called past Content-Length")
                head = self.chunks[0]
                if head is None:
                    raise AssertionError("blocked waiting for EOF past Content-Length")
                data = head[:size]
                rest = head[size:]
                if rest:
                    self.chunks[0] = rest
                else:
                    self.chunks.pop(0)
                return data

            def close(self):
                self.closed = True

        # Single packet containing headers + complete body, followed by keep-alive stall (None).
        payload = b'{"ok":true}'
        response = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 11\r\n\r\n" + payload
        sock = KeepAliveSocket([response, None])
        with mock.patch.object(pikvm_client.PiKVMClient, "_open_socket", lambda *a: sock):
            status, body = self.client().http_request("GET", "http://a.invalid/api/switch")
        self.assertEqual((status, body), (200, payload))
        self.assertEqual(sock.reads, 1)
        self.assertTrue(sock.closed)

        # Multi-chunk body + keep-alive stall (None), plus exact Content-Length stop for _download_verified_file.
        full_body = b"A" * 1500
        digest = hashlib.sha256(full_body).hexdigest()
        header = b"HTTP/1.1 200 OK\r\ncontent-length: 1500\r\n\r\n"
        for download in (False, True):
            with self.subTest(download=download):
                sock = KeepAliveSocket([header + full_body[:200], full_body[200:1000], full_body[1000:], None])
                with mock.patch.object(pikvm_client.PiKVMClient, "_open_socket", lambda *a: sock):
                    if download:
                        ok = self.client()._download_verified_file("http://a.invalid/f", "f.new", digest, False, None)
                        self.assertTrue(ok)
                        self.assertEqual(Path("f.new").read_bytes(), full_body)
                        Path("f.new").unlink()
                    else:
                        self.assertEqual(self.client().http_request("GET", "http://a.invalid/f"), (200, full_body))
                self.assertTrue(sock.closed)

        # Content-Length: 0 and 204 No Content return immediately without extra reads.
        for raw, expected in (
            (b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n", (200, b"")),
            (b"HTTP/1.1 204 No Content\r\n\r\n", (204, b"")),
        ):
            sock = KeepAliveSocket([raw, None])
            with mock.patch.object(pikvm_client.PiKVMClient, "_open_socket", lambda *a: sock):
                self.assertEqual(self.client().http_request("POST", "http://a.invalid/x"), expected)
            self.assertEqual(sock.reads, 1)
            self.assertTrue(sock.closed)

    def test_truncated_or_invalid_content_length_fails_closed_and_closes_socket(self):
        # P1-11: Premature EOF before Content-Length or malformed/conflicting Content-Length must fail closed.
        class EofSocket:
            def __init__(self, payload):
                self.payload = payload
                self.closed = False

            def read(self, size):
                data, self.payload = self.payload[:size], self.payload[size:]
                return data

            def close(self):
                self.closed = True

        bad_responses = [
            ("truncated", b"HTTP/1.1 200 OK\r\nContent-Length: 20\r\n\r\nshort"),
            ("negative", b"HTTP/1.1 200 OK\r\nContent-Length: -5\r\n\r\nhello"),
            ("non-numeric", b"HTTP/1.1 200 OK\r\nContent-Length: abc\r\n\r\nhello"),
            ("conflicting", b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nContent-Length: 10\r\n\r\nhello"),
            ("oversized-headers", b"HTTP/1.1 200 OK\r\nX-Pad: " + b"a" * 9000 + b"\r\n\r\n"),
        ]
        for name, raw in bad_responses:
            for download in (False, True):
                with self.subTest(name=name, download=download):
                    sock = EofSocket(raw)
                    with mock.patch.object(pikvm_client.PiKVMClient, "_open_socket", lambda *a: sock):
                        if download:
                            ok = self.client()._download_verified_file(
                                "http://a.invalid/f", "bad.new", "0" * 64, False, None
                            )
                            self.assertFalse(ok)
                            self.assertFalse(Path("bad.new").exists())
                        else:
                            self.assertEqual(self.client().http_request("GET", "http://a.invalid/f"), (None, None))
                    self.assertTrue(sock.closed)


if __name__ == "__main__":
    unittest.main()
