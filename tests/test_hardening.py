from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from src.core.config import AppEntry, parse_app_entries, parse_config
from src.core.prebuilts import PrebuiltsError, _get_target_asset, _verify_digest, fetch_latest_release_info, fetch_mpp, get_highest_ver
from src.scrapers.apkmirror import APKMirrorError, APKMirrorScraper


ROOT = Path(__file__).resolve().parents[1]
WATCHER_PATH = ROOT / ".github" / "scripts" / "check_app_updates.py"
_spec = importlib.util.spec_from_file_location("check_app_updates", WATCHER_PATH)
assert _spec and _spec.loader
watcher = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(watcher)

PATCH_WATCHER_PATH = ROOT / ".github" / "scripts" / "check_patch_updates.py"
_patch_spec = importlib.util.spec_from_file_location("check_patch_updates", PATCH_WATCHER_PATH)
assert _patch_spec and _patch_spec.loader
patch_watcher = importlib.util.module_from_spec(_patch_spec)
_patch_spec.loader.exec_module(patch_watcher)


def _entry(*, arch: str = "both") -> AppEntry:
    return AppEntry(
        table="Example",
        app_name="Example",
        brand="morphe",
        arch=arch,
        dpi="",
        version="auto",
        dl_urls={"apkmirror": "https://example.invalid"},
        patcher_args=[],
        patches={"github:example/patches": {"version": "latest", "include": [], "exclude": []}},
        exclusive_patches=False,
        cli_source="github:example/cli",
        cli_version="latest",
        skip_sigcheck=False,
        enabled=True,
        changelog_keywords=[],
    )


class FakeNet:
    def __init__(self, payload):
        self.payload = payload
        self._gh_headers = {}

    def get(self, *_args, **_kwargs):
        return json.dumps(self.payload) if not isinstance(self.payload, str) else self.payload


