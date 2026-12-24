#!/usr/bin/env python3
"""Keep ota/manifest.json on a released version.

Displays install the files that the manifest names. Its links point at a
version tag, so a change on main reaches a display only with the next release.

    python3 tools/release_manifest.py           check the manifest (CI does this)
    python3 tools/release_manifest.py v2.0.3    write it from that tag
"""

import ast
import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "ota" / "manifest.json"
URL = "https://raw.githubusercontent.com/veteranbv/pikvm-display-controller/{tag}/src/{name}"
# Published before releases had tags. Its links point at main.
UNTAGGED = "2.0.2"


def source(tag, name):
    shown = subprocess.run(
        ["git", "show", f"refs/tags/{tag}:src/{name}"], cwd=ROOT, capture_output=True
    )
    if shown.returncode:
        sys.exit(f"No src/{name} at tag {tag}. Push the tag first, then run: git fetch --tags")
    return shown.stdout


def assigned(text, name):
    for node in ast.parse(text).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            return ast.literal_eval(node.value)
    sys.exit(f"{name} is not assigned at the top level")


def released(tag):
    version = assigned(source(tag, "main.py"), "VERSION")
    if tag != f"v{version}":
        sys.exit(
            f"src/main.py at tag {tag} says VERSION {version}. "
            "A display would install that release again and again"
        )
    files = {}
    for name in assigned(source(tag, "boot.py"), "MANAGED_FILES"):
        digest = hashlib.sha256(source(tag, name)).hexdigest()
        files[name] = {"url": URL.format(tag=tag, name=name), "sha256": digest}
    return {"version": version, "files": files}


def main():
    if len(sys.argv) > 1:
        MANIFEST.write_text(json.dumps(released(sys.argv[1]), indent=2) + "\n")
        return
    manifest = json.loads(MANIFEST.read_text())
    version = manifest["version"]
    if version != UNTAGGED and manifest != released(f"v{version}"):
        sys.exit(
            f"ota/manifest.json does not match tag v{version}. "
            f"Run: python3 tools/release_manifest.py v{version}"
        )


if __name__ == "__main__":
    main()
