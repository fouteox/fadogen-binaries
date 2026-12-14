"""Windows vendor archives resolve at plan time and may lag behind Homebrew."""

import importlib.util
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[2] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
from native_packages.common import read_json, write_json
from native_packages.homebrew import Unavailable
from native_packages.planning import archive_name, merge_results
from native_packages.vendor import REDIS_RELEASES, VendorSources, _request, build_windows, vendor_source
from test_planning import formula

spec = importlib.util.spec_from_file_location("package_services", SCRIPTS / "package-services.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


def sources(existing, releases=()):
    return VendorSources(probe=lambda url: url in existing, releases=lambda service: list(releases))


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

    def test_homebrew_version_is_used_when_the_vendor_publishes_it(self):
        resolver = sources({url("redis", "8.12.0")}, ["8.12.0", "8.10.3"])
        self.assertEqual(resolver.resolve("redis", "8", "8.12.0", "8.10.3")["version"], "8.12.0")

    def test_lagging_vendor_falls_back_to_its_newest_release_of_the_major(self):
        releases = ["9.0.0", "8.10.3", "8.10.2", "7.4.1", "redis7.0"]
        existing = {url("redis", version) for version in releases if version[0].isdigit()}
        source = sources(existing, releases).resolve("redis", "8", "8.12.0", "8.10.2")
        self.assertEqual(
            source,
            {
                "version": "8.10.3",
                "url": "https://github.com/zkteco-home/redis-windows/archive/refs/tags/8.10.3.zip",
                "root": "redis-windows-8.10.3",
            },
        )

    def test_published_version_serves_vendors_without_a_release_listing(self):
        source = sources({url("mysql", "8.4.13")}).resolve("mysql", "8", "8.4.14", "8.4.13")
        self.assertEqual(source["version"], "8.4.13")

    def test_no_existing_archive_in_the_major_is_unavailable(self):
        with self.assertRaisesRegex(Unavailable, "redis@8"):
            sources({url("redis", "7.4.1")}, ["7.4.1"]).resolve("redis", "8", "8.12.0")

    def test_build_refuses_a_source_that_does_not_match_the_version(self):
        package = {
            "id": "redis-8-windows-x86_64",
            "service": "redis",
            "version": "8.10.3",
            "source": {"url": url("redis", "8.12.0"), "root": "redis-windows-8.12.0"},
        }
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(ValueError, "differs"):
            build_windows(package, directory)


class WindowsPlanTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        write_json(self.directory / "api/redis.json", formula("redis", "8.12.0"))
        (self.directory / "metadata").mkdir()

    def plan(self, resolver, arch="x86_64"):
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
                "redis",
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
            cli.plan(arguments, sources=resolver, digest_of=digest_of)
        return read_json(self.directory / "plan.json")

    def test_lagging_vendor_keeps_the_published_archive_without_a_rebuild(self):
        resolver = sources({url("redis", "8.10.3")}, ["8.10.3"])
        document = self.plan(resolver)
        [package] = document["packages"]
        self.assertEqual(package["version"], "8.10.3")
        self.assertEqual(package["formula"], "redis")
        self.assertEqual(package["source"]["root"], "redis-windows-8.10.3")
        self.assertTrue(package["filename"].startswith("redis-8.10.3-"))
        self.assertEqual(document["lagging"][0]["homebrew"], "8.12.0")
        self.assertEqual(document["unavailable"], [])
        self.assertEqual(document["selected"], ["redis-8-windows-x86_64"])
        # The port ships binaries only: its source is the upstream release it lags at, hashed here.
        self.assertEqual(
            package["corresponding_sources"],
            [
                {
                    "name": "redis",
                    "file": "redis-8.10.3.tar.gz",
                    "upstream": "https://download.redis.io/releases/redis-8.10.3.tar.gz",
                    "sha256": "f" * 64,
                }
            ],
        )
        self.assertEqual(self.hashed, ["https://download.redis.io/releases/redis-8.10.3.tar.gz"])

        write_json(
            self.directory / "metadata/metadata-services-windows-x86_64.json",
            {"redis": {"8": {"latest": "8.10.3", "deps": package["deps"]}}},
        )
        self.assertEqual(self.plan(resolver)["selected"], [])

    def test_windows_arm64_serves_the_x64_archive_marked_as_emulated(self):
        resolver = sources({url("redis", "8.12.0")}, ["8.12.0"])
        x64 = self.plan(resolver)["packages"][0]
        [package] = self.plan(resolver, "arm64")["packages"]
        self.assertTrue(package["emulated"])
        self.assertNotIn("emulated", x64)
        self.assertEqual(package["source"], x64["source"])
        self.assertEqual(package["id"], "redis-8-windows-arm64")
        self.assertTrue(package["filename"].endswith("-windows-arm64.zip"))
        self.assertNotEqual(package["deps"], x64["deps"])
        receipt = package | {"sha256": "a" * 64, "verified_sha256": "a" * 64}
        receipt["filename"] = archive_name(package, receipt["sha256"])
        entry = merge_results({}, [receipt], [package])["windows-arm64"]["redis"]["8"]
        self.assertTrue(entry["emulated"])

    def test_missing_vendor_major_is_reported_as_unavailable(self):
        document = self.plan(sources(set()))
        self.assertEqual(document["packages"], [])
        self.assertEqual(document["unavailable"][0]["id"], "redis-8-windows-x86_64")


class GitHubTokenTests(unittest.TestCase):
    def test_the_release_listing_carries_the_workflow_token(self):
        with mock.patch.dict("os.environ", {"GH_TOKEN": "workflow-token"}, clear=True):
            request = _request(REDIS_RELEASES)
        self.assertEqual(request.get_header("Authorization"), "Bearer workflow-token")

    def test_github_token_stands_in_for_gh_token(self):
        with mock.patch.dict("os.environ", {"GITHUB_TOKEN": "actions-token"}, clear=True):
            request = _request(REDIS_RELEASES)
        self.assertEqual(request.get_header("Authorization"), "Bearer actions-token")

    def test_the_token_never_leaves_for_another_host(self):
        archive = vendor_source("redis", "8.6.2")[0]
        with mock.patch.dict("os.environ", {"GH_TOKEN": "workflow-token"}, clear=True):
            request = _request(archive, headers={"Range": "bytes=0-0"})
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(request.get_header("Range"), "bytes=0-0")

    def test_without_a_token_the_listing_stays_anonymous(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            request = _request(REDIS_RELEASES)
        self.assertIsNone(request.get_header("Authorization"))


if __name__ == "__main__":
    unittest.main()
