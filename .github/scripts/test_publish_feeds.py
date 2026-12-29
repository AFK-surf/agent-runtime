import base64
import hashlib
import io
import itertools
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import publish_feeds as feeds


class PublishFeedsTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.root = Path(folder)
        self.raw = self.root / "raw"
        self.raw.mkdir()
        self.public_key = self.make_key("current")
        self.previous_key = self.make_key("previous")
        self.env = {
            "PION_RELEASE_CONFIG": json.dumps(dict(
                kind="mar", channel="stable", backend="s3", public_base="https://updates.example.com/stable",
            )),
            "PION_RELEASE_ED25519_SEED": "test-seed",
            "PION_RELEASE_PUBKEY": self.public_key,
        }

    def make_key(self, name):
        path = self.root / name
        subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", path], check=True)
        der = subprocess.check_output(["openssl", "pkey", "-in", path, "-pubout", "-outform", "DER"])
        return base64.b64encode(der[-32:]).decode()

    def manifest(self, archive, *, build=42, artifact=None, key_name="current"):
        artifact = archive.read_bytes() if artifact is None else artifact
        platform = archive.name.removeprefix("mar-").removesuffix(".exe")
        signed = dict(kind="mar", channel="stable", version="1.2.3", build=build,
                      file=f"{platform}-{build}-{archive.name}", size=len(artifact),
                      sha256=hashlib.sha256(artifact).hexdigest())
        payload = json.dumps(signed, separators=(",", ":"), sort_keys=True).encode()
        with TemporaryDirectory() as directory:
            payload_path = Path(directory) / "payload"
            payload_path.write_bytes(payload)
            signature = subprocess.check_output(
                ["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", self.root / key_name, "-in", payload_path],
            )
        key = self.public_key if key_name == "current" else self.previous_key
        manifest = {field: signed[field] for field in ("file", "version", "sha256", "size")}
        manifest.update(versionCode=build, signed={
            "key": hashlib.sha256(base64.b64decode(key)).hexdigest()[:16],
            "release": base64.b64encode(payload).decode(),
            "signature": base64.b64encode(signature).decode(),
        })
        return json.dumps(manifest).encode()

    def archive(self, name):
        archive = self.raw / name
        archive.write_bytes(name.encode())
        return archive

    def publish(self):
        feeds.publish_feeds(Path("pion-release"), self.raw, "v1.2.3", 42, self.env)

    def test_empty_complete_and_partial_config(self):
        names = (*feeds.REQUIRED, feeds.PREVIOUS_KEY)
        for enabled in itertools.product((False, True), repeat=len(names)):
            env = {name: "configured" for name, present in zip(names, enabled) if present}
            with self.subTest(enabled=enabled):
                if all(enabled[:3]) or not any(enabled):
                    self.assertEqual(feeds.configured(env), all(enabled[:3]))
                else:
                    with self.assertRaisesRegex(ValueError, "Incomplete"):
                        feeds.configured(env)

    def test_retry_after_third_platform_fails(self):
        platforms = ("linux-aarch64", "linux-x86_64", "macos-aarch64", "windows-aarch64.exe", "windows-x86_64.exe")
        for name in platforms:
            self.archive(f"mar-{name}")
        live = {}
        attempts = []
        failed = []
        lock = threading.Lock()

        def publish(command, **kwargs):
            platform = f"{command[3]}-{command[4]}"
            self.assertIn("--initial", command)
            self.assertNotIn("--delta-mode", command)
            self.assertNotIn("--delta-deadline-sec", command)
            with lock:
                attempts.append(platform)
                should_fail = len(attempts) == 3
                if should_fail:
                    failed.append(platform)
            if should_fail:
                raise subprocess.CalledProcessError(1, command)
            archive = Path(command[command.index("--archive") + 1])
            manifest = self.manifest(archive)
            with lock:
                live[f"latest-{platform}.json"] = manifest

        real_run = subprocess.run

        def dispatch(command, **kwargs):
            if command[0] == "pion-release":
                return publish(command, **kwargs)
            return real_run(command, **kwargs)

        with patch.object(feeds, "read_manifest", side_effect=lambda url: live.get(url.rsplit("/", 1)[1])):
            with patch.object(feeds.subprocess, "run", side_effect=dispatch):
                with self.assertRaises(ValueError) as caught:
                    self.publish()
                self.assertEqual(len(attempts), 5)
                self.assertEqual(len(failed), 1)
                self.assertIn(failed[0], str(caught.exception))
                self.assertEqual(len(live), 4)
                self.publish()
        self.assertEqual(attempts[5:], failed)
        self.assertEqual(len(live), 5)

    def test_publishes_platforms_concurrently_with_isolated_metadata(self):
        platforms = ("linux-aarch64", "linux-x86_64", "macos-aarch64", "windows-aarch64.exe", "windows-x86_64.exe")
        for name in platforms:
            self.archive(f"mar-{name}")
        barrier = threading.Barrier(len(platforms), timeout=5)
        metadata_paths = {}
        metadata_contents = {}
        lock = threading.Lock()
        real_run = subprocess.run

        def dispatch(command, **kwargs):
            if command[0] != "pion-release":
                return real_run(command, **kwargs)
            platform = f"{command[3]}-{command[4]}"
            metadata_path = Path(command[5])
            barrier.wait()
            payload = json.loads(metadata_path.read_text(encoding="utf-8"))
            with lock:
                metadata_paths[platform] = metadata_path
                metadata_contents[platform] = payload

        with patch.object(feeds, "read_manifest", return_value=None):
            with patch.object(feeds.subprocess, "run", side_effect=dispatch):
                self.publish()

        expected_platforms = {name.removesuffix(".exe") for name in platforms}
        self.assertEqual(set(metadata_paths), expected_platforms)
        self.assertEqual(len({str(p) for p in metadata_paths.values()}), len(platforms))
        for name in platforms:
            platform = name.removesuffix(".exe")
            self.assertEqual(metadata_paths[platform].name, f"build-{platform}.json")
            self.assertEqual(metadata_contents[platform], {
                "version": "1.2.3",
                "build": 42,
                "file": f"mar-{name}",
            })

    def test_concurrent_platform_failure_fails_closed_and_reports_platform(self):
        platforms = ("linux-aarch64", "linux-x86_64", "macos-aarch64", "windows-aarch64.exe", "windows-x86_64.exe")
        for name in platforms:
            self.archive(f"mar-{name}")
        attempted = set()
        lock = threading.Lock()
        real_run = subprocess.run

        def dispatch(command, **kwargs):
            if command[0] != "pion-release":
                return real_run(command, **kwargs)
            platform = f"{command[3]}-{command[4]}"
            with lock:
                attempted.add(platform)
            if platform == "macos-aarch64":
                raise subprocess.CalledProcessError(1, command)

        with patch.object(feeds, "read_manifest", return_value=None):
            with patch.object(feeds.subprocess, "run", side_effect=dispatch):
                with self.assertRaisesRegex(ValueError, r"macos-aarch64.*exit 1"):
                    self.publish()

        self.assertEqual(attempted, {name.removesuffix(".exe") for name in platforms})

    def test_reject_same_build_with_different_bytes(self):
        archive = self.archive("mar-linux-x86_64")
        with patch.object(feeds, "read_manifest", return_value=self.manifest(archive, artifact=b"other")):
            with self.assertRaisesRegex(ValueError, "different artifact"):
                self.publish()

    def test_reject_tampered_signature_and_public_fields(self):
        archive = self.archive("mar-linux-x86_64")
        for field, value, error in (
            ("versionCode", 100, "public fields"),
            ("sha256", "0" * 64, "public fields"),
            ("signature", base64.b64encode(bytes(64)).decode(), "Invalid manifest signature"),
        ):
            with self.subTest(field=field):
                body = json.loads(self.manifest(archive))
                target = body["signed"] if field == "signature" else body
                target[field] = value
                with patch.object(feeds, "read_manifest", return_value=json.dumps(body).encode()):
                    with self.assertRaisesRegex(ValueError, error):
                        self.publish()

    def test_refuse_newer_live_build(self):
        archive = self.archive("mar-linux-x86_64")
        with patch.object(feeds, "read_manifest", return_value=self.manifest(archive, build=43)):
            with self.assertRaisesRegex(ValueError, "newer than build"):
                self.publish()

    def test_rotation_updates_older_manifest(self):
        archive = self.archive("mar-linux-x86_64")
        body = self.manifest(archive, build=41, key_name="previous")
        real_run = subprocess.run
        calls = []

        def dispatch(command, **kwargs):
            if command[0] == "pion-release":
                calls.append(command)
                return
            return real_run(command, **kwargs)

        with patch.object(feeds, "read_manifest", return_value=body):
            with patch.object(feeds.subprocess, "run", side_effect=dispatch):
                with self.assertRaisesRegex(ValueError, "Untrusted manifest key"):
                    self.publish()
                self.env[feeds.PREVIOUS_KEY] = self.previous_key
                self.publish()
        self.assertEqual(len(calls), 1)
        prev_idx = calls[0].index("--prev-pubkey")
        self.assertEqual(calls[0][prev_idx:prev_idx + 2], ["--prev-pubkey", self.previous_key])
        delta_idx = calls[0].index("--delta-mode")
        self.assertEqual(calls[0][delta_idx:delta_idx + 4], ["--delta-mode", "binary", "--delta-deadline-sec", "15"])
        self.assertNotIn("--initial", calls[0])

    def test_github_channel_url_matches_publisher(self):
        config = dict(backend="github", owner="example", repo="cli", kind="mar", channel="stable")
        self.assertEqual(
            feeds.public_base(config),
            "https://github.com/example/cli/releases/download/latest-stable",
        )
        config["release_tag"] = "stable-v2"
        self.assertEqual(
            feeds.public_base(config),
            "https://github.com/example/cli/releases/download/stable-v2",
        )

    def test_only_404_means_initial(self):
        url = "https://updates.example.com/latest-linux-x86_64.json"
        for code in (404, 503):
            with self.subTest(code=code):
                with patch.object(feeds, "urlopen", side_effect=HTTPError(url, code, "", None, None)) as open_manifest:
                    if code == 404:
                        self.assertIsNone(feeds.read_manifest(url))
                    else:
                        with self.assertRaisesRegex(ValueError, "HTTP 503"):
                            feeds.read_manifest(url)
                    self.assertEqual(open_manifest.call_args.args[0].get_header("User-agent"), "mar-release/1.0")

    def fake_response(self, url, status, payload):
        class Response:
            def __init__(self):
                self.url = url
                self.status = status

            def read(self):
                return json.dumps(payload).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        return Response()

    def test_ensure_github_release_creates_prerelease_on_404(self):
        config = dict(backend="github", owner="example", repo="cli", kind="mar", channel="stable")
        env = {"GH_TOKEN": "tok", "GITHUB_SHA": "abc123"}
        requests = []

        def fake_open(req, timeout=10):
            requests.append(req)
            if req.get_method() == "GET":
                raise HTTPError(req.full_url, 404, "Not Found", None, io.BytesIO(b'{"message":"Not Found"}'))
            return self.fake_response(req.full_url, 201, {"draft": False, "immutable": False})

        with patch.object(feeds, "urlopen", side_effect=fake_open):
            feeds.ensure_github_release(config, env)

        self.assertEqual(len(requests), 2)
        get_req, post_req = requests
        self.assertEqual(get_req.full_url, "https://api.github.com/repos/example/cli/releases/tags/latest-stable")
        self.assertEqual(get_req.get_method(), "GET")
        self.assertEqual(get_req.get_header("Authorization"), "Bearer tok")
        self.assertEqual(get_req.get_header("User-agent"), "mar-release/1.0")
        self.assertEqual(post_req.full_url, "https://api.github.com/repos/example/cli/releases")
        self.assertEqual(post_req.get_method(), "POST")
        self.assertEqual(post_req.get_header("Authorization"), "Bearer tok")
        self.assertEqual(post_req.get_header("User-agent"), "mar-release/1.0")
        self.assertEqual(json.loads(post_req.data.decode("utf-8")), {
            "tag_name": "latest-stable",
            "name": "latest-stable",
            "prerelease": True,
            "draft": False,
            "make_latest": "false",
            "target_commitish": "abc123",
        })

    def test_ensure_github_release_reuses_existing_release(self):
        config = dict(backend="github", owner="example", repo="cli", kind="mar", channel="stable", release_tag="stable-v2")
        env = {"GH_TOKEN": "tok"}
        requests = []

        def fake_open(req, timeout=10):
            requests.append(req)
            return self.fake_response(req.full_url, 200, {"draft": False, "immutable": False})

        with patch.object(feeds, "urlopen", side_effect=fake_open):
            feeds.ensure_github_release(config, env)

        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].full_url, "https://api.github.com/repos/example/cli/releases/tags/stable-v2")
        self.assertEqual(requests[0].get_method(), "GET")

    def test_ensure_github_release_rejects_draft_and_immutable(self):
        config = dict(backend="github", owner="example", repo="cli", kind="mar", channel="stable")
        env = {"GH_TOKEN": "tok"}
        for payload, error in (
            ({"draft": True, "immutable": False}, "draft"),
            ({"draft": False, "immutable": True}, "immutable"),
        ):
            with self.subTest(payload=payload):
                with patch.object(feeds, "urlopen", return_value=self.fake_response(
                    "https://api.github.com/repos/example/cli/releases/tags/latest-stable", 200, payload,
                )):
                    with self.assertRaisesRegex(ValueError, error):
                        feeds.ensure_github_release(config, env)

    def test_ensure_github_release_retries_after_422_already_exists(self):
        config = dict(backend="github", owner="example", repo="cli", kind="mar", channel="stable")
        env = {"GH_TOKEN": "tok"}
        methods = []

        def fake_open(req, timeout=10):
            methods.append(req.get_method())
            if len(methods) == 1:
                raise HTTPError(req.full_url, 404, "Not Found", None, io.BytesIO(b"{}"))
            if len(methods) == 2:
                body = json.dumps({"errors": [{"code": "already_exists"}]}).encode("utf-8")
                raise HTTPError(req.full_url, 422, "Unprocessable", None, io.BytesIO(body))
            return self.fake_response(req.full_url, 200, {"draft": False, "immutable": False})

        with patch.object(feeds, "urlopen", side_effect=fake_open):
            feeds.ensure_github_release(config, env)
        self.assertEqual(methods, ["GET", "POST", "GET"])

        # Re-GET after 422 returning immutable must fail closed.
        methods.clear()

        def fake_open_immutable(req, timeout=10):
            methods.append(req.get_method())
            if len(methods) == 1:
                raise HTTPError(req.full_url, 404, "Not Found", None, io.BytesIO(b"{}"))
            if len(methods) == 2:
                body = json.dumps({"errors": [{"code": "already_exists"}]}).encode("utf-8")
                raise HTTPError(req.full_url, 422, "Unprocessable", None, io.BytesIO(body))
            return self.fake_response(req.full_url, 200, {"draft": False, "immutable": True})

        with patch.object(feeds, "urlopen", side_effect=fake_open_immutable):
            with self.assertRaisesRegex(ValueError, "immutable"):
                feeds.ensure_github_release(config, env)
        self.assertEqual(methods, ["GET", "POST", "GET"])

    def test_ensure_github_release_runs_before_publisher(self):
        platforms = ("linux-aarch64", "linux-x86_64", "macos-aarch64", "windows-aarch64.exe", "windows-x86_64.exe")
        for name in platforms:
            self.archive(f"mar-{name}")
        config = dict(backend="github", owner="example", repo="cli", kind="mar", channel="stable")
        self.env["PION_RELEASE_CONFIG"] = json.dumps(config)
        self.env["GH_TOKEN"] = "tok"
        events = []
        lock = threading.Lock()
        barrier = threading.Barrier(len(platforms), timeout=5)

        def fake_ensure(cfg, env):
            with lock:
                events.append("ensure")
            self.assertEqual(cfg, config)

        real_run = subprocess.run

        def dispatch(command, **kwargs):
            if command[0] == "pion-release":
                barrier.wait()
                with lock:
                    events.append("publish")
                return
            return real_run(command, **kwargs)

        with patch.object(feeds, "ensure_github_release", side_effect=fake_ensure):
            with patch.object(feeds, "read_manifest", return_value=None):
                with patch.object(feeds.subprocess, "run", side_effect=dispatch):
                    self.publish()
        self.assertEqual(events, ["ensure", *(["publish"] * len(platforms))])

    def test_ensure_github_release_requires_gh_token(self):
        config = dict(backend="github", owner="example", repo="cli", kind="mar", channel="stable")
        with self.assertRaisesRegex(ValueError, "GH_TOKEN"):
            feeds.ensure_github_release(config, {})


if __name__ == "__main__":
    unittest.main()
