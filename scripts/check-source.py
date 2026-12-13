"""Check publishable files without printing the contents of a possible secret."""

import os
from pathlib import Path
import re
import subprocess
import sys

RULES = {
    "private path": re.compile(r"/(?:Users|home)/|[A-Z]:\\+Users\\+", re.I),
    "email address": re.compile(
        r"[\w.+-]{1,64}@[\w-]+(?:[.][\w-]+)+", re.ASCII),
    "possible credential": re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-)[\w-]{16,}|"
        r"\b(?:AKIA|ASIA)[A-Z0-9]{16}|\bAIza[\w-]{35}|\bBearer\s+[\w.~-]{20,}|"
        r"""\b(?:api[_-]?key|token|password|secret)["']?\s*[:=]\s*["'][\w./+=-]{16,}["']""", re.I),
}


def check():
    names = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"]
    ).split(b"\0")
    files = {}
    for name in filter(None, names):
        path = Path(os.fsdecode(name))
        if path.is_symlink():
            files[path] = [os.readlink(path)]
        elif path.is_file():
            files[path] = path.read_text(errors="replace").splitlines()
    if Path("SPEC.md") not in files or Path("SPEC.md").is_symlink():
        sys.exit("SPEC.md is missing")

    lock = Path("pion.lock")
    if lock not in files or lock.is_symlink():
        sys.exit("Root pion.lock is missing or not a regular file")
    for n, line in enumerate(files[lock], 1):
        if re.match(r"""^\s*name\s*=\s*["'](?:host|film)["']""", line):
            sys.exit(f"{lock}:{n}: desktop dependencies must stay outside the root workspace")
    print("Root pion.lock: no host or film packages")

    tests = [path for path in files if path.name.endswith("_test.pion")]
    if not tests:
        sys.exit("No test files found")
    for path in tests:
        for n, line in enumerate(files[path], 1):
            if re.search(r"\bdebug_assert\b", line):
                sys.exit(f"{path}:{n}: debug_assert is disabled in release tests")
    print(f"Release assertions: {len(tests)} test files, 0 debug_assert")

    for path, lines in files.items():
        for n, line in enumerate([str(path), *lines]):
            if path == Path("scripts/ensure-pionc.sh"):
                # Both SSH forms use a Git transport username, not an email.
                line = re.sub(r"git@(?:ssh[.])?github[.]com:", "", line)
            for reason, pattern in RULES.items():
                if pattern.search(line):
                    sys.exit(f"{path}:{n}: {reason}")
    print(f"Public source hygiene: {len(files)} files including SPEC.md, 0 findings")


if __name__ == "__main__":
    check()
