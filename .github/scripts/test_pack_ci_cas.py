#!/usr/bin/env python3
"""Offline, deterministic tests for pack_ci_cas.py (stdlib unittest, POSIX fake pionc)."""

import io
import json
import os
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pack_ci_cas as pk  # noqa: E402

NOW = 1797332447
START = NOW - 120


def report(**over):
    r = {
        "ok": True, "action": "pack-ci", "cache_dir": "/cas", "git_dir": "/no-git",
        "before_bytes": 122055507, "after_bytes": 72915535, "removed_files": 394,
        "used_since": START,
        "working_set": {"kept_entries": 321, "kept_bytes": 72886987, "removed_entries": 122, "removed_bytes": 49129001},
        "max_mb": None, "evicted_entries": 0, "failed_evictions": 0,
        "kept_git_revs": 0, "pruned_git_revs": 0, "git_busy_skipped": 0,
    }
    r.update(over)
    return r


class JobStartTest(unittest.TestCase):
    def test_accepts_recent_past_and_small_clock_skew(self):
        self.assertEqual(pk.job_start(str(START), NOW), START)
        self.assertEqual(pk.job_start(" %d\n" % (NOW + 60), NOW), NOW + 60)

    def test_rejects_unusable_values(self):
        for bad in (None, "", "  ", "0", "-5", "12.5", "1e9", "abc", "\u0661\u0662", "9" * 31,
                    str(pk.MIN_EPOCH - 1), str(NOW + 61), str(NOW + 3600)):
            with self.assertRaises(pk.PackError, msg=repr(bad)):
                pk.job_start(bad, NOW)


class CasDirTest(unittest.TestCase):
    def test_prefers_pion_cache_dir_then_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            custom = os.path.join(tmp, "custom")
            home_cas = os.path.join(tmp, "home", ".cache", "pion", "cas")
            for d in (custom, home_cas):
                os.makedirs(d)
                open(os.path.join(d, "index.tsv"), "w").close()
            self.assertEqual(pk.cas_dir({"PION_CACHE_DIR": custom, "HOME": tmp + "/home"}), custom)
            self.assertEqual(pk.cas_dir({"PION_CACHE_DIR": "", "HOME": tmp + "/home"}), home_cas)

    def test_rejects_missing_empty_or_unset(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(pk.PackError):
                pk.cas_dir({"PION_CACHE_DIR": os.path.join(tmp, "missing")})
            with self.assertRaises(pk.PackError):
                pk.cas_dir({"PION_CACHE_DIR": tmp})  # exists but empty
            with self.assertRaises(pk.PackError):
                pk.cas_dir({})


class CheckReportTest(unittest.TestCase):
    def test_accepts_real_report(self):
        pk.check_report(report(), START)

    def test_rejects_failures_anywhere(self):
        cases = [
            report(ok=False),
            {"ok": "true"},
            [],
            report(failed_evictions=1),
            report(working_set={"kept_entries": 1, "failed_evictions": 2}),
            report(prune={"steps": [{"failed_evictions": 1}]}),
            report(errors=["unlink bin/x: permission denied"]),
            report(error="boom"),
            report(used_since=START + 1),
            report(cache_dir=""),
            report(after_bytes=0),
            report(after_bytes=None),
        ]
        for r in cases:
            with self.assertRaises(pk.PackError, msg=json.dumps(r)):
                pk.check_report(r, START)

    def test_empty_errors_and_zero_counts_pass(self):
        pk.check_report(report(errors=[], error=None, working_set={"failed_evictions": 0}), START)


@unittest.skipIf(os.name == "nt", "the fake pionc is a POSIX shell script")
class MainTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = self.tmp.name
        self.cas = os.path.join(t, "cas")
        os.makedirs(self.cas)
        open(os.path.join(self.cas, "index.tsv"), "w").close()
        self.calls = os.path.join(t, "calls")
        self.reply = os.path.join(t, "reply.json")
        self.pionc = os.path.join(t, "pionc")
        with open(self.pionc, "w") as f:
            f.write('#!/bin/sh\necho "$@" >> "%s"\ncat "%s"\nexit "$(cat "%s.exit")"\n' % (self.calls, self.reply, self.reply))
        os.chmod(self.pionc, os.stat(self.pionc).st_mode | stat.S_IXUSR)

    def run_main(self, reply, exit_code=0, **env):
        with open(self.reply, "w") as f:
            f.write(json.dumps(reply) if not isinstance(reply, str) else reply)
        with open(self.reply + ".exit", "w") as f:
            f.write(str(exit_code))
        base = {"PIONC": self.pionc, "PION_CACHE_DIR": self.cas, "JOB_START_EPOCH": str(START)}
        base.update(env)
        return pk.main(base, NOW, out=io.StringIO())

    def calls_made(self):
        if not os.path.exists(self.calls):
            return []
        with open(self.calls) as f:
            return f.read().splitlines()

    def test_success_passes_the_exact_arguments(self):
        self.assertEqual(self.run_main(report()), 0)
        (call,) = self.calls_made()
        self.assertEqual(call.split(), ["cache", "pack-ci", "--cache-dir", self.cas, "--git-dir",
                                        call.split()[5], "--used-since", str(START), "--drop-ssa", "--json"])
        self.assertNotIn("--drop-bin", call)
        self.assertNotIn("--drop-testbin", call)

    def test_bad_epoch_or_cas_never_runs_pionc(self):
        for env in ({"JOB_START_EPOCH": "9" * 31}, {"JOB_START_EPOCH": str(NOW + 3600)},
                    {"JOB_START_EPOCH": "0"}, {"JOB_START_EPOCH": ""},
                    {"PION_CACHE_DIR": os.path.join(self.tmp.name, "missing")}):
            self.assertEqual(self.run_main(report(), **env), 1, env)
        self.assertEqual(self.calls_made(), [])

    def test_failed_evictions_nonzero_exit_and_bad_output_fail(self):
        self.assertEqual(self.run_main(report(failed_evictions=1)), 1)
        self.assertEqual(self.run_main(report(), exit_code=1), 1)
        self.assertEqual(self.run_main("not json"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
