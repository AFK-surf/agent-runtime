#!/usr/bin/env python3
"""Shrink the Pion CAS to what this CI job used, right before actions/cache saves it.

Runs `pionc cache pack-ci --used-since $JOB_START_EPOCH --drop-ssa` on the CAS that
actions/cache saves ($PION_CACHE_DIR, else $HOME/.cache/pion/cas, the directory pionc
itself defaults to). bin/, testbin/ and testmeta/ stay: the next run's Debug and
Release tests and builds hit them (bin/ also holds the agent_cli test binaries). The
separately cached git checkouts are left alone (--git-dir points at an empty
directory).

Exits nonzero, so the caller skips the save, when JOB_START_EPOCH or the CAS
directory is unusable (checked before pionc runs) or when pack-ci did not fully
succeed (not ok, any failed eviction or error, or an empty CAS left behind).
"""

import json
import os
import subprocess
import sys
import tempfile
import time

# 2020-01-01T00:00:00Z: anything earlier is not a real job start.
MIN_EPOCH = 1577836800
# A start later than this past now would drop the job's whole working set.
FUTURE_SLACK_S = 60


class PackError(Exception):
    pass


def job_start(value, now):
    """The job start time from JOB_START_EPOCH, in Unix seconds."""
    value = (value or "").strip()
    if not value.isascii() or not value.isdigit():
        raise PackError("JOB_START_EPOCH must be Unix seconds, got %r" % value)
    epoch = int(value)
    if epoch < MIN_EPOCH or epoch > now + FUTURE_SLACK_S:
        raise PackError("JOB_START_EPOCH %d is outside [%d, now + %ds]" % (epoch, MIN_EPOCH, FUTURE_SLACK_S))
    return epoch


def cas_dir(env):
    """The CAS directory pionc uses by default and actions/cache saves."""
    custom = env.get("PION_CACHE_DIR", "")
    if custom:
        path = custom
    elif env.get("HOME", ""):
        path = os.path.join(env["HOME"], ".cache", "pion", "cas")
    else:
        raise PackError("neither PION_CACHE_DIR nor HOME is set")
    if not os.path.isdir(path):
        raise PackError("CAS directory %s does not exist" % path)
    if not os.listdir(path):
        raise PackError("CAS directory %s is empty" % path)
    return path


def problems(node, where="$"):
    """Every failed eviction count and error anywhere in the pack-ci report."""
    found = []
    if isinstance(node, dict):
        for key, value in node.items():
            path = "%s.%s" % (where, key)
            if key == "failed_evictions" and value != 0:
                found.append("%s = %r" % (path, value))
            elif key in ("error", "errors") and value:
                found.append("%s = %r" % (path, value))
            else:
                found.extend(problems(value, path))
    elif isinstance(node, list):
        for i, value in enumerate(node):
            found.extend(problems(value, "%s[%d]" % (where, i)))
    return found


def check_report(report, used_since):
    """Raise PackError unless pack-ci fully succeeded and left a usable CAS."""
    if not isinstance(report, dict) or report.get("ok") is not True:
        raise PackError("pack-ci did not report ok")
    found = problems(report)
    if found:
        raise PackError("pack-ci reported " + ", ".join(found))
    if report.get("used_since") != used_since:
        raise PackError("pack-ci used_since %r, expected %d" % (report.get("used_since"), used_since))
    if not report.get("cache_dir"):
        raise PackError("pack-ci reported no cache_dir")
    after = report.get("after_bytes")
    if not isinstance(after, int) or after <= 0:
        raise PackError("pack-ci left %r bytes in the CAS" % after)


def mb(n):
    return "%.1f MB" % (n / 1048576.0)


def main(env=None, now=None, out=sys.stdout):
    env = os.environ if env is None else env
    now = int(time.time()) if now is None else now
    try:
        used_since = job_start(env.get("JOB_START_EPOCH"), now)
        cache = cas_dir(env)
        with tempfile.TemporaryDirectory() as no_git:
            argv = [env.get("PIONC") or "pionc", "cache", "pack-ci", "--cache-dir", cache,
                    "--git-dir", no_git, "--used-since", str(used_since), "--drop-ssa", "--json"]
            run = subprocess.run(argv, stdout=subprocess.PIPE, text=True)
        print(run.stdout.strip(), file=out)
        if run.returncode != 0:
            raise PackError("pack-ci exited %d" % run.returncode)
        try:
            report = json.loads(run.stdout)
        except ValueError:
            raise PackError("pack-ci printed no JSON report")
        check_report(report, used_since)
    except PackError as err:
        print("pack-ci-cas: %s; not saving the CAS" % err, file=sys.stderr)
        return 1
    print("CAS %s -> %s" % (mb(report.get("before_bytes", 0)), mb(report["after_bytes"])), file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
