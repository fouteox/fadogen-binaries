"""The vp binary is taken from npm only as npm's SHA-512 vouches for it, and keeps the files its setup reads."""

import base64
import hashlib
import io
import sys
import tarfile
import tempfile
import unittest
import zipfile
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github/scripts"))
from native_packages.common import read_json
from runtime_packages.build import assemble_runtime, assemble_vp, create_zip
from runtime_packages.planning import packager_digest, plan
from runtime_packages.sources import npm_integrity, vp_platform_package, vp_release

CONFIG = Path(__file__).resolve().parents[2] / ".github/config/runtimes.json"
LINUX = {"os": "linux", "arch": "x86_64"}
WINDOWS = {"os": "windows", "arch": "x86_64"}


def integrity(content):
    return "sha512-" + base64.b64encode(hashlib.sha512(content).digest()).decode()


def platform_metadata(suffix, version="1.9.0", content=b"binary"):
    name = f"@voidzero-dev/vite-plus-cli-{suffix}"
    return {
        "name": name,
        "version": version,
        "dist": {
            "tarball": f"https://registry.npmjs.org/{name}/-/vite-plus-cli-{suffix}-{version}.tgz",
            "integrity": integrity(content),
        },
    }


def npm_package(files):
    """An npm tarball holding `files` below `package/`, as the registry serves it."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in files.items():
            info = tarfile.TarInfo(f"package/{name}")
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


class ReleaseTests(unittest.TestCase):
    def test_the_latest_stable_release_under_the_declared_license(self):
        self.assertEqual(
            vp_release({"name": "vite-plus", "version": "1.9.0", "license": "MIT"}, "MIT"), "1.9.0"
        )

    def test_a_prerelease_another_license_or_another_package_is_refused(self):
        for document in [
            {"name": "vite-plus", "version": "1.10.0-alpha.1", "license": "MIT"},
            {"name": "vite-plus", "version": "1.9.0", "license": "Apache-2.0"},
            {"name": "vite", "version": "1.9.0", "license": "MIT"},
            {"name": "vite-plus", "license": "MIT"},
        ]:
            with self.subTest(document=document), self.assertRaises(ValueError):
                vp_release(document, "MIT")

    def test_each_target_reads_the_package_its_installer_picks(self):
        url, checksum = vp_platform_package(platform_metadata("win32-x64-msvc"), WINDOWS, "1.9.0")
        self.assertEqual(
            url,
            "https://registry.npmjs.org/@voidzero-dev/vite-plus-cli-win32-x64-msvc/-/"
            "vite-plus-cli-win32-x64-msvc-1.9.0.tgz",
        )
        self.assertEqual(checksum, integrity(b"binary"))
        url, _ = vp_platform_package(platform_metadata("linux-x64-gnu"), LINUX, "1.9.0")
        self.assertIn("vite-plus-cli-linux-x64-gnu-1.9.0.tgz", url)

    def test_a_moved_tarball_another_version_or_a_weak_checksum_is_refused(self):
        moved = platform_metadata("linux-x64-gnu")
        moved["dist"]["tarball"] = "https://example.test/vp.tgz"
        sha1 = platform_metadata("linux-x64-gnu")
        sha1["dist"]["integrity"] = "sha1-" + base64.b64encode(hashlib.sha1(b"binary").digest()).decode()
        for document, version in [
            (moved, "1.9.0"),
            (sha1, "1.9.0"),
            (platform_metadata("linux-x64-gnu"), "1.8.0"),
            (platform_metadata("darwin-arm64"), "1.9.0"),
        ]:
            with self.subTest(document=document), self.assertRaises(ValueError):
                vp_platform_package(document, LINUX, version)

    def test_the_integrity_is_the_one_npm_records(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "package.tgz"
            path.write_bytes(b"binary")
            self.assertEqual(npm_integrity(path), integrity(b"binary"))


class PlanTests(unittest.TestCase):
    def plan(self, served):
        """The vp packages planned against npm documents and file bytes served by `served`."""

        def get_json(url):
            if url == "https://registry.npmjs.org/vite-plus/latest":
                return {"name": "vite-plus", "version": "1.9.0", "license": "MIT"}
            suffix = url.removeprefix("https://registry.npmjs.org/@voidzero-dev/vite-plus-cli-")
            return platform_metadata(suffix.removesuffix("/1.9.0"), content=served.get("npm", b"binary"))

        with tempfile.TemporaryDirectory() as cache:

            def source(self, url, *, expected=None):
                content = b"MIT License" if url.endswith("/LICENSE") else served.get("cached", b"binary")
                checksum = hashlib.sha256(content).hexdigest()
                (Path(cache) / f"{checksum}.tar.gz").write_bytes(content)
                return {"url": url, "sha256": checksum}

            with (
                patch("runtime_packages.planning.get_json", side_effect=get_json),
                patch("runtime_packages.sources.SourceCache.source", source),
            ):
                return plan(read_json(CONFIG), cache, tools=["vp"])

    def test_vp_is_planned_for_every_target_and_windows(self):
        packages = self.plan({})
        self.assertEqual(
            [(row["os"], row["arch"], row["runner"]) for row in packages],
            [
                ("darwin", "arm64", "macos-26"),
                ("linux", "arm64", "ubuntu-24.04-arm"),
                ("linux", "x86_64", "ubuntu-24.04"),
                ("windows", "arm64", "windows-11-arm"),
                ("windows", "x86_64", "windows-2025"),
            ],
        )
        self.assertIn("vite-plus-cli-win32-arm64-msvc-1.9.0.tgz", packages[-2]["components"][0]["url"])
        windows = packages[-1]
        self.assertEqual((windows["engine"], windows["version"], windows["major"]), ("npm", "1.9.0", "1"))
        binary, notice = windows["components"]
        self.assertEqual(binary["integrity"], integrity(b"binary"))
        self.assertIn("vite-plus-cli-win32-x64-msvc-1.9.0.tgz", binary["url"])
        self.assertEqual(
            notice["url"], "https://raw.githubusercontent.com/voidzero-dev/vite-plus/v1.9.0/LICENSE"
        )
        self.assertEqual(windows["corresponding_sources"], [])
        self.assertTrue(windows["filename"].startswith("vp-1.9.0-"))
        self.assertTrue(windows["filename"].endswith("-windows-x86_64.zip"))

    def test_bytes_npm_does_not_vouch_for_are_refused(self):
        with self.assertRaisesRegex(ValueError, "npm integrity mismatch"):
            self.plan({"cached": b"tampered"})


class BuildTests(unittest.TestCase):
    def package(self, target, content):
        return {
            "service": "vp",
            "engine": "npm",
            "packager": packager_digest(),
            **target,
            "components": [
                {"name": "vp", "url": "binary", "sha256": "a" * 64, "integrity": integrity(content)},
                {"name": "license", "url": "notice", "sha256": "b" * 64},
            ],
        }

    def assemble(self, target, files, assemble):
        with tempfile.TemporaryDirectory() as temporary, chdir(temporary):
            cache = Path(".cache")
            cache.mkdir()
            archive = cache / "package.tgz"
            archive.write_bytes(npm_package(files))
            notice = cache / "notice"
            notice.write_text("MIT License")
            root = Path("result")
            with patch("runtime_packages.build.Downloader.fetch", side_effect=[archive, notice]):
                assemble(self.package(target, archive.read_bytes()), root, cache)
            return {path.name: path.read_bytes() for path in root.iterdir()}

    def test_a_unix_archive_keeps_the_binary_its_lockfile_and_the_license(self):
        def assemble(package, root, cache):
            root.mkdir()
            assemble_vp(package, root, cache)

        contents = self.assemble(
            LINUX,
            {"vp": b"elf", "vp-install-lock.yaml": b"lock", "package.json": b"{}"},
            assemble,
        )
        self.assertEqual(contents, {"vp": b"elf", "vp-install-lock.yaml": b"lock", "LICENSE": b"MIT License"})

    def test_a_windows_archive_keeps_the_trampoline_its_shims_copy(self):
        contents = self.assemble(
            WINDOWS,
            {
                "vp.exe": b"pe",
                "vp-shim.exe": b"trampoline",
                "vp-install-lock.yaml": b"lock",
                "package.json": b"{}",
            },
            assemble_runtime,
        )
        self.assertEqual(
            contents,
            {
                "vp.exe": b"pe",
                "vp-shim.exe": b"trampoline",
                "vp-install-lock.yaml": b"lock",
                "LICENSE": b"MIT License",
            },
        )

    def test_a_package_without_its_lockfile_is_refused(self):
        def assemble(package, root, cache):
            root.mkdir()
            assemble_vp(package, root, cache)

        with self.assertRaisesRegex(ValueError, "vp package has no vp-install-lock.yaml"):
            self.assemble(LINUX, {"vp": b"elf"}, assemble)

    def test_the_windows_zip_is_the_same_for_the_same_tree(self):
        with tempfile.TemporaryDirectory() as temporary:
            tree = Path(temporary) / "tree"
            tree.mkdir()
            (tree / "vp.exe").write_bytes(b"pe")
            (tree / "LICENSE").write_text("MIT License")
            first, second = Path(temporary) / "first.zip", Path(temporary) / "second.zip"
            create_zip(tree, first)
            (tree / "vp.exe").touch()
            create_zip(tree, second)
            self.assertEqual(first.read_bytes(), second.read_bytes())
            with zipfile.ZipFile(first) as archive:
                self.assertEqual(archive.namelist(), ["LICENSE", "vp.exe"])


if __name__ == "__main__":
    unittest.main()
