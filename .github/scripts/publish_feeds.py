"""Publish each platform from its authenticated public feed state."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

GITHUB_API = "https://api.github.com"
USER_AGENT = "mar-release/1.0"
REQUIRED = ("PION_RELEASE_ED25519_SEED", "PION_RELEASE_CONFIG", "PION_RELEASE_PUBKEY")
PREVIOUS_KEY = "PION_RELEASE_PREV_PUBKEY"
MANIFEST_LIMIT = 1024 * 1024
MAX_BUILD = 2**53 - 1


def configured(env):
    missing = [name for name in REQUIRED if not env.get(name)]
    if len(missing) == len(REQUIRED) and not env.get(PREVIOUS_KEY):
        return False
    if missing:
        raise ValueError("Incomplete update publishing configuration. Missing " + ", ".join(missing))
    return True


def public_base(config):
    if config.get("kind") != "mar" or config.get("channel") != "stable" or config.get("allow_http", False) is not False:
        raise ValueError("Release config must set kind=mar, channel=stable and HTTPS-only publishing")
    if config["backend"] == "github":
        # Match the channel release URL used by pion-release.
        base = config.get("download_base", "https://github.com").rstrip("/")
        tag = quote(config.get("release_tag", "latest-stable"), safe="")
        base = f"{base}/{config['owner']}/{config['repo']}/releases/download/{tag}"
    elif config["backend"] == "s3":
        base = config["public_base"]
    else:
        raise ValueError("Unsupported release backend")
    url = urlsplit(base)
    if url.scheme != "https" or not url.hostname or base.endswith("/") or "?" in base or "#" in base:
        raise ValueError("Expected an HTTPS public directory URL without a trailing slash")
    return base


def read_manifest(url):
    try:
        with urlopen(Request(url, headers={"Cache-Control": "no-cache", "User-Agent": USER_AGENT}), timeout=10) as response:
            if response.status != 200 or urlsplit(response.url).scheme != "https":
                raise ValueError("Expected an HTTP 200 manifest over HTTPS")
            body = response.read(MANIFEST_LIMIT + 1)
            if len(body) > MANIFEST_LIMIT:
                raise ValueError("Public manifest exceeds the size limit")
            return body
    except HTTPError as error:
        error.close()
        if error.code == 404 and urlsplit(error.url).scheme == "https":
            return None
        raise ValueError(f"Public manifest request failed (HTTP {error.code})") from error


def github_request(url, token, method="GET", payload=None):
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=10) as response:
            if urlsplit(response.url).scheme != "https":
                raise ValueError("Expected an HTTPS GitHub API response")
            raw = response.read()
            body = json.loads(raw) if raw else None
            return response.status, body
    except HTTPError as error:
        try:
            if error.url and urlsplit(error.url).scheme != "https":
                raise ValueError("Expected an HTTPS GitHub API response")
            raw = error.read() if error.fp is not None else b""
        finally:
            error.close()
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        return error.code, body


def check_release_mutable(release, tag):
    if not isinstance(release, dict):
        raise ValueError(f"GitHub release {tag} returned an unexpected response")
    if release.get("draft"):
        raise ValueError(f"GitHub release {tag} is a draft; publish it before updating feeds")
    if release.get("immutable"):
        raise ValueError(f"GitHub release {tag} is immutable; use a mutable prerelease tag")


def is_already_exists_error(body):
    if not isinstance(body, dict):
        return False
    errors = body.get("errors")
    if not isinstance(errors, list):
        return False
    return any(isinstance(item, dict) and item.get("code") == "already_exists" for item in errors)


def ensure_github_release(config, env):
    token = env.get("GH_TOKEN")
    if not token:
        raise ValueError("Missing GH_TOKEN for GitHub release creation")
    owner = quote(config["owner"], safe="")
    repo = quote(config["repo"], safe="")
    tag = config.get("release_tag", "latest-stable")
    if not isinstance(tag, str) or not tag:
        raise ValueError("Expected a non-empty release_tag")
    tag_url = f"{GITHUB_API}/repos/{owner}/{repo}/releases/tags/{quote(tag, safe='')}"
    status, body = github_request(tag_url, token)
    if status == 200:
        check_release_mutable(body, tag)
        return
    if status != 404:
        raise ValueError(f"GitHub release lookup for {tag} failed (HTTP {status})")

    payload = {
        "tag_name": tag,
        "name": tag,
        "prerelease": True,
        "draft": False,
        "make_latest": "false",
    }
    target = env.get("GITHUB_SHA")
    if target:
        payload["target_commitish"] = target
    create_url = f"{GITHUB_API}/repos/{owner}/{repo}/releases"
    status, body = github_request(create_url, token, method="POST", payload=payload)
    if status in (200, 201):
        check_release_mutable(body, tag)
        return
    if status == 422 and is_already_exists_error(body):
        status, body = github_request(tag_url, token)
        if status == 200:
            check_release_mutable(body, tag)
            return
        raise ValueError(f"GitHub release lookup for {tag} after create race failed (HTTP {status})")
    raise ValueError(f"GitHub release creation for {tag} failed (HTTP {status})")


def verify_manifest(body, platform, keys):
    outer = json.loads(body)
    envelope = outer["signed"]
    key = keys.get(envelope["key"])
    payload = base64.b64decode(envelope["release"], validate=True)
    signature = base64.b64decode(envelope["signature"], validate=True)
    if key is None or len(signature) != 64:
        raise ValueError("Untrusted manifest key or invalid signature")
    with TemporaryDirectory() as directory:
        scratch = Path(directory)
        # DER SubjectPublicKeyInfo header for a raw Ed25519 public key.
        (scratch / "key").write_bytes(bytes.fromhex("302a300506032b6570032100") + key)
        (scratch / "signature").write_bytes(signature)
        (scratch / "payload").write_bytes(payload)
        result = subprocess.run(
            ["openssl", "pkeyutl", "-verify", "-pubin", "-keyform", "DER", "-rawin",
             "-inkey", "key", "-sigfile", "signature", "-in", "payload"],
            cwd=scratch, capture_output=True,
        )
        if result.returncode:
            raise ValueError("Invalid manifest signature")
    signed = json.loads(payload)
    build = signed["build"]
    if (
        signed["kind"] != "mar" or signed["channel"] != "stable"
        or type(build) is not int or not 0 < build <= MAX_BUILD
        or type(outer["versionCode"]) is not int or outer["versionCode"] != build
        or not signed["file"].startswith(f"{platform}-{build}-")
        or not re.fullmatch(r"[a-f0-9]{64}", signed["sha256"])
        or any(outer[field] != signed[field] for field in ("version", "file", "sha256", "size"))
    ):
        raise ValueError("Signed manifest does not match the platform or public fields")
    return signed


def publish_feeds(publisher, raw, tag, build, env):
    config = json.loads(env["PION_RELEASE_CONFIG"])
    base = public_base(config)
    expected = env["PION_RELEASE_PUBKEY"]
    previous = env.get(PREVIOUS_KEY)
    keys = {}
    for value in (expected, previous) if previous else (expected,):
        key = base64.b64decode(value, validate=True)
        if len(key) != 32 or key in keys.values():
            raise ValueError("Update public keys must be distinct 32-byte Ed25519 keys")
        keys[hashlib.sha256(key).hexdigest()[:16]] = key

    if not 0 < build <= MAX_BUILD:
        raise ValueError("Build is outside the supported JSON integer range")
    archives = sorted(path for path in raw.iterdir() if path.is_file())
    if not archives:
        raise ValueError("No platform archives found")
    if config["backend"] == "github":
        ensure_github_release(config, env)
    version = tag.removeprefix("v")
    with TemporaryDirectory() as directory:
        scratch = Path(directory)
        config_path = scratch / "release.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        pending = []
        for archive in archives:
            platform = archive.name.removeprefix("mar-").removesuffix(".exe")
            os_name, arch = platform.split("-", 1)
            try:
                body = read_manifest(f"{base}/latest-{platform}.json")
                if body is not None:
                    live = verify_manifest(body, platform, keys)
                    if live["build"] > build:
                        raise ValueError(f"Live build {live['build']} is newer than build {build}")
                    if live["build"] == build:
                        with archive.open("rb") as stream:
                            digest = hashlib.file_digest(stream, "sha256").hexdigest()
                        if (
                            live["sha256"] != digest or live["size"] != archive.stat().st_size
                            or live["version"] != version or live["file"] != f"{platform}-{build}-{archive.name}"
                        ):
                            raise ValueError(f"Live build {build} identifies a different artifact")
                        print(f"Verified existing publication for {platform} (build {build})", flush=True)
                        continue
            except (OSError, KeyError, TypeError, ValueError) as error:
                raise ValueError(f"{platform}: {error}") from error
            pending.append((platform, os_name, arch, archive, body is None))

        if not pending:
            return

        def publish_one(item):
            platform, os_name, arch, archive, is_initial = item
            metadata = scratch / f"build-{platform}.json"
            metadata.write_text(json.dumps({"version": version, "build": build, "file": archive.name}), encoding="utf-8")
            command = [str(publisher), "publish", str(config_path), os_name, arch, str(metadata),
                       "--archive", str(archive), "--expected-pubkey", expected]
            if previous:
                command.extend(["--prev-pubkey", previous])
            if is_initial:
                command.append("--initial")
            else:
                command.extend(["--delta-mode", "binary", "--delta-deadline-sec", "15"])
            subprocess.run(command, env=env, check=True)

        failures = []
        with ThreadPoolExecutor(max_workers=min(5, len(pending))) as executor:
            futures = {executor.submit(publish_one, item): item[0] for item in pending}
            for future in as_completed(futures):
                platform = futures[future]
                try:
                    future.result()
                except subprocess.CalledProcessError as error:
                    failures.append(f"{platform}: publisher failed (exit {error.returncode})")
                except Exception as error:
                    failures.append(f"{platform}: {error}")
        if failures:
            raise ValueError("failed for " + "; ".join(sorted(failures)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("configured")
    publish = commands.add_parser("publish")
    publish.add_argument("publisher", type=Path)
    publish.add_argument("raw", type=Path)
    publish.add_argument("tag")
    publish.add_argument("build", type=int)
    args = parser.parse_args()
    try:
        ready = configured(os.environ)
        if args.command == "configured":
            print("true" if ready else "false")
        elif ready:
            publish_feeds(args.publisher, args.raw, args.tag, args.build, os.environ)
        else:
            raise ValueError("Update publishing is unconfigured")
    except (KeyError, TypeError, ValueError, OSError) as error:
        sys.exit(f"Update publishing: {error}")
    except subprocess.CalledProcessError as error:
        sys.exit(f"Update publisher failed (exit {error.returncode})")


if __name__ == "__main__":
    main()
