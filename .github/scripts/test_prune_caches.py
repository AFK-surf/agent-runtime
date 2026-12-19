#!/usr/bin/env python3
"""Offline, deterministic tests for prune_caches.py (stdlib unittest)."""

import io
import json
import os
import sys
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import prune_caches as pc  # noqa: E402

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
MB = 1024 * 1024
GIB = pc.GIB


def iso(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


_next_id = [0]


def cache(key, ref=pc.MAIN_REF, size=100 * MB, created=60, accessed=None):
    _next_id[0] += 1
    return {
        "id": _next_id[0],
        "key": key,
        "ref": ref,
        "size_in_bytes": size,
        "created_at": iso(created),
        "last_accessed_at": iso(created if accessed is None else accessed),
    }


def ids(doomed):
    return sorted(c["id"] for c, _ in doomed)


def always_open(_n):
    return True


class FakeClient:
    def __init__(self, caches, open_prs=(), gone=()):
        self.caches = caches
        self.open_prs = set(open_prs)
        self.gone = set(gone)
        self.deleted = []

    def list_caches(self):
        return list(self.caches)

    def pr_is_open(self, n):
        return n in self.open_prs

    def delete_cache(self, cache_id):
        self.deleted.append(cache_id)
        return cache_id not in self.gone


class Rule1Test(unittest.TestCase):
    def test_keeps_newest_two_per_family_and_drops_idle_rest(self):
        a = cache("pion-git-v1-aaa", created=300)
        b = cache("pion-git-v1-bbb", created=200)
        c = cache("pion-git-v1-ccc", created=100)
        d = cache("pion-git-darwin-v1-ddd", created=300)
        doomed = pc.plan([a, b, c, d], NOW, always_open)
        self.assertEqual(ids(doomed), [a["id"]])
        self.assertTrue(doomed[0][1].startswith("rule1"))

    def test_families_are_separate_even_when_one_prefix_extends_another(self):
        caches = [cache("pion-git-v1-x%d" % i, created=100 + i) for i in range(2)]
        caches += [cache("pion-git-darwin-v1-y%d" % i, created=100 + i) for i in range(2)]
        self.assertEqual(pc.plan(caches, NOW, always_open), [])

    def test_recently_accessed_old_entry_is_protected_for_grace_period(self):
        old = cache("pion-cas-linux-x64-v1-old", created=500, accessed=5)
        mid = cache("pion-cas-linux-x64-v1-mid", created=400)
        new = cache("pion-cas-linux-x64-v1-new", created=300)
        self.assertEqual(pc.plan([old, mid, new], NOW, always_open), [])
        old["last_accessed_at"] = iso(15)
        self.assertEqual(ids(pc.plan([old, mid, new], NOW, always_open)), [old["id"]])

    def test_over_soft_limit_drops_old_entries_immediately(self):
        old = cache("pion-cas-darwin-arm64-v1-old", created=500, accessed=1, size=3 * GIB)
        mid = cache("pion-cas-darwin-arm64-v1-mid", created=400, size=2 * GIB)
        new = cache("pion-cas-darwin-arm64-v1-new", created=300, size=int(1.5 * GIB))
        doomed = pc.plan([old, mid, new], NOW, always_open)
        self.assertEqual(ids(doomed), [old["id"]])
        self.assertIn("soft limit", doomed[0][1])


class Rule2Test(unittest.TestCase):
    def test_closed_pr_dropped_open_pr_kept(self):
        closed = cache("pion-git-v1-a", ref="refs/pull/7/merge", accessed=1)
        opened = cache("pion-git-v1-b", ref="refs/pull/8/merge", accessed=1)
        doomed = pc.plan([closed, opened], NOW, lambda n: n == 8)
        self.assertEqual(ids(doomed), [closed["id"]])
        self.assertIn("PR #7", doomed[0][1])

    def test_open_pr_idle_over_24h_dropped(self):
        stale = cache("pion-git-v1-a", ref="refs/pull/8/merge", created=2000, accessed=24 * 60)
        fresh = cache("pion-git-v1-b", ref="refs/pull/8/merge", created=2000, accessed=24 * 60 - 1)
        self.assertEqual(ids(pc.plan([stale, fresh], NOW, always_open)), [stale["id"]])

    def test_other_branch_dropped_only_when_stale(self):
        stale = cache("custom-x", ref="refs/heads/topic", created=3000, accessed=2000)
        fresh = cache("custom-y", ref="refs/heads/topic", created=3000, accessed=10)
        self.assertEqual(ids(pc.plan([stale, fresh], NOW, always_open)), [stale["id"]])


class Rule3Test(unittest.TestCase):
    def test_hard_limit_evicts_lru_but_keeps_newest_per_family(self):
        caches = []
        for fam in ("pion-cas-linux-x64-v1-", "pion-cas-darwin-arm64-v1-"):
            # Exactly two per family, so rule 1 deletes nothing even at 8 GiB.
            caches.append(cache(fam + "new", created=10, accessed=1, size=2 * GIB))
            caches.append(cache(fam + "old", created=20, accessed=2, size=2 * GIB))
        doomed = pc.plan(caches, NOW, always_open)
        newest = {c["id"] for c in caches if c["key"].endswith("new")}
        self.assertTrue(newest.isdisjoint(ids(doomed)))
        self.assertEqual(len(doomed), 1)  # 8 GiB -> 6 GiB after one eviction
        self.assertTrue(doomed[0][1].startswith("rule3"))

    def test_hard_limit_never_empties_a_family(self):
        caches = [cache(p + "only", created=10, accessed=1, size=2 * GIB) for p in pc.KNOWN_PREFIXES[:5]]
        out = io.StringIO()
        doomed = pc.run(FakeClient(caches), NOW, dry_run=False, out=out)
        self.assertEqual(doomed, [])
        self.assertIn("warning", out.getvalue())

    def test_hard_limit_evicts_least_recently_accessed_first(self):
        main_new = cache("pion-git-v1-new", created=10, accessed=1, size=3 * GIB)
        main_old = cache("pion-git-v1-old", created=20, accessed=3, size=3 * GIB)
        pr = cache("pion-git-v1-pr", ref="refs/pull/9/merge", created=30, accessed=5, size=2 * GIB)
        doomed = pc.plan([main_new, main_old, pr], NOW, always_open)
        self.assertEqual(ids(doomed), [pr["id"]])


class UnknownPrefixTest(unittest.TestCase):
    def test_unknown_main_caches_never_deleted(self):
        caches = [cache("something-else-%d" % i, created=1000 + i, accessed=1000, size=2 * GIB) for i in range(5)]
        self.assertEqual(pc.plan(caches, NOW, always_open), [])

    def test_family_of(self):
        self.assertEqual(pc.family_of("pion-git-darwin-v1-x"), "pion-git-darwin-v1-")
        self.assertEqual(pc.family_of("pion-git-v1-x"), "pion-git-v1-")
        self.assertEqual(pc.family_of("pion-git-windows-x64-v1-x"), "pion-git-windows-x64-v1-")
        self.assertEqual(pc.family_of("pion-cas-windows-arm64-v1-x"), "pion-cas-windows-arm64-v1-")
        self.assertEqual(pc.family_of("msys2-ucrt64-v1-x"), "msys2-ucrt64-v1-")
        self.assertEqual(pc.family_of("msys2-clangarm64-v1-x"), "msys2-clangarm64-v1-")
        self.assertIsNone(pc.family_of("pion-git-v2-x"))


class WindowsFamilyTest(unittest.TestCase):
    PREFIXES = (
        "pion-cas-windows-x64-v1-",
        "pion-cas-windows-arm64-v1-",
        "pion-git-windows-x64-v1-",
        "pion-git-windows-arm64-v1-",
        "msys2-ucrt64-v1-",
        "msys2-clangarm64-v1-",
    )

    def test_windows_families_are_known(self):
        for prefix in self.PREFIXES:
            self.assertIn(prefix, pc.KNOWN_PREFIXES)

    def test_windows_families_keep_newest_two_each(self):
        caches = {}
        for prefix in self.PREFIXES:
            caches[prefix] = [cache(prefix + str(i), created=300 - 100 * i) for i in range(3)]
        doomed = pc.plan([c for group in caches.values() for c in group], NOW, always_open)
        self.assertEqual(ids(doomed), sorted(group[0]["id"] for group in caches.values()))
        self.assertTrue(all(reason.startswith("rule1") for _, reason in doomed))

    def test_windows_cas_evicted_over_hard_limit_but_newest_kept(self):
        fam = "pion-cas-windows-x64-v1-"
        new = cache(fam + "new", created=10, accessed=1, size=3 * GIB)
        old = cache(fam + "old", created=20, accessed=2, size=3 * GIB)
        arm = cache("pion-cas-windows-arm64-v1-only", created=30, accessed=3, size=2 * GIB)
        doomed = pc.plan([new, old, arm], NOW, always_open)
        self.assertEqual(ids(doomed), [old["id"]])
        self.assertTrue(doomed[0][1].startswith("rule3"))


class RunTest(unittest.TestCase):
    def test_empty_list(self):
        out = io.StringIO()
        client = FakeClient([])
        self.assertEqual(pc.run(client, NOW, dry_run=False, out=out), [])
        self.assertEqual(client.deleted, [])
        self.assertIn("before: 0 caches, 0.0 MB", out.getvalue())
        self.assertIn("after: 0 caches, 0.0 MB", out.getvalue())

    def test_dry_run_deletes_nothing(self):
        caches = [cache("pion-git-v1-%d" % i, created=100 + i) for i in range(3)]
        out = io.StringIO()
        client = FakeClient(caches)
        doomed = pc.run(client, NOW, dry_run=True, out=out)
        self.assertEqual(len(doomed), 1)
        self.assertEqual(client.deleted, [])
        self.assertIn("would delete", out.getvalue())
        self.assertIn("after (dry run): 2 caches", out.getvalue())

    def test_already_gone_is_reported_not_fatal(self):
        caches = [cache("pion-git-v1-%d" % i, created=100 + i) for i in range(3)]
        victim = caches[2]["id"]
        out = io.StringIO()
        client = FakeClient(caches, gone={victim})
        pc.run(client, NOW, dry_run=False, out=out)
        self.assertEqual(client.deleted, [victim])
        self.assertIn("already gone", out.getvalue())


class _Resp:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code):
    return urllib.error.HTTPError("https://example.invalid", code, "x", {}, io.BytesIO(b""))


