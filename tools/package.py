#!/usr/bin/env python3
"""package.py - build what a GitHub release needs from this module.

  python tools/package.py [output folder]      default: dist/

Writes <output>/foundry-agent-bridge-<version>.zip, with module.json at its root as
Foundry's installer expects, and <output>/module.json, a copy of the manifest to attach
next to it. Needs Python 3 and nothing else.
"""
import json
import os
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# What an installation needs. Tests and repository files stay out of the zip.
RUNTIME_FILES = (
    "module.json",
    "module.js",
    "watcher.js",
    "README.md",
    "LICENSE",
    os.path.join("tools", "fvtt.py"),
)
RUNTIME_FOLDERS = ("docs", "examples", "skills")


def release_files():
    """Every file that goes into the zip, as paths relative to the module folder."""
    files = list(RUNTIME_FILES)
    for folder in RUNTIME_FOLDERS:
        for root, _, names in os.walk(os.path.join(ROOT, folder)):
            files.extend(os.path.relpath(os.path.join(root, name), ROOT) for name in sorted(names))
    return files


def main(argv):
    output = os.path.join(ROOT, *(argv[1:] or ["dist"]))
    with open(os.path.join(ROOT, "module.json"), encoding="utf-8") as handle:
        manifest = json.load(handle)
    missing = [name for name in RUNTIME_FILES if not os.path.isfile(os.path.join(ROOT, name))]
    missing += [name for name in RUNTIME_FOLDERS if not os.path.isdir(os.path.join(ROOT, name))]
    if missing:
        sys.exit(f"cannot package, missing: {', '.join(missing)}")
    files = release_files()

    os.makedirs(output, exist_ok=True)
    target = os.path.join(output, f"{manifest['id']}-{manifest['version']}.zip")
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in files:
            archive.write(os.path.join(ROOT, name), name.replace(os.sep, "/"))
    with open(os.path.join(output, "module.json"), "w", encoding="utf-8", newline="\n") as handle:
        json.dump(manifest, handle, indent=2, ensure_ascii=False)
        handle.write("\n")

    print(f"{target} ({os.path.getsize(target):,} bytes)")
    for name in files:
        print(f"  {name.replace(os.sep, '/')}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
