import base64
import hashlib
import itertools
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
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
        payload_path = self.root / "payload"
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
        for name in ("linux-aarch64", "linux-x86_64", "macos-aarch64", "windows-aarch64.exe", "windows-x86_64.exe"):
            self.archive(f"mar-{name}")
        live = {}
        attempts = []

        def publish(command, **kwargs):
            platform = f"{command[3]}-{command[4]}"
            self.assertIn("--initial", command)
            attempts.append(platform)
            if len(attempts) == 3:
                raise subprocess.CalledProcessError(1, command)
            archive = Path(command[command.index("--archive") + 1])
            live[f"latest-{platform}.json"] = self.manifest(archive)

        real_run = subprocess.run

        def dispatch(command, **kwargs):
            if command[0] == "pion-release":
                return publish(command, **kwargs)
            return real_run(command, **kwargs)

        with patch.object(feeds, "read_manifest", side_effect=lambda url: live.get(url.rsplit("/", 1)[1])):
            with patch.object(feeds.subprocess, "run", side_effect=dispatch):
                with self.assertRaises(subprocess.CalledProcessError):
                    self.publish()
                self.assertEqual(attempts, ["linux-aarch64", "linux-x86_64", "macos-aarch64"])
                self.publish()
        self.assertEqual(attempts[3:], ["macos-aarch64", "windows-aarch64", "windows-x86_64"])
        self.assertEqual(len(live), 5)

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
        self.assertEqual(calls[0][-2:], ["--prev-pubkey", self.previous_key])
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


if __name__ == "__main__":
    unittest.main()