class HardeningTests(unittest.TestCase):
    def test_forgejo_can_watch_and_download_a_release_without_github_credentials(self):
        source = "forgejo:forge.example/owner/patches"
        latest_url = "https://forge.example/api/v1/repos/owner/patches/releases/latest"
        asset_url = "https://forge.example/owner/patches/releases/download/v2.12.1/patches-2.12.1.mpp"
        release = {
            "tag_name": "v2.12.1",
            "body": "Update Brave compatibility",
            "published_at": "2026-11-24T21:32:10-03:00",
            "assets": [{"name": "patches-2.12.1.mpp", "browser_download_url": asset_url}],
        }
        net = Mock()
        net.get.return_value = json.dumps(release)
        net._gh_headers = {"Authorization": "test-token"}
        net.download.side_effect = lambda url, path: path.write_bytes(b"patch bundle")

        self.assertEqual(
            fetch_latest_release_info(source, net),
            ("Update Brave compatibility", "2026-11-24T21:32:10-03:00"),
        )
        net.get.assert_called_once_with(latest_url)
        net.get.reset_mock()
        with tempfile.TemporaryDirectory() as tmp, patch("src.core.prebuilts.TEMP_DIR", Path(tmp)):
            asset = fetch_mpp(source, "latest", net)
            self.assertEqual(asset.read_bytes(), b"patch bundle")
            self.assertIn(
                "https://forge.example/owner/patches/releases/tag/v2.12.1",
                (asset.parent / "changelog.md").read_text(encoding="utf-8"),
            )
            net.get.assert_called_once_with(latest_url)
            net.download.assert_called_once_with(asset_url, asset)

            net.download.reset_mock()
            release["assets"][0]["browser_download_url"] = "https://untrusted.example/patches-2.12.1.mpp"
            net.get.return_value = json.dumps(release)
            with self.assertRaisesRegex(PrebuiltsError, "Unexpected Forgejo asset URL"):
                fetch_mpp(source, "latest", net)
            net.download.assert_not_called()

    def test_watcher_resolves_both_architectures(self):
        seen: list[str] = []

        def fake_resolve(*args, **kwargs):
            arch = args[-1]
            seen.append(arch)
            return ("1.2.3", None, False)

        with patch.object(watcher, "_resolve_version", side_effect=fake_resolve):
            targets = watcher._resolve_targets(_entry(), object(), "patches", "pkg", "apkmirror", {})

        self.assertEqual(seen, ["arm64-v8a", "armeabi-v7a"])
        self.assertEqual(targets, {"arm64-v8a": "1.2.3", "armeabi-v7a": "1.2.3"})

    def test_watcher_uses_only_published_release_assets(self):
        releases = [
            {"draft": True, "prerelease": False, "assets": [{"name": "example-morphe-v1.2.3-all.apk"}]},
            {"draft": False, "prerelease": True, "assets": [{"name": "example-morphe-v1.2.4-all.apk"}]},
            {"draft": False, "prerelease": False, "assets": [{"name": "example-morphe-v1.2.5-all.apk"}]},
        ]
        names = watcher._release_asset_names("owner/repo", FakeNet(releases))
        self.assertEqual(names, ["example-morphe-v1.2.5-all.apk"])

    def test_dev_baseline_includes_published_dev_only_for_configured_brand(self):
        releases = [
            {"tag_name": "26.12.10-morphe", "draft": False, "prerelease": True, "published_at": "2026-12-10T00:00:00Z", "assets": [{"name": "example-morphe-v2-all.apk"}]},
            {"tag_name": "26.12.11-piko", "draft": False, "prerelease": True, "published_at": "2026-12-11T00:00:00Z", "assets": [{"name": "example-piko-v3-all.apk"}]},
            {"tag_name": "26.12.09-morphe", "draft": False, "prerelease": False, "published_at": "2026-12-09T00:00:00Z", "assets": [{"name": "example-morphe-v1-all.apk"}]},
            {"tag_name": "26.12.12-morphe", "draft": True, "prerelease": False, "published_at": None, "assets": [{"name": "example-morphe-v4-all.apk"}]},
        ]
        self.assertEqual(watcher._release_asset_names("owner/repo", FakeNet(releases), {"morphe"}), ["example-morphe-v2-all.apk", "example-morphe-v1-all.apk"])
        self.assertEqual(patch_watcher._fetch_published_builds("owner/repo", FakeNet(releases), {"morphe"}), {"morphe": "2026-12-10T00:00:00Z"})

    def test_dev_watcher_matches_highest_downloadable_release(self):
        releases = [
            {"tag_name": "v2.0.0-dev.2", "body": "older", "published_at": "2026-12-11T00:00:00Z"},
            {"tag_name": "v2.0.0-dev.10", "body": "newer", "published_at": "2026-12-10T00:00:00Z"},
            {"tag_name": "v3.0.0", "draft": True, "body": "not public"},
        ]
        self.assertEqual(fetch_latest_release_info("github:example/patches", FakeNet(releases), "dev"), ("newer", "2026-12-10T00:00:00Z"))

    def test_scheduled_patch_updates_do_not_filter_latest_changelog(self):
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertNotIn("filter_changelog: (($patches | index($brand)) != null)", workflow)
        from dataclasses import replace
        entry = replace(_entry(), changelog_keywords=["Example"])
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo"}), \
             patch.object(patch_watcher, "_load_entries", return_value=[entry]), \
             patch.object(patch_watcher, "NetworkManager"), \
             patch.object(patch_watcher, "_fetch_published_builds", return_value={"morphe": "2026-12-01T00:00:00Z"}), \
             patch.object(patch_watcher, "fetch_latest_release_info", return_value=("Shared fixes", "2026-12-20T00:00:00Z")), \
             patch("builtins.print") as output:
            patch_watcher.main()
            output.assert_called_once_with('["morphe"]')

    def test_watcher_treats_builder_discovery_errors_as_transient_only(self):
        self.assertIn(watcher.BuilderError, watcher._EXPECTED_TRANSIENT_ERRORS)
        self.assertNotIn(TypeError, watcher._EXPECTED_TRANSIENT_ERRORS)
        self.assertNotIn(AttributeError, watcher._EXPECTED_TRANSIENT_ERRORS)

    def test_patch_watcher_uses_newest_published_release_only(self):
        releases = [
            {
                "tag_name": "26.08.31-morphe",
                "draft": True,
                "prerelease": False,
                "published_at": None,
                "updated_at": "2026-08-31T18:00:00+00:00",
                "assets": [{"name": "example-morphe-v1.2.9-all.apk"}],
            },
            {
                "tag_name": "26.08.31-morphe",
                "draft": False,
                "prerelease": True,
                "published_at": "2026-08-31T17:00:00+00:00",
                "assets": [{"name": "example-morphe-v1.2.8-all.apk"}],
            },
            {
                "tag_name": "26.08.29-morphe",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-08-29T12:00:00+00:00",
                "assets": [{"name": "example-morphe-v1.2.3-all.apk"}],
            },
            {
                "tag_name": "26.08.30-morphe",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-08-30T14:00:00+00:00",
                "assets": [{"name": "example-morphe-v1.2.4-all.apk"}],
            },
            {
                "tag_name": "26.08.30-de-vanced",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-08-30T15:00:00+00:00",
                "assets": [{"name": "example-de-vanced-v1.0-all.apk"}],
            },
        ]
        state = patch_watcher._fetch_published_builds("owner/repo", FakeNet(releases))
        self.assertEqual(state["morphe"], "2026-08-30T14:00:00+00:00")
        self.assertEqual(state["de-vanced"], "2026-08-30T15:00:00+00:00")

    def test_patch_watcher_runs_as_script_without_src_import_failure(self):
        env = os.environ.copy()
        env.pop("GITHUB_REPOSITORY", None)
        proc = subprocess.run(
            [sys.executable, str(PATCH_WATCHER_PATH)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("GITHUB_REPOSITORY environment variable is not set", proc.stderr)
        self.assertNotIn("ModuleNotFoundError", proc.stderr)

    def test_prerelease_numeric_version_ordering(self):
        self.assertEqual(get_highest_ver(["v1.20.0-dev.2", "v1.20.0-dev.10"]), "v1.20.0-dev.10")
        self.assertEqual(get_highest_ver(["v1.20.0-dev.99", "v1.20.0"]), "v1.20.0")

    def test_digest_verification_accepts_match_and_rejects_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "asset.jar"
            path.write_bytes(b"trusted")
            digest = hashlib.sha256(b"trusted").hexdigest()
            _verify_digest(path, f"sha256:{digest}", "github:example/repo", "v1")
            self.assertTrue(path.exists())

            with self.assertRaises(PrebuiltsError):
                _verify_digest(path, "sha256:" + "0" * 64, "github:example/repo", "v1")
            self.assertFalse(path.exists())

    def test_ambiguous_patch_assets_are_rejected(self):
        assets = [{"name": "patches-one.mpp"}, {"name": "patches-two.mpp"}]
        with self.assertRaisesRegex(PrebuiltsError, "Ambiguous assets"):
            _get_target_asset(assets, "mpp", "github:example/patches", "v1")

    def test_ci_forces_strict_signature_checking(self):
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}, clear=False):
            cfg = parse_config({"strict-sigcheck": False})
        self.assertTrue(cfg.strict_sigcheck)

    def test_ci_signature_exceptions_are_explicit_and_narrow(self):
        data = {
            "Brave": {
                "enabled": True,
                "apkmirror-dlurl": "https://example.invalid/brave",
                "patches": {"github:example/patches": []},
            },
            "Backdrops": {
                "enabled": True,
                "apkmirror-dlurl": "https://example.invalid/backdrops",
                "patches": {"github:example/patches": []},
            },
            "YouTube": {
                "enabled": True,
                "apkmirror-dlurl": "https://example.invalid/youtube",
                "patches": {"github:example/patches": []},
            },
        }
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}, clear=False):
            cfg = parse_config(data)
            entries = {entry.table: entry for entry in parse_app_entries(data, cfg)}

        self.assertTrue(entries["Brave"].skip_sigcheck)
        self.assertTrue(entries["Backdrops"].skip_sigcheck)
        self.assertFalse(entries["YouTube"].skip_sigcheck)

    def test_apkmirror_missing_button_is_scraper_error(self):
        scraper = APKMirrorScraper(FakeNet("<html><body>layout changed</body></html>"))
        scraper._release_urls["1.0"] = "https://www.apkmirror.com/apk/example/example-release/"
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(APKMirrorError, "Download button not found"):
                scraper.download(
                    "https://www.apkmirror.com/apk/example/example",
                    "1.0",
                    Path(tmp) / "stock.apk",
                    "all",
                    "",
                )


if __name__ == "__main__":
    unittest.main()
