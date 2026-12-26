"""FrankenPHP is built beside each compiled PHP, from the same recipe, and published only alike."""

import json
import os
import stat
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github/scripts"))
from native_packages.planning import archive_name, fingerprint, identity
from runtime_packages.catalogues import catalogue_name, matching_modules, merge_catalogues
from runtime_packages.php import (
    build_arguments,
    download_arguments,
    frankenphp_package,
    frankenphp_release,
    go_download_arguments,
    go_licenses,
    go_module_directory,
    go_modules,
    license_arguments,
    resolved_package,
    spc_packages,
)
from runtime_packages.php_smoke import frankenphp, frankenphp_environment, octane_release
from runtime_packages.smoke import Harness
from runtime_packages.staleness import published_versions
from runtime_packages.storage import reconcile
from test_runtime_catalogues import CORRESPONDING, receipt
from test_storage import MemoryStore

FRANKENPHP = {"minimum": "1.13.2", "packages": ["brotli", "watcher"], "without": ["imap"]}
MODULES = ["core", "curl", "date", "standard", "xdebug"]
# PHP loads imap, which SPC refuses in FrankenPHP's thread safe build.
PHP_MODULES = ["core", "curl", "date", "imap", "standard", "xdebug"]


def php_package(*, major="8.5", version="8.5.10", os_name="linux", arch="x86_64"):
    result = {
        "service": "php",
        "engine": "spc",
        "major": major,
        "version": version,
        "os": os_name,
        "arch": arch,
        "packager": "a" * 64,
        "releaseDate": "27 Aug 2026",
        "extensions": ["curl", "imap"],
        "shared_extensions": ["xdebug"],
        "incompatible": {},
        "xdebug": "3.5.1",
        "components": [
            {
                "name": "php-src",
                "artifact": "php-src",
                "version": version,
                "url": "https://www.php.net/distributions/php.tar.xz",
                "sha256": "b" * 64,
            },
            {"name": "recipe", "sha256": "c" * 64},
        ],
    }
    result["deps"] = fingerprint(result)
    result["id"] = identity(result)
    result["filename"] = archive_name(result, result["deps"])
    return result


def planned(package):
    package = dict(package)
    package["deps"] = fingerprint(package)
    package["id"] = identity(package)
    package["filename"] = archive_name(package, package["deps"])
    return package


def sources(frankenphp_version="v1.14.1"):
    return [
        {"name": "curl", "kind": "source", "version": "8.17.0", "sha256": "d" * 64},
        {"name": "frankenphp", "kind": "source", "version": frankenphp_version, "sha256": "e" * 64},
    ]


def built(package, modules=None):
    """The verified receipt of a compiled package, with the modules its qualification loaded."""
    if modules is None:
        modules = PHP_MODULES if package["service"] == "php" else MODULES
    return receipt(resolved_package(package, sources(), {})) | {
        "corresponding_sources": CORRESPONDING,
        "modules": list(modules),
    }


