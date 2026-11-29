"""Reject release binaries and frozen Python payloads with local build identifiers."""

import argparse
import os
from pathlib import Path
import pwd
import re
import sys

from PyInstaller.archive.readers import CArchiveReader

MACHO_MAGIC = {b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe",
               b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca", b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca"}


def check_bundle(app, project):
    home = Path.home().resolve()
    account = pwd.getpwuid(os.getuid()).pw_name.encode()
    account_token = re.compile(rb"(?<![a-zA-Z0-9_-])" + re.escape(account) + rb"(?![a-zA-Z0-9_-])", re.I)
    paths = {bytes(home), bytes(project.resolve())}
    findings = set()
    binaries = 0

    def inspect(data, label):
        if any(path in data for path in paths) or account_token.search(data):
            findings.add(label)

    for path in app.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        with path.open("rb") as source:
            magic = source.read(4)
            if magic not in MACHO_MAGIC:
                continue
            binaries += 1
            label = path.relative_to(app).as_posix()
            inspect(magic + source.read(), label)

    sidecar = CArchiveReader(app / "Contents/MacOS/vitals-hub")
    members = 0
    for name, entry in sidecar.toc.items():
        members += 1
        inspect(name.encode(), "Sidecar archive metadata")
        if entry[-1] == "z":
            pyz = sidecar.open_embedded_archive(name)
            for module in pyz.toc:
                members += 1
                inspect(module.encode(), "Sidecar Python module metadata")
                data = pyz.extract(module, raw=True)
                if data is not None:
                    inspect(data, "Sidecar Python module")
        else:
            inspect(sidecar.extract(name), "Sidecar archive member")

    if not binaries:
        raise ValueError("No Mach-O binaries found in the app bundle")
    if findings:
        for label in sorted(findings):
            print(f"Local build identifier found in {label}", file=sys.stderr)
        return False

    print(f"Build privacy check passed for {binaries} Mach-O files and {members} frozen Sidecar members.")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", type=Path)
    parser.add_argument("project", type=Path)
    args = parser.parse_args()
    return 0 if check_bundle(args.app, args.project) else 1


if __name__ == "__main__":
    sys.exit(main())
