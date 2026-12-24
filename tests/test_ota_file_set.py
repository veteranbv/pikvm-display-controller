"""OTA rollback, the client allowlist, and the manifest name the same files.

75fa1ee put boot.py in OTA_ALLOWED_FILES and ota/manifest.json, and left it
out of boot.py MANAGED_FILES. A bad boot.py update had a .bak image and
nothing restored it. The install section of the README in that commit also
copied config.py and main.py only.
"""

import ast
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _assignment(path, name):
    tree = ast.parse(path.read_text())
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == name:
                return ast.literal_eval(node.value)
    raise AssertionError("%s has no top-level %s" % (path, name))


def assert_same_ota_files(managed, allowed, manifest_names):
    managed_set = set(managed)
    allowed_set = set(allowed)
    manifest_set = set(manifest_names)
    if managed_set != allowed_set or managed_set != manifest_set:
        raise AssertionError(
            "OTA file lists diverged. Set boot.py MANAGED_FILES, "
            "pikvm_client.py OTA_ALLOWED_FILES, and ota/manifest.json "
            "to the same files. 75fa1ee allowed boot.py in OTA and left "
            "it out of rollback."
        )
    return managed_set


def assert_deploy_blocks(text, required):
    blocks = re.findall(
        r"(?m)^[ \t]*```bash[ \t]*\n(.*?)^[ \t]*```[ \t]*$",
        text,
        re.S,
    )
    deploy_blocks = []
    for block in blocks:
        copied = set(re.findall(r"(?<= )src/(\S+)", " ".join(re.findall(r"mpremote cp .*", block))))
        if copied:
            deploy_blocks.append(copied)
    if not deploy_blocks:
        raise AssertionError(
            "README has no mpremote cp block. Copy %s."
            % ", ".join(sorted(required))
        )
    for copied in deploy_blocks:
        missing = set(required) - copied
        if missing:
            raise AssertionError(
                "mpremote deploy block omits %s. Copy the rollback supervisor, "
                "the client, main.py, and config.py together. The install "
                "section in 75fa1ee copied only config.py and main.py."
                % ", ".join(sorted(missing))
            )


class OtaFileSetTest(unittest.TestCase):
    def test_75fa1ee_file_lists_are_rejected(self):
        with self.assertRaises(AssertionError):
            assert_same_ota_files(
                ("main.py", "pikvm_client.py"),
                ("main.py", "pikvm_client.py", "boot.py"),
                ("boot.py", "pikvm_client.py", "main.py"),
            )

    def test_75fa1ee_install_block_is_rejected(self):
        incomplete = "```bash\nmpremote cp src/config.py :config.py\nmpremote cp src/main.py :main.py\n```\n"
        with self.assertRaises(AssertionError):
            assert_deploy_blocks(
                incomplete,
                {"boot.py", "pikvm_client.py", "main.py", "config.py"},
            )

    def test_live_lists_and_deploy_commands_match(self):
        managed = _assignment(ROOT / "src/boot.py", "MANAGED_FILES")
        allowed = _assignment(ROOT / "src/pikvm_client.py", "OTA_ALLOWED_FILES")
        manifest = json.loads((ROOT / "ota/manifest.json").read_text())
        firmware = assert_same_ota_files(managed, allowed, manifest["files"].keys())
        self.assertEqual(
            _assignment(ROOT / "src/boot.py", "PENDING_FILE"),
            _assignment(ROOT / "src/pikvm_client.py", "PENDING_FILE"),
        )
        self.assertEqual(
            _assignment(ROOT / "src/main.py", "VERSION"),
            manifest["version"],
            "a board that reports another version than the manifest installs it again and again",
        )
        readme = (ROOT / "README.md").read_text()
        assert_deploy_blocks(readme, firmware | {"config.py"})


if __name__ == "__main__":
    unittest.main()