class FrankenPHPPlanTests(unittest.TestCase):
    def test_a_branch_builds_frankenphp_from_the_recipe_of_its_php(self):
        php = php_package()
        package = planned(frankenphp_package(php, FRANKENPHP))
        self.assertEqual(package["service"], "frankenphp")
        self.assertEqual(package["id"], "frankenphp-8.5-linux-x86_64")
        self.assertEqual(
            {key: package[key] for key in ["major", "version", "os", "arch", "shared_extensions", "xdebug"]},
            {key: php[key] for key in ["major", "version", "os", "arch", "shared_extensions", "xdebug"]},
        )
        self.assertEqual(package["frankenphp_minimum"], "1.13.2")
        self.assertEqual(package["packages"], ["brotli", "watcher"])
        # SPC refuses ext-imap in a thread safe build: FrankenPHP leaves it out.
        self.assertEqual((package["extensions"], package["without"]), (["curl"], ["imap"]))
        self.assertEqual(php["extensions"], ["curl", "imap"])
        self.assertNotEqual(package["deps"], php["deps"])
        self.assertNotEqual(package["filename"], php["filename"])
        recipe = next(row for row in package["components"] if row["name"] == "recipe")
        self.assertNotEqual(recipe["sha256"], "c" * 64)
        # The PHP package keeps its own recipe.
        self.assertEqual(php["components"][1]["sha256"], "c" * 64)
        for change in [{"packages": ["brotli"]}, {"without": []}]:
            with self.subTest(change=change):
                changed = planned(frankenphp_package(php, FRANKENPHP | change))
                self.assertNotEqual(changed["deps"], package["deps"])

    def test_an_invalid_frankenphp_build_fails_the_plan(self):
        for config in [
            {},
            {"minimum": "latest", "packages": []},
            {"minimum": "1.13.2", "without": []},
            {"minimum": "1.13.2", "packages": [""], "without": []},
            {"minimum": "1.13.2", "packages": []},
            {"minimum": "1.13.2", "packages": [], "without": "imap"},
            # An extension PHP does not build, or one named twice, is a stale entry.
            {"minimum": "1.13.2", "packages": [], "without": ["swoole"]},
            {"minimum": "1.13.2", "packages": [], "without": ["imap", "imap"]},
        ]:
            with self.subTest(config=config), self.assertRaisesRegex(ValueError, "FrankenPHP"):
                frankenphp_package(php_package(), config)

    def test_spc_downloads_and_builds_frankenphp_in_thread_safe_mode(self):
        package = frankenphp_package(php_package(), FRANKENPHP)
        self.assertEqual(spc_packages(package), ["frankenphp", "brotli", "watcher", "ext-curl", "ext-xdebug"])
        download = download_arguments("/test/spc", package)
        self.assertIn("--for-packages=frankenphp,brotli,watcher,ext-curl,ext-xdebug", download)
        self.assertIn("--source-only", download)
        # FrankenPHP compiles the PHP source its branch planned.
        self.assertIn("--custom-url=php-src:https://www.php.net/distributions/php.tar.xz", download)
        self.assertEqual(
            go_download_arguments("/test/spc"),
            ["/test/spc", "download", "go-xcaddy", "--binary-only", "--no-alt", "--retry=2"],
        )
        arguments = build_arguments("/test/spc", package)
        self.assertEqual(arguments[:3], ["/test/spc", "build:php", "curl"])
        for argument in ["--build-frankenphp", "--enable-zts", "--with-packages=brotli,watcher"]:
            self.assertIn(argument, arguments)
        for argument in ["--build-cli", "--build-fpm"]:
            self.assertNotIn(argument, arguments)
        self.assertIn("--build-shared=xdebug", arguments)
        self.assertIn("--no-download", arguments)
        self.assertNotIn("imap", arguments[2].split(","))
        licenses = license_arguments("/test/spc", package)
        self.assertIn(
            "--for-packages=frankenphp,brotli,watcher,ext-curl,ext-xdebug,llvm-compiler-rt", licenses
        )
        php = php_package()
        self.assertIn(
            "--for-packages=php-cli,php-fpm,ext-curl,ext-imap,ext-xdebug",
            download_arguments("/test/spc", php),
        )

    def test_the_release_spc_locked_is_recorded_and_held_to_the_floor(self):
        package = frankenphp_package(php_package(), FRANKENPHP)
        self.assertEqual(frankenphp_release(package, sources("v1.14.1")), "1.14.1")
        self.assertEqual(frankenphp_release(package, sources("1.13.2")), "1.13.2")
        self.assertEqual(resolved_package(package, sources(), {})["frankenphp"], "1.14.1")
        self.assertNotIn("frankenphp", resolved_package(php_package(), sources(), {}))
        with self.assertRaisesRegex(ValueError, "older than the floor"):
            frankenphp_release(package, sources("v1.13.1"))
        for rows in [
            sources()[:1],
            [*sources(), sources()[1] | {"kind": "binary"}, sources()[1]],
            [sources()[0], sources()[1] | {"version": None}],
            [sources()[0], sources()[1] | {"version": "main"}],
        ]:
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, "locked no FrankenPHP"):
                frankenphp_release(package, rows)


