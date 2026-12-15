"""Windows majors that no vendor builds for the target compile from their source release."""

import importlib.util
import io
import json
import struct
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
from native_packages.common import read_json, write_json
from native_packages.homebrew import Unavailable
from native_packages.planning import archive_name, merge_results
from native_packages.vendor import VendorSources, vendor_source
from native_packages.windows_source import (
    PORT_LICENSES,
    VCPKG_PORTS,
    build_tools,
    imported_libraries,
    mysql_test_failures,
    packager_digest,
    parser_outputs,
    port_licenses,
    source_release,
    verify_imports,
)
from test_planning import formula

spec = importlib.util.spec_from_file_location("package_services", SCRIPTS / "package-services.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)

TARBALL = "https://ftp.postgresql.org/pub/source/v{0}/postgresql-{0}.tar.bz2"


def postgresql(major, version):
    document = formula(f"postgresql@{major}", version, license="PostgreSQL")
    document["urls"] = {"stable": {"url": TARBALL.format(version), "checksum": "c" * 64}}
    return document


class SourcePlanTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        for major in read_json(cli.CONFIG)["services"]["postgresql"]:
            write_json(self.directory / f"api/postgresql@{major}.json", postgresql(major, f"{major}.1"))
        (self.directory / "metadata").mkdir()

    def plan(self, arch, *extra):
        arguments = cli.parser().parse_args(
            [
                "plan",
                "--output",
                str(self.directory / "plan.json"),
                "--metadata",
                str(self.directory / "metadata"),
                "--api-directory",
                str(self.directory / "api"),
                "--services",
                "postgresql",
                "--majors",
                "18",
                "19",
                "--os",
                "windows",
                "--arch",
                arch,
                *extra,
            ]
        )
        self.hashed = []

        def digest_of(url):
            self.hashed.append(url)
            return "f" * 64

        resolver = VendorSources(probe=lambda url: True, releases=lambda service: [])
        with redirect_stdout(io.StringIO()):
            cli.plan(arguments, sources=resolver, digest_of=digest_of)
        return {package["major"]: package for package in read_json(self.directory / "plan.json")["packages"]}

    def test_postgresql_19_compiles_on_the_arm64_runner_and_is_not_emulated(self):
        packages = self.plan("arm64")
        native = packages["19"]
        self.assertEqual(native["engine"], "source")
        self.assertEqual(native["runner"], "windows-11-arm")
        self.assertNotIn("emulated", native)
        self.assertEqual(native["source"], {"url": TARBALL.format("19.1"), "sha256": "c" * 64})
        self.assertEqual(self.hashed, [])
        self.assertEqual(native["packager"], packager_digest())
        self.assertEqual(native["corresponding_sources"], [])
        self.assertEqual(native["filename"][-len("-windows-arm64.zip") :], "-windows-arm64.zip")
        self.assertIn("vcpkg", [component["name"] for component in native["components"]])
        receipt = native | {"sha256": "a" * 64, "verified_sha256": "a" * 64}
        receipt["filename"] = archive_name(native, receipt["sha256"])
        entry = merge_results({}, [receipt], [native])["windows-arm64"]["postgresql"]["19"]
        self.assertNotIn("emulated", entry)

    def test_older_majors_and_x64_keep_the_vendor_archive(self):
        emulated = self.plan("arm64")["18"]
        self.assertEqual(emulated["engine"], "vendor")
        self.assertTrue(emulated["emulated"])
        self.assertEqual(emulated["source"]["url"], vendor_source("postgresql", "18.1")[0])
        x64 = self.plan("x86_64")
        self.assertEqual({package["engine"] for package in x64.values()}, {"vendor"})
        self.assertEqual(x64["19"]["runner"], "ubuntu-24.04")

    def test_a_pull_request_plan_keeps_the_compiled_package_and_skips_vendor_ones(self):
        self.assertEqual(list(self.plan("arm64", "--native-only")), ["19"])

    def test_a_source_change_rebuilds(self):
        before = self.plan("arm64")["19"]["deps"]
        write_json(self.directory / "api/postgresql@19.json", postgresql("19", "19.2"))
        self.assertNotEqual(self.plan("arm64")["19"]["deps"], before)


class MariaDBPlanTests(unittest.TestCase):
    def test_every_mariadb_major_compiles_with_its_source_mirrored(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        tarball = "https://archive.mariadb.org/mariadb-{0}/source/mariadb-{0}.tar.gz"
        for name, version in [
            ("mariadb@10.11", "10.11.20"),
            ("mariadb@11.8", "11.8.10"),
            ("mariadb", "12.3.4"),
        ]:
            siblings = ["mariadb@10.11", "mariadb@11.8"] if name == "mariadb" else []
            document = formula(name, version, license="GPL-2.0-only", siblings=siblings)
            document["urls"] = {"stable": {"url": tarball.format(version), "checksum": "e" * 64}}
            write_json(directory / f"api/{name}.json", document)
        (directory / "metadata").mkdir()
        arguments = cli.parser().parse_args(
            [
                "plan",
                "--output",
                str(directory / "plan.json"),
                "--metadata",
                str(directory / "metadata"),
                "--api-directory",
                str(directory / "api"),
                "--services",
                "mariadb",
                "--os",
                "windows",
                "--arch",
                "arm64",
                "--native-only",
            ]
        )
        resolver = VendorSources(probe=lambda url: True, releases=lambda service: [])
        with redirect_stdout(io.StringIO()):
            cli.plan(arguments, sources=resolver, digest_of=self.fail)
        packages = read_json(directory / "plan.json")["packages"]
        self.assertEqual(sorted(package["major"] for package in packages), ["10", "11", "12"])
        for package in packages:
            self.assertEqual(package["engine"], "source")
            self.assertNotIn("emulated", package)
            self.assertEqual(package["source"]["url"], tarball.format(package["version"]))
            # GPL: the source the archive is built from is mirrored beside it.
            self.assertEqual(
                [row["upstream"] for row in package["corresponding_sources"]], [package["source"]["url"]]
            )
            names = [row["name"] for row in package["components"]]
            self.assertIn("architecture", names)
            self.assertNotIn("vcpkg", names)


class SourceReleaseTests(unittest.TestCase):
    def test_another_version_than_homebrew_is_hashed_at_plan_time(self):
        release = source_release("postgresql", "19.0", postgresql("19", "19.1"), lambda url: "d" * 64)
        self.assertEqual(release, {"url": TARBALL.format("19.0"), "sha256": "d" * 64})

    def test_an_unconfigured_service_is_unavailable(self):
        with self.assertRaises(Unavailable):
            source_release("mysql", "9.5.0", formula("mysql", "9.5.0"), lambda url: "d" * 64)


class PortLicenseTests(unittest.TestCase):
    def tree(self, *ports):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for port in ports:
            document = root / "share" / port / "vcpkg.spdx.json"
            document.parent.mkdir(parents=True)
            document.write_text(json.dumps({"packages": [{"name": port}]}))
        return root

    def test_installed_ports_take_their_reviewed_license(self):
        self.assertEqual(
            port_licenses(self.tree("openssl", "zstd")), {"openssl": "Apache-2.0", "zstd": "BSD-3-Clause"}
        )

    def test_vcpkg_helper_ports_ship_nothing_and_need_no_review(self):
        self.assertEqual(port_licenses(self.tree("vcpkg-cmake", "zlib")), {"zlib": "Zlib"})

    def test_a_port_nobody_reviewed_fails_the_build(self):
        with self.assertRaisesRegex(ValueError, "libiconv"):
            port_licenses(self.tree("openssl", "libiconv"))

    def test_a_copyleft_port_fails_the_build(self):
        with self.assertRaisesRegex(ValueError, "copyleft"):
            port_licenses(self.tree("gettext"), {"gettext": "LGPL-2.1-or-later"})

    def test_every_requested_port_has_a_reviewed_license(self):
        for port in VCPKG_PORTS["postgresql"]:
            self.assertIn(port.split("[")[0], PORT_LICENSES)

    def test_the_copyleft_features_of_libxml2_and_libxslt_stay_off(self):
        ports = VCPKG_PORTS["postgresql"]
        self.assertIn("libxml2[core,zlib]", ports)
        self.assertIn("libxslt[core]", ports)


def pe_image(imports):
    """A minimal PE32+ Arm64 image whose one section holds an import directory naming `imports`."""
    section = bytearray(0x200)
    names = 20 * (len(imports) + 1)
    for index, name in enumerate(imports):
        struct.pack_into("<IIIII", section, 20 * index, 1, 0, 0, 0x1000 + names, 1)
        section[names : names + len(name) + 1] = name.encode() + b"\0"
        names += len(name) + 1
    image = bytearray(0x200)
    image[:2] = b"MZ"
    struct.pack_into("<I", image, 0x3C, 0x40)
    image[0x40:0x44] = b"PE\0\0"
    struct.pack_into("<HHIIIHH", image, 0x44, 0xAA64, 1, 0, 0, 0, 240, 0x22)
    struct.pack_into("<H", image, 0x58, 0x20B)
    struct.pack_into("<II", image, 0x58 + 112 + 8, 0x1000, 20 * (len(imports) + 1))
    struct.pack_into("<8sIIII", image, 0x58 + 240, b".idata", 0x200, 0x1000, 0x200, 0x200)
    return bytes(image + section)


class ImportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "archive"
        self.system = Path(temporary.name) / "System32"
        for folder in [self.root / "bin", self.root / "lib", self.system]:
            folder.mkdir(parents=True)
        (self.system / "KERNEL32.dll").touch()
        (self.system / "VCRUNTIME140.dll").touch()

    def test_the_import_directory_is_read(self):
        path = self.root / "bin/postgres.exe"
        path.write_bytes(pe_image(["KERNEL32.dll", "libssl-3-arm64.dll"]))
        self.assertEqual(imported_libraries(path), ["KERNEL32.dll", "libssl-3-arm64.dll"])

    def test_shipped_and_system_libraries_resolve(self):
        (self.root / "bin/postgres.exe").write_bytes(
            pe_image(["KERNEL32.dll", "VCRUNTIME140.dll", "api-ms-win-crt-runtime-l1-1-0.dll"])
        )
        (self.root / "bin/VCRUNTIME140.dll").write_bytes(pe_image(["KERNEL32.dll"]))
        (self.root / "lib/pgcrypto.dll").write_bytes(pe_image(["postgres.exe", "VCRUNTIME140.dll"]))
        verify_imports(self.root, self.root.parent, self.system)

    def test_a_runtime_only_the_machine_has_is_refused(self):
        (self.root / "bin/postgres.exe").write_bytes(pe_image(["KERNEL32.dll", "VCRUNTIME140.dll"]))
        with self.assertRaisesRegex(RuntimeError, "VCRUNTIME140"):
            verify_imports(self.root, self.root.parent, self.system)

    def test_a_library_nobody_ships_is_refused(self):
        (self.root / "bin/postgres.exe").write_bytes(pe_image(["libintl-8.dll"]))
        with self.assertRaisesRegex(RuntimeError, "libintl"):
            verify_imports(self.root, self.root.parent, self.system)


class ParserTests(unittest.TestCase):
    def test_flex_and_bison_targets_are_generated_alone(self):
        build = Path("/b")

        def target(name, files, command, kind="custom"):
            return {"name": name, "type": kind, "filename": files, "target_sources": [{"compiler": command}]}

        targets = [
            target(
                "scan",
                ["/b/src/backend/parser/scan.c"],
                ["python3", "src/tools/pgflex", "--flex", "win_flex"],
            ),
            target(
                "gram", ["/b/src/backend/parser/gram.c", "/b/src/backend/parser/gram.h"], ["win_bison.exe"]
            ),
            target("errcodes", ["/b/src/include/utils/errcodes.h"], ["perl", "generate-errcodes.pl"]),
            target("postgres", ["/b/src/backend/postgres.exe"], ["cl.exe"], "executable"),
        ]
        self.assertEqual(
            parser_outputs(targets, build), ["src/backend/parser/scan.c", "src/backend/parser/gram.c"]
        )

    def test_a_build_without_parsers_is_refused(self):
        with self.assertRaises(ValueError):
            parser_outputs([], Path("/b"))


class MysqlTestRunTests(unittest.TestCase):
    REPORT = """main.alter_table                         w1 [ pass ]    120
main.alter_table-big                     [ skipped ]  Test needs --big-test
main.mysql_client_test_comp              w3 [ fail ]
main.mysqldump-system 'win'              w1 [ pass ]    632
main.mysql_client_test_comp              w3 [ retry-pass ]  36207
main.flaky                               w2 [ fail ]
main.flaky                               w2 [ retry-fail ]
Completed: Failed 3/4 tests, 75.00% were successful.
"""

    def test_a_test_whose_last_attempt_failed_fails_and_a_retry_pass_does_not(self):
        self.assertEqual(mysql_test_failures(self.REPORT), ["main.flaky"])

    def test_a_run_without_its_summary_fails(self):
        with self.assertRaises(ValueError):
            mysql_test_failures(self.REPORT.replace("Completed:", "Aborted:"))

    def test_a_run_that_passed_nothing_fails(self):
        with self.assertRaises(ValueError):
            mysql_test_failures(
                "main.a  [ skipped ]  Requires debug build\nCompleted: All 0 tests were successful.\n"
            )


class BuildToolTests(unittest.TestCase):
    def test_the_locked_meson_and_ninja_enter_the_fingerprint(self):
        tools = build_tools()
        self.assertEqual(set(tools), {"meson", "ninja"})
        rows = cli.source_components("postgresql", "19.1", {"sha256": "c" * 64}, "arm64")
        self.assertEqual({row["name"]: row["version"] for row in rows if row["name"] in tools}, tools)


if __name__ == "__main__":
    unittest.main()
