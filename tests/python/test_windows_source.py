"""Windows majors that no vendor builds for the target compile from their source release."""

import importlib.util
import io
import json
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
    packager_digest,
    port_licenses,
    source_release,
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


if __name__ == "__main__":
    unittest.main()
