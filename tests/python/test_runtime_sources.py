"""Upstream source selection rejects malformed, incompatible and unverified inputs."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github/scripts"))
from runtime_packages.sources import (
    composer_release,
    go_release,
    stable_release,
    windows_devel_source,
    windows_php_source,
)


class SourceTests(unittest.TestCase):
    def test_composer_uses_latest_stable_not_lts_or_preview(self):
        versions = {
            "stable": [
                {"version": "2.2.30", "path": "/download/2.2.30/composer.phar", "lts": True},
                {"version": "2.10.3", "path": "/download/2.10.3/composer.phar"},
            ],
            "preview": [{"version": "3.0.0-beta1"}],
        }
        self.assertEqual(composer_release(versions)["version"], "2.10.3")

    def test_composer_unexpected_url_cannot_redirect_downloads(self):
        with self.assertRaises(ValueError):
            composer_release({"stable": [{"version": "2.10.3", "path": "https://other.test/code"}]})

    def test_github_release_must_be_stable_and_numeric(self):
        self.assertEqual(stable_release({"tag_name": "v30.2", "draft": False, "prerelease": False}), "30.2")
        for value in ["30.2-beta1", "../bad", None]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                stable_release({"tag_name": value})
        with self.assertRaises(ValueError):
            stable_release({"tag_name": "v30.2", "prerelease": True})

    def test_windows_php_uses_manifest_url_checksum_and_abi(self):
        archive = {"path": "php-8.5.10-nts-Win32-vs17-x64.zip", "sha256": "a" * 64}
        releases = {"8.5": {"version": "8.5.10", "nts-vs17-x64": {"zip": archive}}}
        source = windows_php_source(releases, "8.5")
        self.assertEqual(source["sha256"], "a" * 64)
        self.assertEqual(source["abi"], "vs17")
        self.assertTrue(source["url"].endswith(archive["path"]))

    def test_windows_missing_checksum_or_ambiguous_abi_is_an_error(self):
        bad = {"8.5": {"version": "8.5.10", "nts-vs17-x64": {"zip": {"path": "php.zip"}}}}
        with self.assertRaises(ValueError):
            windows_php_source(bad, "8.5")

    def test_the_thread_safe_build_and_its_devel_pack_come_from_the_manifest(self):
        build = {
            "zip": {"path": "php-8.5.10-Win32-vs17-x64.zip", "sha256": "b" * 64},
            "devel_pack": {"path": "php-devel-pack-8.5.10-Win32-vs17-x64.zip", "sha256": "c" * 64},
        }
        releases = {"8.5": {"version": "8.5.10", "ts-vs17-x64": build}}
        source = windows_php_source(releases, "8.5", thread_safe=True)
        self.assertEqual((source["sha256"], source["abi"]), ("b" * 64, "vs17"))
        self.assertTrue(source["url"].endswith("/php-8.5.10-Win32-vs17-x64.zip"))
        devel = windows_devel_source(releases, "8.5")
        self.assertEqual(
            (devel["name"], devel["version"], devel["sha256"]), ("php-devel", "8.5.10", "c" * 64)
        )
        self.assertTrue(devel["url"].endswith("/php-devel-pack-8.5.10-Win32-vs17-x64.zip"))
        # The non-thread-safe name, or a pack without checksum, is refused.
        for broken in [
            {"zip": {"path": "php-8.5.10-nts-Win32-vs17-x64.zip", "sha256": "b" * 64}},
            {"zip": build["zip"], "devel_pack": {"path": build["devel_pack"]["path"]}},
        ]:
            with self.subTest(build=broken), self.assertRaises(ValueError):
                windows_devel_source({"8.5": {"version": "8.5.10", "ts-vs17-x64": broken}}, "8.5")

    def test_go_is_the_latest_stable_release_for_windows_amd64(self):
        archive = {
            "filename": "go1.27.5.windows-amd64.zip",
            "os": "windows",
            "arch": "amd64",
            "kind": "archive",
            "sha256": "d" * 64,
        }
        installer = archive | {"filename": "go1.27.5.windows-amd64.msi", "kind": "installer"}
        document = [
            {"version": "go1.28rc1", "stable": False, "files": []},
            {"version": "go1.27.5", "stable": True, "files": [installer, archive]},
            {"version": "go1.26.9", "stable": True, "files": []},
        ]
        self.assertEqual(
            go_release(document),
            {
                "name": "go",
                "version": "1.27.5",
                "sha256": "d" * 64,
                "url": "https://go.dev/dl/go1.27.5.windows-amd64.zip",
            },
        )
        arm64 = archive | {"filename": "go1.27.5.windows-arm64.zip", "arch": "arm64", "sha256": "e" * 64}
        document[1]["files"].append(arm64)
        self.assertEqual(go_release(document, "arm64")["url"], "https://go.dev/dl/go1.27.5.windows-arm64.zip")
        self.assertEqual(go_release(document)["sha256"], "d" * 64)
        for broken in [
            [],
            [{"version": "go1.27.5", "stable": True, "files": [installer]}],
            [{"version": "go1.27.5", "stable": True, "files": [archive | {"sha256": "x"}]}],
            [{"version": "1.27.5", "stable": True, "files": [archive]}],
        ]:
            with self.subTest(document=broken), self.assertRaises(ValueError):
                go_release(broken)


if __name__ == "__main__":
    unittest.main()
