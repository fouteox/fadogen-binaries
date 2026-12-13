"""PHP for a Windows target windows.php.net does not build, compiled from source with the PHP SDK."""

import io
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".github/scripts"))
from native_packages.common import read_json
from runtime_packages.php import (
    extract_tarball,
    patch_simd_shims,
    php_targets,
    unpack_windows_deps,
    windows_sdk_frankenphp_package,
    windows_sdk_package,
)
from runtime_packages.smoke import portable_machine, verify_windows_machines
from runtime_packages.sources import (
    windows_deps_packages,
    windows_deps_series,
    windows_php_source_archive,
)

RELEASES = {
    "8.5": {
        "version": "8.5.13",
        "nts-vs17-x64": {
            "mtime": "2026-11-19T14:21:43+00:00",
            "zip": {"path": "php-8.5.13-nts-Win32-vs17-x64.zip", "sha256": "a" * 64},
        },
        "source": {"path": "php-8.5.13-src.zip", "sha256": "b" * 64},
    }
}
TARGET = {"os": "windows", "arch": "arm64", "runner": "windows-11-arm", "engine": "sdk"}
SERIES = "ICU-77.1-1-vs17-arm64.zip\r\nzlib-1.3.1-vs17-arm64.zip\r\n"


DIRECTORY = tempfile.TemporaryDirectory()


def tearDownModule():
    DIRECTORY.cleanup()


class Cache:
    def __init__(self):
        self.urls = []
        self.series = Path(DIRECTORY.name) / "series.txt"
        self.series.write_text(SERIES)

    def source(self, url):
        self.urls.append(url)
        return {"url": url, "sha256": "c" * 64}

    def content(self, source):
        if not source["url"].endswith("-stable.txt"):
            raise AssertionError("Only the dependency series is read at plan time")
        return self.series


class WindowsSdkTests(unittest.TestCase):
    def test_the_source_archive_comes_from_the_manifest(self):
        source = windows_php_source_archive(RELEASES, "8.5")
        self.assertEqual(
            (source["name"], source["version"], source["sha256"]), ("php-src", "8.5.13", "b" * 64)
        )
        self.assertTrue(source["url"].endswith("/php-8.5.13-src.zip"))
        for broken in [
            {},
            {"path": "php-8.5.12-src.zip", "sha256": "b" * 64},
            {"path": "php-8.5.13-src.zip"},
        ]:
            releases = {"8.5": RELEASES["8.5"] | {"source": broken}}
            with self.subTest(source=broken), self.assertRaises(ValueError):
                windows_php_source_archive(releases, "8.5")

    def test_a_series_lists_versioned_zips_of_its_compiler_and_architecture(self):
        self.assertTrue(
            windows_deps_series("8.5", "vs17", "arm64").endswith("/series/packages-8.5-vs17-arm64-stable.txt")
        )
        urls = windows_deps_packages(
            "ICU-77.1-1-vs17-arm64.zip\nzlib-1.3.1-vs17-arm64.zip\n", "vs17", "arm64"
        )
        self.assertEqual(
            urls["ICU-77.1-1-vs17-arm64.zip"],
            "https://downloads.php.net/~windows/php-sdk/deps/vs17/arm64/ICU-77.1-1-vs17-arm64.zip",
        )
        for series in [
            "",
            "../x-vs17-arm64.zip",
            "zlib-1.3.1-vs17-x64.zip",
            "a-vs17-arm64.zip\na-vs17-arm64.zip",
        ]:
            with self.subTest(series=series), self.assertRaises(ValueError):
                windows_deps_packages(series, "vs17", "arm64")
        for arguments in [("8", "vs17", "arm64"), ("8.5", "v17", "arm64"), ("8.5", "vs17", "x86")]:
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                windows_deps_series(*arguments)

    def test_the_package_pins_source_sdk_series_and_pecl_releases(self):
        cache = Cache()
        package = windows_sdk_package(
            RELEASES, "8.5", TARGET, "php-sdk-2.9.0", {"redis": "6.3.0", "xdebug": "3.5.3"}, {}, cache
        )
        self.assertEqual(package["engine"], "sdk")
        self.assertEqual(
            (package["abi"], package["toolset"], package["runner"]), ("vs17", "14.44", "windows-11-arm")
        )
        self.assertEqual((package["redis"], package["xdebug"]), ("6.3.0", "3.5.3"))
        names = [row["name"] for row in package["components"]]
        self.assertEqual(
            names,
            [
                "php-src",
                "php-sdk",
                "deps-series",
                "dep-ICU-77.1-1-vs17-arm64.zip",
                "dep-zlib-1.3.1-vs17-arm64.zip",
                "pecl-redis",
                "pecl-xdebug",
            ],
        )
        self.assertIn(
            "https://downloads.php.net/~windows/php-sdk/deps/vs17/arm64/zlib-1.3.1-vs17-arm64.zip", cache.urls
        )
        self.assertIn("https://pecl.php.net/get/redis-6.3.0.tgz", cache.urls)
        self.assertIn(
            "https://github.com/php/php-sdk-binary-tools/archive/refs/tags/php-sdk-2.9.0.zip", cache.urls
        )

    def test_a_release_php_json_records_as_failing_is_left_out(self):
        package = windows_sdk_package(
            RELEASES, "8.5", TARGET, "php-sdk-2.9.0", {"redis": "6.3.0"}, {"redis": "6.3.0"}, Cache()
        )
        self.assertNotIn("redis", package)
        self.assertNotIn("pecl-redis", [row["name"] for row in package["components"]])

    def test_an_unknown_compiler_or_sdk_release_is_refused(self):
        releases = {"8.5": RELEASES["8.5"] | {"nts-vs19-x64": RELEASES["8.5"]["nts-vs17-x64"]}}
        del releases["8.5"]["nts-vs17-x64"]
        releases["8.5"]["nts-vs19-x64"] = {
            "mtime": "x",
            "zip": {"path": "php-8.5.13-nts-Win32-vs19-x64.zip", "sha256": "a" * 64},
        }
        with self.assertRaises(ValueError):
            windows_sdk_package(releases, "8.5", TARGET, "php-sdk-2.9.0", {}, {}, Cache())
        with self.assertRaises(ValueError):
            windows_sdk_package(RELEASES, "8.5", TARGET, "master", {}, {}, Cache())

    def test_the_simd_shims_fall_back_to_their_scalar_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shim = root / "Zend/zend_simd.h"
            shim.parent.mkdir()
            shim.write_bytes(b"#if defined(__aarch64__) || defined(_M_ARM64)\r\n# include <arm_neon.h>\r\n")
            self.assertEqual(patch_simd_shims(root), 1)
            self.assertEqual(shim.read_bytes(), b"#if defined(__aarch64__)\r\n# include <arm_neon.h>\r\n")
            self.assertEqual(patch_simd_shims(root), 0)

    def test_a_pecl_release_unpacks_as_its_own_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tgz = root / "redis.tgz"
            with tarfile.open(tgz, "w:gz") as archive:
                for name, data in [("package.xml", b"<p/>"), ("redis-6.3.0/config.w32", b"ARG_ENABLE")]:
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
            pecl = root / "pecl"
            pecl.mkdir()
            extract_tarball(tgz, pecl, "redis")
            self.assertEqual(sorted(path.name for path in pecl.iterdir()), ["redis"])
            self.assertTrue((pecl / "redis/config.w32").is_file())