REPORT = "\n".join(
    [
        "/build/frankenphp: go1.26.4",
        "\tpath\tcaddy",
        "\tmod\tcaddy\t(devel)\t",
        "\tdep\tgithub.com/BurntSushi/toml\tv1.5.0\th1:abc=",
        "\tdep\tgithub.com/dunglas/frankenphp\tv0.0.0-00010101000000-000000000000\t",
        "\t=>\t/build/source/frankenphp\t(devel)\t",
        "\tdep\tgolang.org/x/net\tv0.50.0\th1:def=",
        "\tdep\tgithub.com/old/module\tv1.0.0\th1:ghi=",
        "\t=>\tgithub.com/new/module\tv1.2.0\th1:jkl=",
        "\tbuild\t-buildmode=pie",
        "",
    ]
)


class GoLicenseTests(unittest.TestCase):
    def test_go_names_the_modules_linked_and_their_replacements(self):
        self.assertEqual(
            go_modules(REPORT),
            [
                ("github.com/BurntSushi/toml", "v1.5.0"),
                ("github.com/new/module", "v1.2.0"),
                ("golang.org/x/net", "v0.50.0"),
            ],
        )
        with self.assertRaisesRegex(ValueError, "no module"):
            go_modules("/build/frankenphp: go1.26.4\n\tpath\tcaddy\n")

    def test_module_paths_are_escaped_as_go_caches_them(self):
        self.assertEqual(
            go_module_directory(Path("/cache"), "github.com/BurntSushi/toml", "v1.5.0"),
            Path("/cache/github.com/!burnt!sushi/toml@v1.5.0"),
        )

    def workspace(self, directory, licenses):
        goroot = directory / "pkgroot/x86_64-linux/go-xcaddy"
        (goroot / "bin").mkdir(parents=True)
        (goroot / "LICENSE").write_text("Copyright 2009 The Go Authors.")
        go = goroot / "bin/go"
        go.write_text("#!/bin/sh\ncat <<'EOF'\n" + REPORT + "EOF\n")
        go.chmod(go.stat().st_mode | stat.S_IXUSR)
        cache = goroot / "go/pkg/mod"
        for (path, version), files in licenses.items():
            module = go_module_directory(cache, path, version)
            module.mkdir(parents=True)
            (module / "main.go").write_text("package main")
            for name, text in files.items():
                (module / name).write_text(text)
        return directory / "license/go"

    def test_go_and_every_module_ship_their_license_texts(self):
        licenses = {
            ("github.com/BurntSushi/toml", "v1.5.0"): {"COPYING": "MIT License"},
            ("github.com/new/module", "v1.2.0"): {"LICENSE.md": "Apache License", "NOTICE": "Notice"},
            ("golang.org/x/net", "v0.50.0"): {"LICENSE": "BSD", "PATENTS": "Grant"},
        }
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            destination = self.workspace(directory, licenses)
            shipped = go_licenses(directory, directory / "frankenphp", destination)
            self.assertEqual(
                shipped,
                [
                    "go@go1.26.4",
                    "github.com/BurntSushi/toml@v1.5.0",
                    "github.com/new/module@v1.2.0",
                    "golang.org/x/net@v0.50.0",
                ],
            )
            self.assertEqual(
                (destination / "go@go1.26.4/LICENSE").read_text(), "Copyright 2009 The Go Authors."
            )
            self.assertEqual(
                sorted(path.name for path in (destination / "github.com/new/module@v1.2.0").iterdir()),
                ["LICENSE.md", "NOTICE"],
            )
            self.assertFalse((destination / "golang.org/x/net@v0.50.0/main.go").exists())
            self.assertEqual(
                (destination / "SOURCES.txt").read_text().splitlines(),
                [
                    "go@go1.26.4 https://go.dev/dl/go1.26.4.src.tar.gz",
                    "github.com/BurntSushi/toml@v1.5.0 "
                    "https://proxy.golang.org/github.com/!burnt!sushi/toml/@v/v1.5.0.zip",
                    "github.com/new/module@v1.2.0 https://proxy.golang.org/github.com/new/module/@v/v1.2.0.zip",
                    "golang.org/x/net@v0.50.0 https://proxy.golang.org/golang.org/x/net/@v/v0.50.0.zip",
                ],
            )

    def test_a_module_without_license_or_under_the_gpl_is_refused(self):
        complete = {
            ("github.com/BurntSushi/toml", "v1.5.0"): {"COPYING": "MIT License"},
            ("github.com/new/module", "v1.2.0"): {"LICENSE": "Apache License"},
            ("golang.org/x/net", "v0.50.0"): {"LICENSE": "BSD"},
        }
        for change, message in [
            ({"LICENSE": None}, "carries no license text"),
            ({"LICENSE": "GNU GENERAL PUBLIC LICENSE\n   Version 3"}, "GNU license"),
            ({"LICENSE": "GNU AFFERO GENERAL PUBLIC LICENSE\nVersion 3"}, "GNU license"),
            ({"LICENSE": "GNU LESSER GENERAL PUBLIC LICENSE\n  Version 2.1"}, "GNU license"),
            ({"LICENSE": "GNU LIBRARY GENERAL PUBLIC LICENSE\nVersion 2"}, "GNU license"),
        ]:
            licenses = deepcopy(complete)
            if change["LICENSE"] is None:
                licenses[("golang.org/x/net", "v0.50.0")] = {}
            else:
                licenses[("golang.org/x/net", "v0.50.0")] = change
            with self.subTest(message=message), tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary)
                destination = self.workspace(directory, licenses)
                with self.assertRaisesRegex(ValueError, message):
                    go_licenses(directory, directory / "frankenphp", destination)

    def test_a_workspace_without_a_single_go_toolchain_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary, self.assertRaisesRegex(ValueError, "Go toolchain"):
            go_licenses(Path(temporary), Path(temporary) / "frankenphp", Path(temporary) / "license")


