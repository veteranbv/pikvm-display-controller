"""Drive the real main loop with a stand-in board and a fake PiKVM."""

import contextlib
import importlib
import io
import json
import sys
import time
import types
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

A, B, C, D, E = "ABCDE"
GREEN, RED = (0, 255, 0, 100), (255, 0, 0, 100)


class Board:
    """The GFX Pack: pressed buttons, drawn text and backlight colors."""

    def __init__(self):
        self.down = set()
        self.drawn = []
        self.lights = []
        self.display = self

    def switch_pressed(self, switch):
        return switch in self.down

    def set_backlight(self, *color):
        self.lights.append(color)

    def get_bounds(self):
        return 128, 64

    def measure_text(self, text, scale):
        return len(text) * 6 * scale

    def clear(self):
        self.drawn = []

    def text(self, text, x, y, scale=1):
        self.drawn.append(text)

    def set_pen(self, _pen):
        pass

    def set_font(self, _font):
        pass

    def update(self):
        pass


def _load_main():
    import binascii

    stubs = {
        "gfx_pack": {"GfxPack": Board, **{"SWITCH_" + name: name for name in "ABCDE"}},
        "config": {},
        "machine": {},
        "network": {"STA_IF": 1},
        "ntptime": {},
        "ubinascii": {"b2a_base64": binascii.b2a_base64, "hexlify": binascii.hexlify},
    }
    for name, attributes in stubs.items():
        if name not in sys.modules:
            module = types.ModuleType(name)
            module.__dict__.update(attributes)
            sys.modules[name] = module
    return importlib.import_module("main")


main = _load_main()


class PowerOff(BaseException):
    """Ends main(), which catches Exception."""