if __name__ == "__main__":
    unittest.main()


class WindowsDepsTests(unittest.TestCase):
    def test_the_build_unpacks_only_the_zips_the_plan_pinned(self):
        package = TARGET | windows_sdk_package(RELEASES, "8.5", TARGET, "php-sdk-2.9.0", {}, {}, Cache())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            series = root / "series.txt"
            series.write_text("zlib-1.3.1-vs17-arm64.zip\nzlib-1.3.2-vs17-arm64.zip\n")
            with self.assertRaises(ValueError):
                unpack_windows_deps(package, {"deps-series": series}, root / "deps")


def portable_image(machine):
    """The first bytes of a PE image for `machine`, with its header where e_lfanew points."""
    header = bytearray(0x40)
    header[:2] = b"MZ"
    header[0x3C:0x40] = (0x40).to_bytes(4, "little")
    return bytes(header) + b"PE\0\0" + machine.to_bytes(2, "little") + bytes(16)


class WindowsMachineTests(unittest.TestCase):
    def test_an_arm64_archive_refuses_an_x64_executable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "root"
            evidence = Path(directory) / "evidence"
            (root / "ext").mkdir(parents=True)
            evidence.mkdir()
            (root / "php.exe").write_bytes(portable_image(0xAA64))
            (root / "ext/php_redis.dll").write_bytes(portable_image(0xAA64))
            (root / "php.ini-production").write_bytes(b"; not an image")
            verify_windows_machines(root, "arm64", evidence)
            self.assertEqual(portable_machine(root / "php.ini-production"), None)
            (root / "ext/php_xdebug.dll").write_bytes(portable_image(0x8664))
            with self.assertRaises(RuntimeError):
                verify_windows_machines(root, "arm64", evidence)
            x64_root = root / "x64"
            x64_root.mkdir()
            (x64_root / "a.exe").write_bytes(portable_image(0x8664))
            verify_windows_machines(x64_root, "x86_64", evidence)


class WindowsSdkFrankenphpTests(unittest.TestCase):
    def test_frankenphp_builds_from_the_sources_of_its_php_package(self):
        cache = Cache()
        php = TARGET | {"service": "php", "major": "8.5", "deps": "x", "id": "y", "filename": "z"}
        php |= windows_sdk_package(RELEASES, "8.5", TARGET, "php-sdk-2.9.0", {"redis": "6.3.0"}, {}, cache)
        go = {
            "name": "go",
            "version": "1.27.5",
            "sha256": "e" * 64,
            "url": "https://go.dev/dl/go1.27.5.windows-arm64.zip",
        }
        package = windows_sdk_frankenphp_package(
            php, {"minimum": "1.12.0"}, {"frankenphp": "1.13.0", "go": go}, cache
        )
        self.assertEqual(
            (package["service"], package["engine"], package["redis"]), ("frankenphp", "sdk", "6.3.0")
        )
        self.assertEqual(package["components"][: len(php["components"])], php["components"])
        self.assertEqual(
            [row["name"] for row in package["components"][len(php["components"]) :]],
            ["frankenphp", "go", "recipe"],
        )
        self.assertFalse({"deps", "id", "filename"} & set(package))
        with self.assertRaises(ValueError):
            windows_sdk_frankenphp_package(
                php, {"minimum": "1.14.0"}, {"frankenphp": "1.13.0", "go": go}, cache
            )


class PhpTargetTests(unittest.TestCase):
    def test_an_emulated_service_target_gets_no_php_of_its_own(self):
        services = read_json(ROOT / ".github/config/services.json")["targets"]
        targets = php_targets(read_json(ROOT / ".github/config/php.json"), services)
        windows = [(row["arch"], row.get("engine")) for row in targets if row["os"] == "windows"]
        self.assertEqual(windows, [("x86_64", "vendor"), ("arm64", "sdk")])