class FrankenPHPCatalogueTests(unittest.TestCase):
    def plan(self, target=("linux", "x86_64")):
        php = php_package(os_name=target[0], arch=target[1])
        return php, planned(frankenphp_package(php, FRANKENPHP))

    def test_the_catalogue_records_the_release_and_the_modules(self):
        php, franken = self.plan()
        result = merge_catalogues({}, [built(php), built(franken)], [php, franken])
        record = result["metadata-frankenphp-linux-x86_64.json"]["8.5"]
        self.assertEqual(record["latest"], "8.5.10")
        self.assertEqual(record["frankenphp"], "1.14.1")
        self.assertEqual(record["modules"], MODULES)
        self.assertEqual(record["xdebug"], "3.5.1")
        self.assertEqual(result["metadata-php-linux-x86_64.json"]["8.5"]["modules"], PHP_MODULES)
        self.assertNotIn("frankenphp", result["metadata-php-linux-x86_64.json"]["8.5"])

    def test_frankenphp_is_published_only_with_the_modules_of_its_php(self):
        php, franken = self.plan()
        plan = [php, franken]
        accepted, mismatched = matching_modules({}, [built(php), built(franken)], plan)
        self.assertEqual((len(accepted), mismatched), (2, []))
        # Only the extensions the plan leaves out may be missing from FrankenPHP.
        for modules in [[*MODULES, "pdo"], PHP_MODULES, ["core", "curl", "date", "standard"]]:
            with self.subTest(modules=modules):
                accepted, mismatched = matching_modules({}, [built(php), built(franken, modules)], plan)
                self.assertEqual(accepted, [built(php)])
                self.assertEqual(mismatched, ["frankenphp-8.5-linux-x86_64"])

    def test_without_a_php_build_the_published_php_is_the_reference(self):
        php, franken = self.plan()
        plan = [php, franken]
        published = {catalogue_name(php): {"8.5": {"latest": "8.5.10", "modules": PHP_MODULES}}}
        self.assertEqual(matching_modules(published, [built(franken)], plan), ([built(franken)], []))
        unknown = {catalogue_name(php): {"8.5": {"latest": "8.5.10"}}}
        for catalogues in [{}, unknown]:
            with self.subTest(catalogues=catalogues):
                self.assertEqual(matching_modules(catalogues, [built(franken)], plan), ([], [franken["id"]]))

    def test_a_php_that_leaves_its_published_frankenphp_behind_is_published_and_reported(self):
        php, franken = self.plan()
        plan = [php, franken]
        published = {catalogue_name(franken): {"8.5": {"latest": "8.5.9", "modules": MODULES}}}
        changed = built(php, [*PHP_MODULES, "pdo"])
        self.assertEqual(matching_modules(published, [changed], plan), ([changed], [franken["id"]]))
        self.assertEqual(matching_modules(published, [built(php)], plan), ([built(php)], []))

    def test_publication_keeps_a_mismatched_frankenphp_record_and_reports_it(self):
        php, franken = self.plan()
        old = "frankenphp-8.5.9-" + "f" * 64 + "-linux-x86_64.tar.gz"
        previous = {"8.5": {"latest": "8.5.9", "filename": old, "modules": MODULES}}
        fresh_php, fresh_franken = built(php, [*PHP_MODULES, "pdo"]), built(franken, MODULES)
        store = MemoryStore(
            {
                catalogue_name(franken): json.dumps(previous),
                catalogue_name(php): "{}",
                old: "old",
                fresh_php["filename"]: "php",
                fresh_franken["filename"]: "frankenphp",
                **{f"sources/{row['sha256']}/{row['file']}": "source" for row in CORRESPONDING},
            }
        )
        report = reconcile(store, [php, franken], [fresh_php, fresh_franken], tools=["php", "frankenphp"])
        self.assertEqual(report["mismatched"], [franken["id"]])
        published = store.opened(catalogue_name(franken))
        self.assertEqual(published["8.5"]["filename"], old)
        self.assertIn(old, store.objects)
        self.assertEqual(store.opened(catalogue_name(php))["8.5"]["filename"], fresh_php["filename"])

    def test_stale_dependencies_name_the_frankenphp_builds(self):
        entry = {"name": "frankenphp", "version": "v1.13.2", "url": "https://example.test/frankenphp.tgz"}
        catalogues = {
            "metadata-php-linux-x86_64.json": {"8.5": {"sources": []}},
            "metadata-frankenphp-linux-x86_64.json": {"8.5": {"sources": [entry]}},
            "metadata-frankenphp-darwin-arm64.json": {"8.5": {"sources": [entry]}},
        }
        self.assertEqual(
            published_versions(catalogues)["frankenphp"]["targets"],
            ["FrankenPHP 8.5 darwin-arm64", "FrankenPHP 8.5 linux-x86_64"],
        )
        with self.assertRaisesRegex(ValueError, "compiled packages"):
            published_versions({"metadata-composer.json": {}})


