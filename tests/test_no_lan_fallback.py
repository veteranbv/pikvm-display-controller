"""Firmware source does not embed a LAN address as a default.

a304601 used 10.222.222.1 as the default GATEWAY and the default DNS
inside connect_wifi. 75fa1ee removed those defaults. A subnet mask such
as 255.255.255.0 is not a LAN host address and stays allowed.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 10/8, 192.168/16, and 172.16/12. The subnet mask in pikvm_client is not in these ranges.
_LAN = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3})\b"
)


def lan_addresses(text):
    return _LAN.findall(text)


class NoLanFallbackTest(unittest.TestCase):
    def test_a304601_gateway_and_dns_defaults_are_rejected(self):
        snippet = "\n".join(
            [
                "getattr(config, 'GATEWAY', '10.222.222.1'),",
                "getattr(config, 'DNS', '10.222.222.1'),",
            ]
        )
        found = lan_addresses(snippet)
        self.assertEqual(
            found,
            ["10.222.222.1", "10.222.222.1"],
            "the checker no longer flags the a304601 GATEWAY and DNS defaults. "
            "Remove hardcoded LAN addresses from src. Read them from config. "
            "See config.example.py.",
        )
        self.assertEqual(lan_addresses('subnet = "255.255.255.0"'), [])

    def test_firmware_src_has_no_lan_address(self):
        for path in sorted((ROOT / "src").rglob("*.py")):
            if path.name == "config.py":
                continue
            found = lan_addresses(path.read_text())
            self.assertFalse(
                found,
                "%s hardcodes LAN address %s. Remove it and read the address "
                "from config. See config.example.py. a304601 used 10.222.222.1 "
                "as the GATEWAY and DNS default."
                % (path, ", ".join(found)),
            )


if __name__ == "__main__":
    unittest.main()
