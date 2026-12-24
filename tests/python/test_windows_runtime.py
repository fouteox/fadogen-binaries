"""Every Windows archive whose images import the Visual C++ runtime carries the pinned one."""

import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[2] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
from native_packages import windows_runtime
from native_packages.common import file_digest
from native_packages.download import Downloader
from native_packages.windows_files import check_zip
from native_packages.windows_runtime import RUNTIME_PACKAGES, RUNTIME_VERSION, add_runtime, runtime_libraries
from windows_images import pe_image

X64, ARM64 = 0x8664, 0xAA64


def pinned_runtime(test, cache, linker=(14, 52)):
    """Pin a stand-in for Microsoft's packages, already in `cache`, for the duration of `test`."""
    cache = Path(cache)
    cache.mkdir(parents=True, exist_ok=True)
    pins = {}
    for arch, folder, machine in [("x86_64", "x64", X64), ("arm64", "arm64", ARM64)]:
        release = f"Contents/VC/Redist/MSVC/14.52.37025/{folder}"
        package = cache / f"{arch}.vsix"
        with zipfile.ZipFile(package, "w") as archive:
            for name in ["msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll"]:
                # Microsoft's Arm64 package holds the x64 vcruntime140_1.dll.
                built_for = X64 if name == "vcruntime140_1.dll" else machine
                archive.writestr(
                    f"{release}/Microsoft.VC145.CRT/{name}", pe_image(["KERNEL32.dll"], built_for, linker)
                )
            archive.writestr(f"{release}/Microsoft.VC145.OpenMP/vcomp140.dll", pe_image((), machine))
            archive.writestr(
                f"Contents/VC/Redist/MSVC/14.52.37025/debug_nonredist/{folder}/Microsoft.VC145.DebugCRT/"
                "vcruntime140d.dll",
                pe_image((), machine),
            )
            archive.writestr("manifest.json", "{}")
        checksum = file_digest(package)
        package.rename(cache / f"{checksum}.tar.gz")
        pins[arch] = {"url": f"https://example.test/{arch}.vsix", "sha256": checksum}
    patched = mock.patch.dict(windows_runtime.RUNTIME_PACKAGES, pins)
    patched.start()
    test.addCleanup(patched.stop)
    return Downloader(cache)


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def tree(self, files):
        root = self.directory / "package"
        for path, content in files.items():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_bytes(content)
        return root

    def names(self, root):
        return sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())

    def zipped(self, root):
        archive = self.directory / "package.zip"
        with zipfile.ZipFile(archive, "w") as output:
            for name in self.names(root):
                output.write(root / name, name)
        return archive

    def test_the_pins_are_microsoft_downloads_named_by_their_checksum(self):
        for arch, package in RUNTIME_PACKAGES.items():
            with self.subTest(arch=arch):
                self.assertTrue(package["url"].startswith("https://download.visualstudio.microsoft.com/"))
                self.assertIn(f"/{package['sha256']}/", package["url"])
                self.assertIn(f"Microsoft.VC.{'.'.join(RUNTIME_VERSION.split('.')[:2])}.", package["url"])

    def test_only_the_release_runtime_of_the_architecture_is_taken(self):
        downloader = pinned_runtime(self, self.directory / "cache")
        self.assertEqual(
            sorted(runtime_libraries("x86_64", downloader)),
            ["msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll"],
        )
        self.assertEqual(sorted(runtime_libraries("arm64", downloader)), ["msvcp140.dll", "vcruntime140.dll"])

    def test_the_runtime_joins_the_programs_that_load_it(self):
        downloader = pinned_runtime(self, self.directory / "cache")
        root = self.tree(
            {
                "php-cli.exe": pe_image(["php8.dll"]),
                "php-cgi.exe": pe_image(["php8.dll"]),
                "php8.dll": pe_image(["VCRUNTIME140.dll"]),
                "ext/php_intl.dll": pe_image(["php8.dll", "MSVCP140.dll", "VCRUNTIME140_1.dll"]),
            }
        )
        with self.assertRaisesRegex(ValueError, "VCRUNTIME140"):
            check_zip("php", self.zipped(root), "")
        self.assertEqual(add_runtime("php", root, "x86_64", downloader), RUNTIME_VERSION)
        self.assertEqual(
            self.names(root),
            [
                "ext/php_intl.dll",
                "msvcp140.dll",
                "php-cgi.exe",
                "php-cli.exe",
                "php8.dll",
                "vcruntime140.dll",
                "vcruntime140_1.dll",
            ],
        )
        self.assertIn("PE-imports-resolved", check_zip("php", self.zipped(root), ""))

    def test_the_runtime_of_the_upstream_build_is_replaced(self):
        downloader = pinned_runtime(self, self.directory / "cache")
        root = self.tree(
            {
                "bin/postgres.exe": pe_image(["VCRUNTIME140.dll"], ARM64),
                "bin/VCRUNTIME140.dll": b"runner",
                "bin/vcruntime140_1.dll": pe_image((), X64),
            }
        )
        add_runtime("postgresql", root, "arm64", downloader)
        self.assertEqual(self.names(root), ["bin/msvcp140.dll", "bin/postgres.exe", "bin/vcruntime140.dll"])

    def test_an_archive_that_never_loads_the_runtime_gets_none(self):
        root = self.tree({"redis-server.exe": pe_image(["KERNEL32.dll"])})
        # No download: the cache is empty and the pin is the real one.
        self.assertIsNone(add_runtime("redis", root, "x86_64", Downloader(self.directory / "cache")))
        self.assertEqual(self.names(root), ["redis-server.exe"])

    def test_an_image_of_a_newer_toolset_asks_for_a_newer_runtime(self):
        downloader = pinned_runtime(self, self.directory / "cache", linker=(14, 52))
        for toolset, refused in [((14, 44), False), ((14, 52), False), ((14, 53), True)]:
            with self.subTest(toolset=toolset):
                root = self.tree(
                    {
                        name: pe_image(["VCRUNTIME140.dll"], linker=toolset)
                        for name in ["php-cli.exe", "php-cgi.exe"]
                    }
                )
                add_runtime("php", root, "x86_64", downloader)
                if refused:
                    with self.assertRaisesRegex(ValueError, "newer Visual C.. runtime.*php-cgi.exe"):
                        check_zip("php", self.zipped(root), "")
                else:
                    check_zip("php", self.zipped(root), "")


if __name__ == "__main__":
    unittest.main()
