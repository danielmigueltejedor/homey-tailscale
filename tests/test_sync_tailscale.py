import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import sync_tailscale


class SyncTailscaleTests(unittest.TestCase):
    def test_stable_version_rules(self):
        self.assertEqual(sync_tailscale.checked_stable_version("v1.104.2"), "1.104.2")
        self.assertEqual(sync_tailscale.checked_stable_version("1.106.4"), "1.106.4")
        for bad in ("v1.105.1", "v1.104.2-rc1", "unstable-v1.105.3", "../1.104.2"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sync_tailscale.checked_stable_version(bad)

    def test_parse_stable_index(self):
        payload = {
            "TarballsVersion": "1.106.4",
            "Tarballs": {"arm64": "tailscale_1.106.4_arm64.tgz"},
        }
        self.assertEqual(sync_tailscale.parse_stable_index(payload), "1.106.4")

        for bad in (
            {},
            {"TarballsVersion": "1.105.1", "Tarballs": {"arm64": "tailscale_1.105.1_arm64.tgz"}},
            {"TarballsVersion": "1.106.4", "Tarballs": {"arm64": "tailscale_1.106.2_arm64.tgz"}},
            {"TarballsVersion": "1.106.4", "Tarballs": {}},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sync_tailscale.parse_stable_index(bad)

    def test_get_latest_stable_falls_back_to_github(self):
        with patch.object(sync_tailscale, "_get_latest_from_pkgs", side_effect=urllib.error.URLError("offline")), \
                patch.object(sync_tailscale, "_get_latest_from_github", return_value="1.106.4") as gh:
            self.assertEqual(sync_tailscale.get_latest_stable(), "1.106.4")
            gh.assert_called_once()

    def test_parse_and_verify_sha256(self):
        data = b"tailscale-archive-bytes"
        digest = hashlib.sha256(data).hexdigest()
        self.assertEqual(sync_tailscale.parse_sha256(digest.upper() + "  tailscale_1.106.4_arm64.tgz\n"), digest)
        self.assertEqual(sync_tailscale.verify_sha256(data, digest), digest)

        with self.assertRaises(ValueError):
            sync_tailscale.verify_sha256(data, "0" * 64)
        for bad in ("", "not-a-hash", "a" * 63, "z" * 64):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sync_tailscale.parse_sha256(bad)

    def test_extract_only_expected_aarch64_binaries(self):
        version = "1.106.4"
        payload = b"\x7fELF\x02\x01" + bytes(12) + b"\xb7\x00" + bytes(1_000_000)
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            for name in ("tailscale", "tailscaled"):
                info = tarfile.TarInfo(f"tailscale_{version}_arm64/{name}")
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
        extracted = sync_tailscale.binaries_from_tarball(buffer.getvalue(), version)
        self.assertEqual(extracted, {"tailscale": payload, "tailscaled": payload})

    def test_reject_wrong_architecture(self):
        version = "1.106.4"
        payload = b"\x7fELF\x02\x01" + bytes(12) + b"\x3e\x00" + bytes(1_000_000)
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            for name in ("tailscale", "tailscaled"):
                info = tarfile.TarInfo(f"tailscale_{version}_arm64/{name}")
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
        with self.assertRaises(ValueError):
            sync_tailscale.binaries_from_tarball(buffer.getvalue(), version)

    def test_bump_homey_release_updates_manifest_and_changelog(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_path = Path(tmp) / "app.json"
            log_path = Path(tmp) / ".homeychangelog.json"
            app_path.write_text('{"id":"com.danielmiguel.tailscale","version":"1.3.3"}', encoding="utf-8")
            log_path.write_text('{"1.3.3":{"en":"Old","es":"Viejo"}}\n', encoding="utf-8")

            next_version = sync_tailscale.bump_homey_release("1.104.2", "1.106.4", app_path, log_path)
            self.assertEqual(next_version, "1.3.4")

            app_data = json.loads(app_path.read_text(encoding="utf-8"))
            self.assertEqual(app_data["version"], "1.3.4")
            self.assertNotIn("\n", app_path.read_text(encoding="utf-8"))

            changelog = json.loads(log_path.read_text(encoding="utf-8"))
            self.assertIn("1.3.4", changelog)
            self.assertIn("1.104.2", changelog["1.3.4"]["en"])
            self.assertIn("1.106.4", changelog["1.3.4"]["en"])
            self.assertIn("1.106.4", changelog["1.3.4"]["es"])

    def test_bump_homey_release_rejects_invalid_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_path = Path(tmp) / "app.json"
            log_path = Path(tmp) / ".homeychangelog.json"
            app_path.write_text('{"id":"com.danielmiguel.tailscale","version":"bad"}', encoding="utf-8")
            log_path.write_text('{}\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                sync_tailscale.bump_homey_release("1.104.2", "1.106.4", app_path, log_path)


if __name__ == "__main__":
    unittest.main()