# What `frankenphp build-info` prints for a build from SPC, which replaces
# FrankenPHP's modules with its local source tree.
BUILD_INFO = """go\tgo1.26.3
path\tcaddy
mod\tcaddy\t(devel)\t
dep\tgithub.com/dunglas/caddy-cbrotli\tv1.0.1\th1:abc=
dep\tgithub.com/dunglas/frankenphp\tv1.14.1
=>\t/build/source/frankenphp\t(devel)\t
dep\tgithub.com/dunglas/frankenphp/caddy\tv1.14.1
=>\t/build/source/frankenphp/caddy\t(devel)\t
build\t-buildmode=pie"""

FAKE_FRANKENPHP = r"""
import json, os, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ini = (Path(os.environ["PHPRC"]) / "php.ini").read_text()
assert os.environ["PHP_INI_SCAN_DIR"] == "", "another ini directory is scanned"
assert "zend_extension=xdebug" in ini.splitlines(), ini
arguments = sys.argv[1:]
if arguments == ["version"]:
    print("FrankenPHP v1.14.1 PHP 8.5.10 Caddy")
elif arguments == ["build-info"]:
    print(BUILD_INFO)
elif arguments[:2] == ["php-cli", "-r"]:
    sys.stdout.write("8.5.10 1")
elif arguments[0] == "php-cli":
    print(json.dumps({
        "version": "8.5.10",
        "extensions": ["core", "curl", "date", "frankenphp-cli", "standard", "xdebug"],
        "xdebug": "3.5.1",
        "redis": False,
        "database": "relocated",
        "intl": "é",
        "sodium": 32,
        "image": True,
    }))
elif arguments[0] == "php-server":
    options = dict(zip(arguments[1::2], arguments[2::2]))
    assert options["--worker"].endswith("index.php,1"), options
    host, port = options["--listen"].rsplit(":", 1)
    served = 0

    class Worker(BaseHTTPRequestHandler):
        def do_GET(self):
            global served
            served += 1
            body = str(served).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    ThreadingHTTPServer((host, int(port)), Worker).serve_forever()
else:
    sys.exit(f"unexpected arguments {arguments}")
"""


