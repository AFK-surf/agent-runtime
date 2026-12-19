#!/usr/bin/env python3
"""Prune GitHub Actions caches for this repository (stdlib only).

Rules, applied in order to the full cache list:

1. Main-branch family dedupe: caches on refs/heads/main whose key starts with a
   known family prefix keep the newest KEEP_PER_GROUP entries by created_at.
   Older entries are deleted once idle for IDLE_GRACE, or immediately while the
   total exceeds SOFT_LIMIT.
2. Other refs: refs/pull/N/* caches go once PR N is closed or merged; any
   non-main cache goes once it has not been accessed for STALE_AFTER.
3. Hard watermark: while the remaining total exceeds HARD_LIMIT, evict the
   least recently accessed remaining candidates. The newest entry of every
   known family on main is never a candidate, nor is any unknown-prefix cache
   on main.

DELETE answers of 404 or 422 count as already gone, so concurrent runs are safe.
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

MAIN_REF = "refs/heads/main"

# Every cache key prefix written or read by .github/workflows/ci.yml,
# release.yml, and .github/actions/windows-pion/action.yml. The linux-arm64 and
# windows-arm64 families are only restored by release.yml today.
KNOWN_PREFIXES = (
    "pion-cas-linux-x64-v1-",
    "pion-cas-linux-arm64-v1-",
    "pion-cas-darwin-arm64-v1-",
    "pion-cas-windows-x64-v1-",
    "pion-cas-windows-arm64-v1-",
    "pion-git-v1-",
    "pion-git-darwin-v1-",
    "pion-git-windows-x64-v1-",
    "pion-git-windows-arm64-v1-",
    "pion-toolchain-linux-x64-v1-",
    "pion-toolchain-linux-arm64-v1-",
    "pion-toolchain-darwin-arm64-v1-",
    "msys2-ucrt64-v1-",
    "msys2-clangarm64-v1-",
)

KEEP_PER_GROUP = 2
IDLE_GRACE = timedelta(minutes=15)
STALE_AFTER = timedelta(hours=24)
GIB = 1024 ** 3
SOFT_LIMIT = 6 * GIB
HARD_LIMIT = 7 * GIB


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def family_of(key):
    for prefix in sorted(KNOWN_PREFIXES, key=len, reverse=True):
        if key.startswith(prefix):
            return prefix
    return None


def pr_number(ref):
    parts = ref.split("/")
    if len(parts) >= 3 and parts[0] == "refs" and parts[1] == "pull" and parts[2].isdigit():
        return int(parts[2])
    return None


def minutes(delta):
    return "%dm" % (delta.total_seconds() // 60)


def total_size(caches):
    return sum(c["size_in_bytes"] for c in caches)


def plan(caches, now, pr_is_open):
    """Return a list of (cache, reason) to delete. pr_is_open(n) -> bool."""
    doomed = {}
    over_soft = total_size(caches) > SOFT_LIMIT

    # Rule 1.
    families = {}
    for c in caches:
        fam = family_of(c["key"])
        if c["ref"] == MAIN_REF and fam is not None:
            families.setdefault(fam, []).append(c)
    protected = set()
    for fam, members in families.items():
        members.sort(key=lambda c: (parse_time(c["created_at"]), c["id"]), reverse=True)
        protected.add(members[0]["id"])
        for c in members[KEEP_PER_GROUP:]:
            idle = now - parse_time(c["last_accessed_at"])
            if over_soft:
                doomed[c["id"]] = (c, "rule1: main %s beyond newest %d, total over soft limit" % (fam, KEEP_PER_GROUP))
            elif idle >= IDLE_GRACE:
                doomed[c["id"]] = (c, "rule1: main %s beyond newest %d, idle %s" % (fam, KEEP_PER_GROUP, minutes(idle)))

    # Rule 2.
    for c in caches:
        if c["ref"] == MAIN_REF or c["id"] in doomed:
            continue
        idle = now - parse_time(c["last_accessed_at"])
        n = pr_number(c["ref"])
        if n is not None and not pr_is_open(n):
            doomed[c["id"]] = (c, "rule2: PR #%d closed" % n)
        elif idle >= STALE_AFTER:
            doomed[c["id"]] = (c, "rule2: %s idle %s" % (c["ref"], minutes(idle)))

    # Rule 3.
    remaining = [c for c in caches if c["id"] not in doomed]
    total = total_size(remaining)
    if total > HARD_LIMIT:
        candidates = [
            c for c in remaining
            if c["id"] not in protected
            and not (c["ref"] == MAIN_REF and family_of(c["key"]) is None)
        ]
        candidates.sort(key=lambda c: (parse_time(c["last_accessed_at"]), c["id"]))
        for c in candidates:
            if total <= HARD_LIMIT:
                break
            doomed[c["id"]] = (c, "rule3: total over hard limit")
            total -= c["size_in_bytes"]

    return list(doomed.values())


class GitHub:
    def __init__(self, repo, token, api="https://api.github.com"):
        self.repo = repo
        self.token = token
        self.api = api.rstrip("/")
        self._pr_open = {}

    def _request(self, method, path):
        req = urllib.request.Request(self.api + path, method=method)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("Authorization", "Bearer " + self.token)
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", "cache-prune")
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
        return json.loads(body) if body else None

    def list_caches(self):
        caches = []
        page = 1
        while True:
            data = self._request("GET", "/repos/%s/actions/caches?per_page=100&page=%d" % (self.repo, page))
            batch = data.get("actions_caches", [])
            caches.extend(batch)
            if len(batch) < 100:
                return caches
            page += 1

    def pr_is_open(self, number):
        if number not in self._pr_open:
            try:
                pr = self._request("GET", "/repos/%s/pulls/%d" % (self.repo, number))
                self._pr_open[number] = pr.get("state") == "open"
            except urllib.error.HTTPError as err:
                if err.code != 404:
                    raise
                self._pr_open[number] = False
        return self._pr_open[number]

    def delete_cache(self, cache_id):
        """Return True if deleted now, False if it was already gone."""
        try:
            self._request("DELETE", "/repos/%s/actions/caches/%d" % (self.repo, cache_id))
            return True
        except urllib.error.HTTPError as err:
            if err.code in (404, 422):
                return False
            raise


def mb(n):
    return "%.1f MB" % (n / 1048576.0)


def run(client, now, dry_run, out=sys.stdout):
    caches = client.list_caches()
    before = total_size(caches)
    print("before: %d caches, %s" % (len(caches), mb(before)), file=out)
    doomed = plan(caches, now, client.pr_is_open)
    for c, reason in sorted(doomed, key=lambda d: d[0]["id"]):
        tag = "would delete" if dry_run else "delete"
        print("%s #%d %s (%s, %s): %s" % (tag, c["id"], c["key"], c["ref"], mb(c["size_in_bytes"]), reason), file=out)
        if not dry_run and not client.delete_cache(c["id"]):
            print("  already gone", file=out)
    after = before - sum(c["size_in_bytes"] for c, _ in doomed)
    label = "after (dry run)" if dry_run else "after"
    print("%s: %d caches, %s (removed %d, %s)" % (label, len(caches) - len(doomed), mb(after), len(doomed), mb(before - after)), file=out)
    if after > HARD_LIMIT:
        print("warning: still over %s; the protected caches alone exceed it" % mb(HARD_LIMIT), file=out)
    return doomed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print the plan without deleting")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    args = parser.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN", "")
    if not args.repo or not token:
        parser.error("GITHUB_REPOSITORY (or --repo) and GITHUB_TOKEN are required")
    dry_run = args.dry_run or os.environ.get("DRY_RUN", "") in ("1", "true")
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    run(GitHub(args.repo, token, api), datetime.now(timezone.utc), dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
