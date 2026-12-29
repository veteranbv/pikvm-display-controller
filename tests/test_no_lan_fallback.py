"""Firmware source does not embed a LAN address as a default.

a304601 used a hardcoded 10/8 address as the default GATEWAY and the default DNS
inside connect_wifi. 75fa1ee removed those defaults. A subnet mask such
as 255.255.255.0 is not a LAN host address and stays allowed.
"""

import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 10/8, 192.168/16, and 172.16/12. The subnet mask in pikvm_client is not in these ranges.
_LAN = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3})\b"
)
_TEN_NET = re.compile(r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")


def lan_addresses(text):
    return _LAN.findall(text)


class NoLanFallbackTest(unittest.TestCase):
    def test_a304601_gateway_and_dns_defaults_are_rejected(self):
        snippet = "\n".join(
            [
                "getattr(config, 'GATEWAY', '10.0.0.1'),",
                "getattr(config, 'DNS', '10.0.0.1'),",
                "getattr(config, 'OTHER', '192.168.1.1'),",
                "getattr(config, 'CORP', '172.16.0.1'),",
            ]
        )
        found = lan_addresses(snippet)
        self.assertEqual(
            found,
            ["10.0.0.1", "10.0.0.1", "192.168.1.1", "172.16.0.1"],
            "the checker no longer flags hardcoded RFC 1918 LAN defaults. "
            "Remove hardcoded LAN addresses from src. Read them from config. "
            "See config.example.py.",
        )
        self.assertEqual(lan_addresses('subnet = "255.255.255.0"'), [])
        self.assertEqual(lan_addresses('doc_ip = "192.0.2.1"'), [])

    def test_firmware_src_has_no_lan_address(self):
        for path in sorted((ROOT / "src").rglob("*.py")):
            if path.name == "config.py":
                continue
            found = lan_addresses(path.read_text())
            self.assertFalse(
                found,
                "%s hardcodes LAN address %s. Remove it and read the address "
                "from config. See config.example.py."
                % (path, ", ".join(found)),
            )

    def test_tracked_files_have_no_private_10_subnet_addresses(self):
        tracked = subprocess.check_output(["git", "ls-files"], cwd=ROOT, text=True).splitlines()
        self_path = Path(__file__).resolve()
        for rel in tracked:
            path = ROOT / rel
            if not path.is_file():
                continue
            found = _TEN_NET.findall(path.read_text(errors="ignore"))
            if path.resolve() == self_path:
                found = [ip for ip in found if ip != "10.0.0.1"]
            self.assertFalse(
                found,
                "%s embeds private 10/8 address %s in a public repository." % (rel, ", ".join(found)),
            )


if __name__ == "__main__":
    unittest.main()