class FakePiKVM:
    """Answers like kvmd: unknown parameters are ignored and the answer is still 200."""

    def __init__(self, port):
        self.port = port
        self.failing = 0
        self.beacons = []
        self.switched = []
        self.heartbeats = []

    def request(self, _client, _method, url, headers=None, verify=True, ca_file=None):
        parts = urlsplit(url)
        query = {key: value[0] for key, value in parse_qs(parts.query).items()}
        if parts.hostname == "kuma.invalid":
            self.heartbeats.append(query["msg"])
            return 200, b"{}"
        if self.failing:
            self.failing -= 1
            return None, None
        if parts.path == "/api/switch/set_active":
            self.port = int(query["port"])
            self.switched.append(self.port)
        elif parts.path == "/api/switch/set_beacon":
            self.beacons.append((int(query["port"]), query["state"]))
        ports = [{"id": "%d.%d" % (n // 4 + 1, n % 4 + 1), "name": ""} for n in range(8)]
        summary = {"active_port": self.port, "active_id": ""}
        result = {"summary": summary, "model": {"ports": ports}}
        return 200, json.dumps({"ok": True, "result": result}).encode()


class ButtonTest(unittest.TestCase):
    def run_main(self, port, events, seconds=5):
        """Run main() from power-on. events: (second, function), in order."""
        self.board, self.kvm = Board(), FakePiKVM(port)
        clock = {"ms": 0}
        events = list(events)

        def sleep_ms(ms):
            clock["ms"] += ms
            while events and events[0][0] * 1000 <= clock["ms"]:
                events.pop(0)[1]()
            if clock["ms"] >= seconds * 1000:
                raise PowerOff

        config = types.SimpleNamespace(
            PIKVM_HOST="pikvm.invalid", PIKVM_USER="admin", PIKVM_PASS="secret",
            HEARTBEAT_URL="https://kuma.invalid/push", ENABLE_WATCHDOG=False,
        )  # fmt: skip
        wlan = types.SimpleNamespace(isconnected=lambda: True)
        client = main.PiKVMClient
        with contextlib.ExitStack() as stack:
            for target, name, value in (
                (main, "gp", self.board),
                (main, "display", self.board),
                (main, "config", config),
                (main, "button_states", dict.fromkeys("ABCDE", False)),
                (sys.modules["network"], "WLAN", lambda _mode: wlan),
                (sys.modules["machine"], "WDT", None),
                (time, "sleep_ms", sleep_ms),
                (time, "ticks_ms", lambda: clock["ms"]),
                (time, "ticks_diff", lambda a, b: a - b),
                (time, "ticks_add", lambda a, b: a + b),
                (client, "http_request", lambda *a, **k: self.kvm.request(*a, **k)),
                (client, "sync_ntp", lambda *a, **k: True),
                (client, "_load_cached_remote_config", lambda _self: None),
            ):
                stack.enter_context(mock.patch.object(target, name, value, create=True))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(contextlib.suppress(PowerOff))
            main.main()

    def press(self, button, at=3.0):
        down = (at, lambda: self.board.down.add(button))
        return [down, (at + 0.1, lambda: self.board.down.discard(button))]

    def flashes(self):
        return [light for light in self.board.lights if light in (GREEN, RED)]

    def test_each_button_switches_to_its_port(self):
        for port, button, target in (
            (3, A, 2),
            (0, A, 7),
            (3, B, 0),
            (3, C, 4),
            (7, C, 0),
            # PiKVM reports -1 while no port is active.
            (-1, A, 7),
            (-1, C, 0),
        ):
            with self.subTest(port=port, button=button):
                self.run_main(port, self.press(button))
                self.assertEqual(self.kvm.switched, [target])
                self.assertEqual(self.flashes(), [GREEN])
                self.assertIn("%d/8" % (target + 1), self.board.drawn)

    def test_led_buttons_set_the_beacon_of_the_active_port(self):
        for button, state in ((D, "1"), (E, "0")):
            with self.subTest(button=button):
                self.run_main(3, self.press(button))
                self.assertEqual(self.kvm.beacons, [(3, state)])
                self.assertEqual(self.flashes(), [GREEN])

    def test_after_a_missed_poll_the_port_is_asked_for_again(self):
        def fail(polls):
            return [(2.5, lambda: setattr(self.kvm, "failing", polls))]

        # The poll at 4 s fails. The button is pressed before the next one.
        self.run_main(3, fail(1) + self.press(C, at=5.0), seconds=5.5)
        self.assertEqual(self.kvm.switched, [4])

        for button in (A, C, D, E):
            with self.subTest(button=button):
                self.run_main(3, fail(99) + self.press(button, at=5.0), seconds=5.5)
                self.assertEqual((self.kvm.switched, self.kvm.beacons), ([], []))
                self.assertEqual(self.flashes(), [RED])

        # Home (B) targets port 0 explicitly and still works when current_port is None.
        self.run_main(3, fail(1) + self.press(B, at=5.0), seconds=5.5)
        self.assertEqual(self.kvm.switched, [0])
        self.assertEqual(self.flashes(), [GREEN])

    def test_b_and_d_together_only_check_for_updates(self):
        for first, second in ((B, D), (D, B)):
            for released_first in (first, second):
                with self.subTest(first=first, released_first=released_first):
                    last = {first: second, second: first}[released_first]
                    with mock.patch.object(main.PiKVMClient, "check_ota", autospec=True) as check:
                        self.run_main(
                            3,
                            [
                                (3.0, lambda: self.board.down.add(first)),
                                (3.4, lambda: self.board.down.add(second)),
                                (4.0, lambda: self.board.down.discard(released_first)),
                                (4.2, lambda: self.board.down.discard(last)),
                            ],
                        )
                    self.assertEqual(check.call_count, 2, "once at power-on, once for B + D")
                    self.assertTrue(check.call_args.kwargs["retry_failed"])
                    self.assertEqual((self.kvm.switched, self.kvm.beacons), ([], []))

    def test_a_held_button_acts_once(self):
        for button in (A, C, E):
            with self.subTest(button=button):
                self.run_main(3, self.press(button)[:1])
                self.assertEqual(len(self.flashes()), 1)

    def test_no_active_port_is_shown_and_reported(self):
        self.run_main(-1, self.press(D))
        self.assertIn("-/8", self.board.drawn)
        self.assertIn("NO ACTIVE PORT", self.board.drawn)
        self.assertTrue(self.kvm.heartbeats[0].endswith("port=none"))
        self.assertEqual((self.kvm.beacons, self.flashes()), ([], [RED]))


if __name__ == "__main__":
    unittest.main()
