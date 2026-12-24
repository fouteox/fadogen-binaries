"""Windows vendor archives are pinned in the repository and may lag behind Homebrew."""

import importlib.util
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
from native_packages.common import read_json, write_json
from native_packages.homebrew import Unavailable
from native_packages.planning import archive_name, merge_results
from native_packages.vendor import PINS, build_windows, pinned_source, updated_pins, vendor_source
from test_planning import formula

spec = importlib.util.spec_from_file_location("package_services", SCRIPTS / "package-services.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


def url(service, version):
    return vendor_source(service, version)[0]


class VendorSourceTests(unittest.TestCase):
    def test_mysql_series_directory_ignores_oracle_fourth_component(self):
        self.assertEqual(
            vendor_source("mysql", "8.4.13.1"),
            (
                "https://cdn.mysql.com/Downloads/MySQL-8.4/mysql-8.4.13.1-winx64.zip",
                "mysql-8.4.13.1-winx64",
            ),
        )
        self.assertEqual(
            url("mysql", "9.7.4"), "https://cdn.mysql.com/Downloads/MySQL-9.7/mysql-9.7.4-winx64.zip"
        )

    def test_every_major_a_windows_target_repackages_is_pinned(self):
        config, pins = read_json(cli.CONFIG), read_json(PINS)
        for target in config["targets"]:
            if target["engine"] != "vendor":
                continue
            for service, majors in config["services"].items():
                compiled = target.get("compiled", {}).get(service, {}).get("majors", [])
                for major in majors:
                    if service in target.get("exclude", []) or major in compiled:
                        continue
                    with self.subTest(target=target["arch"], service=service, major=major):
                        source = pinned_source(service, major, pins)
                        self.assertEqual(source["version"].split(".")[0], major)
                        self.assertRegex(source["sha256"], r"^[a-f0-9]{64}$")

    def test_a_major_without_a_pin_is_unavailable(self):
        with self.assertRaisesRegex(Unavailable, "mysql@8"):
            pinned_source("mysql", "8", {"mysql": {"9": {"version": "9.7.4", "sha256": "a" * 64}}})

    def test_a_pin_moves_once_the_vendor_publishes_the_version_homebrew_serves(self):
        before = {"mysql": {"8": {"version": "8.4.13", "sha256": "a" * 64}}}
        for homebrew, existing, expected in [
            ("8.4.14", {url("mysql", "8.4.14")}, {"version": "8.4.14", "sha256": "b" * 64}),
            ("8.4.14", set(), before["mysql"]["8"]),
            # The archive of a pinned version is never read again, nor replaced by an older one.
            ("8.4.13", {url("mysql", "8.4.13")}, before["mysql"]["8"]),
            ("8.4.12", {url("mysql", "8.4.12")}, before["mysql"]["8"]),
            (None, set(), before["mysql"]["8"]),
        ]:
            with self.subTest(homebrew=homebrew, existing=existing):
                after = updated_pins(
                    before,
                    {("mysql", "8"): homebrew},
                    probe=lambda address, existing=existing: address in existing,
                    digest_of=lambda address: "b" * 64,
                )
                self.assertEqual(after, {"mysql": {"8": expected}})

    def test_the_updater_reports_what_it_moves_and_drops_the_majors_no_target_needs(self):
        with tempfile.TemporaryDirectory() as directory:
            pins = Path(directory) / "pins.json"
            stale = {"version": "7.0.1", "sha256": "a" * 64}
            write_json(pins, {"mysql": {"7": stale, "8": {"version": "8.4.13", "sha256": "a" * 64}}})
            arguments = cli.parser().parse_args(["update-vendors", "--pins", str(pins)])
            documents = {
                "mysql@8.4": formula("mysql@8.4", "8.4.14"),
                "mysql": formula("mysql", "9.7.4", siblings=["mysql@8.4"]),
            }
            output = io.StringIO()
            with redirect_stdout(output), redirect_stderr(io.StringIO()):
                cli.update_vendors(
                    arguments,
                    documents=documents,
                    probe=lambda address: True,
                    digest_of=lambda address: "b" * 64,
                )
            self.assertEqual(
                read_json(pins)["mysql"],
                {
                    "8": {"version": "8.4.14", "sha256": "b" * 64},
                    "9": {"version": "9.7.4", "sha256": "b" * 64},
                },
            )
            self.assertIn("mysql@8: 8.4.13 to 8.4.14", output.getvalue())
            self.assertIn("mysql@9: new to 9.7.4", output.getvalue())

    def test_build_refuses_a_source_that_does_not_match_the_version(self):
        package = {
            "id": "mysql-8-windows-x86_64",
            "service": "mysql",
            "version": "8.4.13",
            "source": {"url": url("mysql", "8.4.14"), "root": "mysql-8.4.14-winx64"},
        }
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(ValueError, "differs"):
            build_windows(package, directory)


class WindowsPlanTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        write_json(self.directory / "api/mysql@8.4.json", formula("mysql@8.4", "8.4.14"))
        write_json(self.directory / "api/mysql.json", formula("mysql", "9.7.4", siblings=["mysql@8.4"]))
        (self.directory / "metadata").mkdir()

    def plan(self, version, arch="x86_64", checksum="a" * 64):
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
                "mysql",
                "--majors",
                "8",
                "--os",
                "windows",
                "--arch",
                arch,
            ]
        )
        self.hashed = []

        def digest_of(url):
            self.hashed.append(url)
            return "f" * 64

        with redirect_stdout(io.StringIO()):
            cli.plan(
                arguments,
                pins={"mysql": {"8": {"version": version, "sha256": checksum}}} if version else {},
                digest_of=digest_of,
            )
        return read_json(self.directory / "plan.json")

    def test_lagging_vendor_keeps_the_published_archive_without_a_rebuild(self):
        document = self.plan("8.4.13")
        [package] = document["packages"]
        self.assertEqual(package["version"], "8.4.13")
        self.assertEqual(package["formula"], "mysql@8.4")
        self.assertEqual(package["source"]["root"], "mysql-8.4.13-winx64")
        self.assertTrue(package["filename"].startswith("mysql-8.4.13-"))
        self.assertEqual(document["lagging"][0]["homebrew"], "8.4.14")
        self.assertEqual(document["unavailable"], [])
        self.assertEqual(document["selected"], ["mysql-8-windows-x86_64"])
        # Its source is the upstream release it lags at, hashed here.
        self.assertEqual(
            package["corresponding_sources"],
            [
                {
                    "name": "mysql",
                    "file": "mysql-8.4.13.tar.gz",
                    "upstream": "https://cdn.mysql.com/Downloads/MySQL-8.4/mysql-8.4.13.tar.gz",
                    "sha256": "f" * 64,
                }
            ],
        )
        self.assertEqual(self.hashed, ["https://cdn.mysql.com/Downloads/MySQL-8.4/mysql-8.4.13.tar.gz"])

        write_json(
            self.directory / "metadata/metadata-services-windows-x86_64.json",
            {"mysql": {"8": {"latest": "8.4.13", "deps": package["deps"]}}},
        )
        self.assertEqual(self.plan("8.4.13")["selected"], [])
        # The checksum enters the fingerprint: another content is another package.
        self.assertEqual(self.plan("8.4.13", checksum="b" * 64)["selected"], ["mysql-8-windows-x86_64"])

    def test_windows_arm64_serves_the_x64_archive_marked_as_emulated(self):
        x64 = self.plan("8.4.14")["packages"][0]
        [package] = self.plan("8.4.14", "arm64")["packages"]
        self.assertTrue(package["emulated"])
        self.assertNotIn("emulated", x64)
        self.assertEqual(package["source"], x64["source"])
        self.assertEqual(package["id"], "mysql-8-windows-arm64")
        self.assertTrue(package["filename"].endswith("-windows-arm64.zip"))
        self.assertNotEqual(package["deps"], x64["deps"])
        receipt = package | {"sha256": "a" * 64, "verified_sha256": "a" * 64}
        receipt["filename"] = archive_name(package, receipt["sha256"])
        entry = merge_results({}, [receipt], [package])["windows-arm64"]["mysql"]["8"]
        self.assertTrue(entry["emulated"])

    def test_a_major_without_a_pin_is_reported_as_unavailable(self):
        document = self.plan(None)
        self.assertEqual(document["packages"], [])
        self.assertEqual(document["unavailable"][0]["id"], "mysql-8-windows-x86_64")


if __name__ == "__main__":
    unittest.main()