class FrankenPHPQualificationTests(unittest.TestCase):
    def harness(self, directory):
        root, scratch, evidence = directory / "runtime", directory / "scratch", directory / "evidence"
        for path in [root, scratch, evidence]:
            path.mkdir()
        binary = root / "frankenphp"
        binary.write_text(f"#!{sys.executable}\nBUILD_INFO = {BUILD_INFO!r}\n{FAKE_FRANKENPHP}")
        binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
        return Harness(root, scratch, evidence, native=False)

    def test_php_options_reach_frankenphp_through_its_own_php_ini(self):
        with tempfile.TemporaryDirectory() as temporary:
            harness = self.harness(Path(temporary))
            package = frankenphp_package(php_package(), FRANKENPHP)
            environment, loaded = frankenphp_environment(harness, package)
            ini = (Path(environment["PHPRC"]) / "php.ini").read_text().splitlines()
            self.assertEqual(
                ini,
                [
                    f'extension_dir="{harness.root / "extensions"}"',
                    "display_errors=stderr",
                    "zend_extension=xdebug",
                ],
            )
            self.assertEqual(environment["PHP_INI_SCAN_DIR"], "")
            self.assertEqual(loaded, ["curl", "xdebug"])

    def test_frankenphp_is_qualified_through_its_php_and_a_worker(self):
        package = resolved_package(frankenphp_package(php_package(), FRANKENPHP), sources(), {})
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"PHP_BASELINE_CPU": "skip"}):
            harness = self.harness(Path(temporary))
            try:
                modules = frankenphp(harness, package)
            finally:
                harness.close()
        self.assertEqual(modules, MODULES)

    def test_a_worker_that_forgets_its_state_fails_qualification(self):
        package = resolved_package(frankenphp_package(php_package(), FRANKENPHP), sources(), {})
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"PHP_BASELINE_CPU": "skip"}):
            harness = self.harness(Path(temporary))
            binary = harness.root / "frankenphp"
            binary.write_text(binary.read_text().replace("served += 1", "served = 1"))
            try:
                with self.assertRaisesRegex(RuntimeError, "keep its state"):
                    frankenphp(harness, package)
            finally:
                harness.close()

    def test_a_release_octane_would_refuse_fails_qualification(self):
        # A local replacement that no require names reads as a pseudo-version,
        # below Octane's floor: Octane would offer its own download.
        package = resolved_package(frankenphp_package(php_package(), FRANKENPHP), sources(), {})
        unpinned = BUILD_INFO.replace(
            "dunglas/frankenphp\tv1.14.1\n", "dunglas/frankenphp\tv0.0.0-00010101000000-000000000000\n"
        )
        self.assertNotEqual(unpinned, BUILD_INFO)
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"PHP_BASELINE_CPU": "skip"}):
            harness = self.harness(Path(temporary))
            binary = harness.root / "frankenphp"
            binary.write_text(binary.read_text().replace(repr(BUILD_INFO), repr(unpinned), 1))
            try:
                with self.assertRaisesRegex(RuntimeError, "Octane would read"):
                    frankenphp(harness, package)
            finally:
                harness.close()


class OctaneReleaseTests(unittest.TestCase):
    def test_octane_reads_the_first_frankenphp_dependency(self):
        self.assertEqual(octane_release(BUILD_INFO), "1.14.1")
        self.assertEqual(
            octane_release("dep\tgithub.com/dunglas/frankenphp\tv0.0.0-00010101000000-000000000000\n"),
            "0.0.0-00010101000000-000000000000",
        )
        self.assertIsNone(octane_release("mod\tgithub.com/dunglas/frankenphp/caddy\t(devel)"))


if __name__ == "__main__":
    unittest.main()