class GitHubClientTest(unittest.TestCase):
    def test_pagination_reads_all_pages(self):
        pages = [
            {"actions_caches": [{"id": i} for i in range(100)]},
            {"actions_caches": [{"id": 100}]},
        ]
        urls = []

        def fake(req, timeout):
            urls.append(req.full_url)
            return _Resp(json.dumps(pages[len(urls) - 1]).encode())

        with mock.patch("urllib.request.urlopen", fake):
            caches = pc.GitHub("o/r", "t").list_caches()
        self.assertEqual(len(caches), 101)
        self.assertIn("per_page=100&page=2", urls[1])

    def test_delete_404_and_422_are_idempotent(self):
        for code in (404, 422):
            with mock.patch("urllib.request.urlopen", side_effect=http_error(code)):
                self.assertFalse(pc.GitHub("o/r", "t").delete_cache(1))
        with mock.patch("urllib.request.urlopen", side_effect=http_error(500)):
            with self.assertRaises(urllib.error.HTTPError):
                pc.GitHub("o/r", "t").delete_cache(1)
        with mock.patch("urllib.request.urlopen", return_value=_Resp(b"")):
            self.assertTrue(pc.GitHub("o/r", "t").delete_cache(1))

    def test_pr_state_cached_and_missing_pr_is_closed(self):
        calls = []

        def fake(req, timeout):
            calls.append(req.full_url)
            if req.full_url.endswith("/pulls/1"):
                return _Resp(b'{"state": "open"}')
            raise http_error(404)

        with mock.patch("urllib.request.urlopen", fake):
            gh = pc.GitHub("o/r", "t")
            self.assertTrue(gh.pr_is_open(1))
            self.assertTrue(gh.pr_is_open(1))
            self.assertFalse(gh.pr_is_open(2))
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
