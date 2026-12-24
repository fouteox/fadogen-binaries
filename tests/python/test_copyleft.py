"""Copyleft packages name their corresponding source, mirrored before any catalogue refers to it."""

import hashlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
from native_packages.common import read_json, write_json
from native_packages.copyleft import (
    HomebrewSources,
    copyleft,
    file_name,
    published,
    resources,
    source,
    source_key,
    vendor_sources,
)
from native_packages.homebrew import FormulaAPI, Unavailable
from native_packages.lifecycle import maintained
from runtime_packages.catalogues import catalogue_name
from runtime_packages.planning import declared_sources
from runtime_packages.storage import reconcile
from test_planning import formula, package
from test_runtime_catalogues import CORRESPONDING, spc_receipt
from test_runtime_catalogues import package as runtime_package
from test_runtime_catalogues import receipt as runtime_receipt
from test_storage import MemoryStore, built, catalogue_key, entry

spec = importlib.util.spec_from_file_location("package_services", SCRIPTS / "package-services.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)

COMMIT = "1" * 40
TAGS = ["arm64_linux"]
FORMULA_TEXT = """class Server < Formula
  url "https://example.test/server-1.0.tar.gz"
  sha256 "SOURCE"

  resource "plugin" do
    url "https://example.test/plugin-2.0.tar.gz"
    sha256 "PLUGIN"

    livecheck do
      url :url
    end
  end

  def install
    resource("plugin").stage { system "make" }
  end
end
"""


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def server_formula(license="GPL-2.0-only", text=FORMULA_TEXT, **changes):
    document = formula(
        "server@1",
        "1.0",
        license=license,
        bottles={"arm64_linux": {"url": "https://example.test/bottle", "sha256": "a" * 64}},
    )
    document.update(
        urls={"stable": {"url": "https://example.test/server-1.0.tar.gz", "checksum": "b" * 64}},
        tap_git_head=COMMIT,
        ruby_source_path="Formula/s/server@1.rb",
        ruby_source_checksum={"sha256": sha(text)},
        patches=[
            {"strip": "p1", "url": "https://example.test/fix.patch?full_index=1", "sha256": "c" * 64},
            {"strip": "p1", "file": "Patches/server/local.diff"},
            {"strip": "p0", "type": "DATA"},
        ],
        local_patch_checksums={"Patches/server/local.diff": "d" * 64},
    )
    document.update(changes)
    return document


def gcc():
    """Homebrew's implicit Linux runtime, under the GCC runtime exception."""
    return formula(
        "gcc",
        "16.2.0",
        license="GPL-3.0-or-later WITH GCC-exception-3.1",
        bottles={"arm64_linux": {"url": "https://example.test/gcc", "sha256": "9" * 64}},
    )


def formula_files(text=FORMULA_TEXT):
    url = f"https://raw.githubusercontent.com/Homebrew/homebrew-core/{COMMIT}/Formula/s/server@1.rb"
    text = text.replace("SOURCE", "b" * 64).replace("PLUGIN", "e" * 64)
    return url, text


class LicenseTests(unittest.TestCase):
    def test_a_named_gpl_lgpl_or_agpl_license_needs_its_source(self):
        for expression in [
            "GPL-2.0-only",
            "LGPL-2.1-or-later",
            "AGPL-3.0-only AND Apache-2.0 AND MIT",
            "(BSD-3-Clause OR GPL-2.0-only) AND MIT",
            "GPL-2.0-only WITH Universal-FOSS-exception-1.0",
            "(GPL-2.0-or-later WITH Linux-syscall-note) AND MIT",
        ]:
            with self.subTest(expression=expression):
                self.assertTrue(copyleft(expression, "component"))

    def test_permissive_licenses_need_no_source(self):
        for expression in [
            "MIT",
            "Apache-2.0",
            "PostgreSQL",
            "LicenseRef-Homebrew-public-domain",
            "GPL-CC-1.0",
        ]:
            with self.subTest(expression=expression):
                self.assertFalse(copyleft(expression, "component"))

    def test_the_gcc_runtime_exception_lifts_the_source_obligation_alone(self):
        self.assertFalse(copyleft("GPL-3.0-or-later WITH GCC-exception-3.1", "gcc"))
        self.assertTrue(copyleft("GPL-3.0-or-later WITH GCC-exception-3.1 AND LGPL-2.1-or-later", "gcc"))

    def test_a_component_without_a_license_cannot_be_tested(self):
        for expression in [None, "", "  "]:
            with self.subTest(expression=expression), self.assertRaisesRegex(Unavailable, "no license"):
                copyleft(expression, "component")


class FileNameTests(unittest.TestCase):
    def test_upstream_names_are_kept_and_tag_archives_named_like_their_forge_does(self):
        self.assertEqual(
            file_name("https://archive.mariadb.org/mariadb-12.3.4/source/mariadb-12.3.4.tar.gz"),
            "mariadb-12.3.4.tar.gz",
        )
        self.assertEqual(
            file_name("https://github.com/typesense/typesense/archive/refs/tags/v30.2.tar.gz"),
            "typesense-30.2.tar.gz",
        )
        self.assertEqual(
            file_name("https://git.deuxfleurs.fr/Deuxfleurs/garage/archive/v2.6.0.tar.gz"),
            "garage-2.6.0.tar.gz",
        )
        self.assertEqual(
            file_name("https://github.com/MariaDB/server/commit/5ca4ab6.patch?full_index=1"), "5ca4ab6.patch"
        )

    def test_unsafe_key_characters_are_replaced(self):
        self.assertEqual(
            file_name(
                f"https://raw.githubusercontent.com/Homebrew/homebrew-core/{COMMIT}/Formula/m/mysql@8.4.rb"
            ),
            "mysql_8.4.rb",
        )
        with self.assertRaises(Unavailable):
            file_name("https://example.test/")

    def test_a_source_needs_a_published_digest(self):
        with self.assertRaisesRegex(Unavailable, "no SHA-256"):
            source("server", "https://example.test/server.tar.gz", None)
        with self.assertRaises(Unavailable):
            source("server", "ftp://example.test/server.tar.gz", "a" * 64)


class HomebrewSourceTests(unittest.TestCase):
    def sources(self, document, text=FORMULA_TEXT):
        url, body = formula_files(text)
        document["ruby_source_checksum"] = {"sha256": sha(body)}
        api = FormulaAPI(documents={document["name"]: document, "gcc": gcc()})
        fetched = []

        def fetch(requested):
            fetched.append(requested)
            if requested != url:
                raise AssertionError(f"Unexpected download: {requested}")
            return body.encode()

        return HomebrewSources(api, fetch=fetch), api, fetched

    def test_a_copyleft_bottle_names_archive_formula_patches_and_resources(self):
        sources, api, _ = self.sources(server_formula())
        components = api.closure("server@1", TAGS)
        self.assertEqual({row["name"] for row in components}, {"server@1", "gcc"})
        entries = sources.closure(components, TAGS)
        tap = f"https://raw.githubusercontent.com/Homebrew/homebrew-core/{COMMIT}/"
        self.assertEqual(
            {(row["file"], row["upstream"], row["sha256"]) for row in entries},
            {
                ("server-1.0.tar.gz", "https://example.test/server-1.0.tar.gz", "b" * 64),
                ("server_1.rb", tap + "Formula/s/server@1.rb", sha(formula_files()[1])),
                ("fix.patch", "https://example.test/fix.patch?full_index=1", "c" * 64),
                ("local.diff", tap + "Patches/server/local.diff", "d" * 64),
                ("plugin-2.0.tar.gz", "https://example.test/plugin-2.0.tar.gz", "e" * 64),
            },
        )
        self.assertEqual({row["name"] for row in entries}, {"server@1"})

    def test_permissive_and_gcc_runtime_bottles_name_no_source(self):
        for license in ["MIT", "GPL-3.0-or-later WITH GCC-exception-3.1"]:
            with self.subTest(license=license):
                sources, api, fetched = self.sources(server_formula(license))
                self.assertEqual(sources.closure(api.closure("server@1", TAGS), TAGS), [])
                self.assertEqual(fetched, [])

    def test_a_dependency_bottle_is_tested_like_the_main_one(self):
        dependency = server_formula("LGPL-2.1-or-later")
        main = formula("main", "1", deps=["server@1"], bottles=dependency["bottle"]["stable"]["files"])
        sources, api, _ = self.sources(dependency)
        api.documents["main"] = main
        entries = sources.closure(api.closure("main", TAGS), TAGS)
        self.assertEqual({row["name"] for row in entries}, {"server@1"})

    def test_patches_follow_the_variation_of_the_bottle_platform(self):
        document = server_formula(variations={"arm64_linux": {"patches": [], "local_patch_checksums": {}}})
        sources, api, _ = self.sources(document)
        files = {row["file"] for row in sources.closure(api.closure("server@1", TAGS), TAGS)}
        self.assertFalse({"fix.patch", "local.diff"} & files)

    def test_a_missing_upstream_checksum_fails_the_package(self):
        document = server_formula()
        document["urls"]["stable"]["checksum"] = None
        sources, api, _ = self.sources(document)
        with self.assertRaisesRegex(Unavailable, "no SHA-256"):
            sources.closure(api.closure("server@1", TAGS), TAGS)

    def test_a_tap_patch_without_its_checksum_fails_the_package(self):
        sources, api, _ = self.sources(server_formula(local_patch_checksums={}))
        with self.assertRaisesRegex(Unavailable, "no SHA-256"):
            sources.closure(api.closure("server@1", TAGS), TAGS)

    def test_a_formula_file_that_differs_from_its_checksum_fails_the_package(self):
        sources, api, _ = self.sources(server_formula())
        api.documents["server@1"]["ruby_source_checksum"] = {"sha256": "f" * 64}
        with self.assertRaisesRegex(Unavailable, "differs"):
            sources.closure(api.closure("server@1", TAGS), TAGS)

    def test_a_resource_the_parser_cannot_read_fails_the_package(self):
        for block in [
            '  resource "git" do\n    url "https://example.test/repo.git", tag: "v1"\n  end\n',
            '  resource "arm" do\n    on_arm do\n      url "https://example.test/a.tgz"\n'
            '      sha256 "' + "a" * 64 + '"\n    end\n  end\n',
            "  resource name do\n  end\n",
        ]:
            with self.subTest(block=block), self.assertRaises(Unavailable):
                resources(f"class Server < Formula\n{block}end\n", "server")

    def test_resource_usage_and_embedded_patches_are_not_declarations(self):
        text = (
            'class Server < Formula\n  def install\n    resource("plugin").stage {}\n  end\nend\n'
            "__END__\n resource nothing here\n"
        )
        self.assertEqual(resources(text, "server"), [])


class VendorSourceTests(unittest.TestCase):
    def test_the_homebrew_checksum_serves_a_vendor_release_of_the_same_version(self):
        document = formula("mariadb@12.3", "12.3.4")
        url = "https://archive.mariadb.org/mariadb-12.3.4/source/mariadb-12.3.4.tar.gz"
        document["urls"] = {"stable": {"url": url, "checksum": "a" * 64}}
        entries = vendor_sources("mariadb", "12.3.4", "GPL-2.0-only", document, self.fail)
        self.assertEqual(entries, [source("mariadb", url, "a" * 64)])

    def test_a_lagging_vendor_release_is_hashed_at_plan_time(self):
        document = formula("mysql@8.4", "8.4.14")
        entries = vendor_sources(
            "mysql",
            "8.4.13.1",
            "GPL-2.0-only WITH Universal-FOSS-exception-1.0",
            document,
            lambda url: "f" * 64,
        )
        self.assertEqual(
            entries[0]["upstream"], "https://cdn.mysql.com/Downloads/MySQL-8.4/mysql-8.4.13.1.tar.gz"
        )
        self.assertEqual(entries[0]["sha256"], "f" * 64)

    def test_a_permissive_vendor_names_no_source_and_an_unmapped_copyleft_one_is_refused(self):
        self.assertEqual(vendor_sources("postgresql", "18.1", "PostgreSQL", {}, self.fail), [])
        with self.assertRaisesRegex(ValueError, "No source release"):
            vendor_sources("postgresql", "18.1", "GPL-2.0-only", formula("postgresql@18", "18.1"), self.fail)

    def test_runtime_tools_outside_homebrew_name_the_source_their_license_requires(self):
        class Cache:
            def source(self, url):
                return {"url": url, "sha256": "f" * 64}

        self.assertEqual(declared_sources("composer", "MIT", Cache()), [])
        [typesense] = declared_sources("typesense", "GPL-3.0-only", Cache(), tag="v30.2")
        self.assertEqual(
            typesense["upstream"], "https://github.com/typesense/typesense/archive/refs/tags/v30.2.tar.gz"
        )
        self.assertEqual(typesense["file"], "typesense-30.2.tar.gz")
        with self.assertRaisesRegex(ValueError, "No source release"):
            declared_sources("reverb", "AGPL-3.0-only", Cache())

    def test_every_service_of_a_vendor_target_declares_its_license(self):
        config = read_json(cli.CONFIG)
        cli.vendor_licenses(config)
        windows = next(target for target in config["targets"] if target["engine"] == "vendor")
        del windows["licenses"]["redis"]
        with self.assertRaisesRegex(ValueError, "redis"):
            cli.vendor_licenses(config)

    def test_every_runtime_tool_outside_homebrew_declares_its_license(self):
        from runtime_packages.planning import plan

        config = read_json(SCRIPTS.parent / "config/runtimes.json")
        self.assertEqual(set(config["licenses"]), set(config["tools"]) - {"garage", "sshpass"})
        del config["licenses"]["typesense"]
        with tempfile.TemporaryDirectory() as cache, self.assertRaisesRegex(ValueError, "typesense"):
            plan(config, cache)


class PlanTests(unittest.TestCase):
    def test_a_missing_upstream_checksum_reports_the_package_unavailable(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            config = directory / "services.json"
            target = {"os": "linux", "arch": "arm64", "runner": "ubuntu", "tags": TAGS, "engine": "homebrew"}
            write_json(config, {"services": {"server": ["1"]}, "targets": [target]})
            document = server_formula()
            document["name"] = "server"
            document["urls"]["stable"]["checksum"] = None
            write_json(directory / "api/server.json", document)
            write_json(directory / "api/gcc.json", gcc())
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
                ]
            )
            with patch.object(cli, "CONFIG", config), redirect_stdout(io.StringIO()):
                cli.plan(arguments, fetch=lambda url: self.fail(f"Unexpected download: {url}"))
            plan = read_json(directory / "plan.json")
        self.assertEqual(plan["packages"], [])
        self.assertEqual(plan["unavailable"][0]["id"], "server-1-linux-arm64")
        self.assertIn("no SHA-256", plan["unavailable"][0]["reason"])


def with_sources(row, *files):
    """A planned package naming upstream files whose bytes are their own names."""
    row = dict(row)
    row["corresponding_sources"] = [
        source(row["service"], f"https://example.test/{name}", sha(name)) for name in files
    ]
    return row


def source_object(name):
    return f"sources/{sha(name)}/{name}"


MAINTAINED = maintained("redis", "8", {"name": "redis"})


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "services": {"redis": ["8"]},
            "targets": [{"os": "darwin", "arch": "arm64"}, {"os": "linux", "arch": "arm64"}],
        }
        self.old = "redis-8.0.1-darwin-arm64.tar.gz"
        self.store = MemoryStore(
            {
                catalogue_key("darwin-arm64"): json.dumps({"redis": {"8": entry(self.old)}}),
                catalogue_key("linux-arm64"): "{}",
                self.old: "archive",
            }
        )
        self.store.upstream = {
            f"https://example.test/{name}": name for name in ["redis-8.10.1.tar.gz", "redis.rb"]
        }

    def reconcile(self, packages, receipts, *, lifecycle=MAINTAINED):
        """A publication under the lifecycle a plan records for every major it covers."""
        plan = {"packages": packages, "lifecycle": [lifecycle]}
        return self.store.reconcile_metadata(self.config, plan, receipts)

    def built(self, **changes):
        row = with_sources(package(**changes), "redis-8.10.1.tar.gz", "redis.rb")
        result = {**row, "sha256": "c" * 64, "verified_sha256": "c" * 64}
        self.store.objects[row["filename"]] = "new archive"
        return row, result

    def catalogue(self, target):
        return json.loads(self.store.objects[catalogue_key(target)])

    def test_sources_are_uploaded_before_the_catalogue_that_lists_them(self):
        row, result = self.built()
        report = self.reconcile([row], [result])
        self.assertEqual(report["unmirrored"], {})
        uploads = [call[call.index("--key") + 1] for call in self.store.calls if call[1] == "put-object"]
        self.assertLess(
            max(uploads.index(source_object(name)) for name in ["redis-8.10.1.tar.gz", "redis.rb"]),
            uploads.index(catalogue_key("darwin-arm64")),
        )
        listed = self.catalogue("darwin-arm64")["redis"]["8"]["sources"]
        self.assertEqual(listed, [published(item) for item in row["corresponding_sources"]])
        self.assertEqual(
            listed[0]["url"],
            f"https://binaries.fadogen.app/sources/{sha('redis-8.10.1.tar.gz')}/redis-8.10.1.tar.gz",
        )
        self.assertEqual(self.store.objects[source_object("redis.rb")], "redis.rb")

    def test_a_source_already_mirrored_is_not_uploaded_again(self):
        darwin, darwin_result = self.built()
        linux, linux_result = self.built(os="linux", arch="arm64", runner="ubuntu-24.04-arm")
        self.store.objects[source_object("redis.rb")] = "redis.rb"
        self.reconcile([darwin, linux], [darwin_result, linux_result])
        uploads = [call[call.index("--key") + 1] for call in self.store.calls if call[1] == "put-object"]
        self.assertEqual(
            [key for key in uploads if key.startswith("sources/")], [source_object("redis-8.10.1.tar.gz")]
        )
        for target in ["darwin-arm64", "linux-arm64"]:
            self.assertEqual(len(self.catalogue(target)["redis"]["8"]["sources"]), 2)

    def test_an_entry_built_from_the_planned_inputs_gains_its_sources_without_a_rebuild(self):
        row = with_sources(package(), "redis-8.10.1.tar.gz", "redis.rb")
        current = {**entry(row["filename"]), "latest": row["version"], "deps": row["deps"]}
        self.store.objects[catalogue_key("darwin-arm64")] = json.dumps({"redis": {"8": current}})
        self.store.objects[row["filename"]] = "archive"
        self.reconcile([row], [])
        self.assertEqual(len(self.catalogue("darwin-arm64")["redis"]["8"]["sources"]), 2)

    def test_a_source_that_cannot_be_mirrored_keeps_the_published_entry_and_is_reported(self):
        row, result = self.built()
        del self.store.upstream["https://example.test/redis.rb"]
        report = self.reconcile([row], [result])
        self.assertEqual(list(report["unmirrored"]), [source_object("redis.rb")])
        self.assertEqual(self.catalogue("darwin-arm64")["redis"]["8"]["filename"], self.old)
        self.assertIn(self.old, self.store.objects)
        self.assertNotIn(row["filename"], self.store.objects)
        # The source mirrored for the rejected package is referenced by nothing yet.
        self.assertNotIn(source_object("redis-8.10.1.tar.gz"), self.store.objects)

    def test_bytes_that_differ_from_the_plan_are_never_mirrored(self):
        row, result = self.built()
        self.store.upstream["https://example.test/redis.rb"] = "tampered"
        report = self.reconcile([row], [result])
        self.assertIn("mismatch", report["unmirrored"][source_object("redis.rb")])
        self.assertNotIn(source_object("redis.rb"), self.store.objects)

    def test_the_command_fails_after_publishing_what_it_could(self):
        row, _ = self.built()
        del self.store.upstream["https://example.test/redis.rb"]
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            config = directory / "services.json"
            write_json(config, self.config)
            write_json(directory / "plan.json", {"packages": [row], "lifecycle": []})
            (directory / "receipts").mkdir()
            result = built(row, directory / "receipts", "archive")
            write_json(directory / "receipts/redis.json", result)
            arguments = cli.parser().parse_args(
                ["publish-metadata", "--plan", "plan.json", "--receipts", "receipts"]
            )
            with (
                chdir(directory),
                patch.object(cli, "CONFIG", config),
                patch.object(cli, "store", return_value=self.store),
                redirect_stdout(io.StringIO()),
                self.assertRaisesRegex(RuntimeError, "Sources not mirrored"),
            ):
                arguments.handler(arguments)
        self.assertIn(catalogue_key("linux-arm64"), self.store.objects)

    def test_a_source_another_catalogue_lists_is_never_deleted(self):
        shared = source_object("readline-8.3.tar.gz")
        garage = {
            "latest": "2.6.0",
            "filename": "garage-2.6.0-linux-arm64.tar.gz",
            "sources": [
                {
                    "name": "readline",
                    "url": "https://binaries.fadogen.app/" + shared,
                    "sha256": sha("readline-8.3.tar.gz"),
                }
            ],
        }
        self.store.objects.update({"metadata-garage-linux-arm64.json": json.dumps(garage), shared: "bytes"})
        self.reconcile([], [])
        self.assertIn(shared, self.store.objects)

    def test_a_source_no_catalogue_lists_anymore_is_deleted_after_the_archives(self):
        stale = source_object("redis-8.0.1.tar.gz")
        listed = {
            **entry(self.old),
            "sources": [
                published(
                    source("redis", "https://example.test/redis-8.0.1.tar.gz", sha("redis-8.0.1.tar.gz"))
                )
            ],
        }
        self.store.objects.update(
            {catalogue_key("darwin-arm64"): json.dumps({"redis": {"8": listed}}), stale: "bytes"}
        )
        row, result = self.built()
        self.reconcile([row], [result])
        self.assertNotIn(stale, self.store.objects)
        self.assertNotIn(self.old, self.store.objects)
        deleted = [key for batch in self.store.deleted_batches for key in batch]
        self.assertLess(deleted.index(self.old), deleted.index(stale))
        self.assertIn(source_object("redis.rb"), self.store.objects)

    def test_a_source_the_retained_entry_lists_survives_a_failed_rebuild(self):
        kept = source_object("redis-8.0.1.tar.gz")
        listed = {
            **entry(self.old),
            "sources": [
                published(
                    source("redis", "https://example.test/redis-8.0.1.tar.gz", sha("redis-8.0.1.tar.gz"))
                )
            ],
        }
        self.store.objects.update(
            {catalogue_key("darwin-arm64"): json.dumps({"redis": {"8": listed}}), kept: "bytes"}
        )
        row, _ = self.built()
        self.reconcile([row], [])
        self.assertIn(kept, self.store.objects)
        self.assertEqual(self.catalogue("darwin-arm64")["redis"]["8"]["sources"], listed["sources"])

    def test_a_retired_major_keeps_the_sources_of_its_frozen_archive(self):
        kept = source_object("redis-8.0.1.tar.gz")
        upstream = source("redis", "https://example.test/redis-8.0.1.tar.gz", sha("redis-8.0.1.tar.gz"))
        listed = {**entry(self.old), "sources": [published(upstream)]}
        self.store.objects.update(
            {catalogue_key("darwin-arm64"): json.dumps({"redis": {"8": listed}}), kept: "bytes"}
        )
        self.reconcile([], [], lifecycle={**MAINTAINED, "retired": True, "disableDate": "2026-12-01"})
        published_entry = self.catalogue("darwin-arm64")["redis"]["8"]
        self.assertEqual(published_entry["sources"], listed["sources"])
        self.assertEqual(published_entry["disableDate"], "2026-12-01")
        self.assertIn(kept, self.store.objects)

    def test_an_unrecognized_key_under_sources_is_left_alone(self):
        foreign = {"sources/readme.txt": "notes", f"sources/{'a' * 64}/nested/file.tar.gz": "other"}
        self.store.objects.update(foreign)
        self.reconcile([], [])
        self.assertTrue(set(foreign).issubset(self.store.objects))

    def test_a_malformed_source_reference_refuses_source_cleanup(self):
        stale = source_object("orphan.tar.gz")
        broken = {
            "latest": "2.6.0",
            "filename": "garage.tar.gz",
            "sources": [{"url": "https://elsewhere.test/x"}],
        }
        self.store.objects.update({"metadata-garage-linux-arm64.json": json.dumps(broken), stale: "bytes"})
        with self.assertRaisesRegex(ValueError, "Invalid source reference"):
            self.reconcile([], [])
        self.assertIn(stale, self.store.objects)


class RuntimePublicationTests(unittest.TestCase):
    def test_runtime_sources_are_mirrored_listed_and_cleaned_like_service_sources(self):
        row = with_sources(
            runtime_package("typesense", os="linux", arch="arm64", version="30.2"), "typesense-30.2.tar.gz"
        )
        name = catalogue_name(row)
        stale = source_object("typesense-30.1.tar.gz")
        old = {
            "latest": "30.1",
            "filename": "typesense-30.1-linux-arm64.tar.gz",
            "sources": [
                published(
                    source(
                        "typesense",
                        "https://example.test/typesense-30.1.tar.gz",
                        sha("typesense-30.1.tar.gz"),
                    )
                )
            ],
        }
        store = MemoryStore(
            {
                name: json.dumps(old),
                old["filename"]: "old",
                stale: "old source",
                runtime_receipt(row)["filename"]: "new",
            }
        )
        store.upstream = {"https://example.test/typesense-30.2.tar.gz": "typesense-30.2.tar.gz"}
        report = reconcile(store, [row], [runtime_receipt(row)], tools=["typesense"])
        self.assertEqual(report["unmirrored"], {})
        self.assertEqual(
            json.loads(store.objects[name])["sources"],
            [published(item) for item in row["corresponding_sources"]],
        )
        self.assertIn(source_object("typesense-30.2.tar.gz"), store.objects)
        self.assertNotIn(stale, store.objects)

    def php(self):
        row = runtime_package("php", os="linux", arch="arm64", major="8.5", version="8.5.10")
        row.update(engine="spc", releaseDate="27 Aug 2026", extensions=["sodium"], incompatible={})
        snapshot = [{"name": "libsodium", "kind": "source", "version": "1.0.21", "sha256": "d" * 64}]
        return row, spc_receipt(row, snapshot)

    def stage(self, directory, entries):
        for item in entries:
            path = Path(directory) / source_key(item)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(item["file"])

    def test_compiled_php_publishes_the_sources_its_build_staged(self):
        row, receipt = self.php()
        orphan = source_object("orphan.tar.gz")
        store = MemoryStore({catalogue_name(row): "{}", orphan: "bytes", receipt["filename"]: "new"})
        with tempfile.TemporaryDirectory() as staged:
            self.stage(staged, CORRESPONDING)
            report = reconcile(store, [row], [receipt], tools=["php"], staged=staged)
        self.assertEqual(report["unmirrored"], {})
        record = json.loads(store.objects[catalogue_name(row)])["8.5"]
        self.assertEqual(record["sources"], [published(item) for item in CORRESPONDING])
        self.assertEqual(record["sources"][0]["version"], "8.5.10")
        for item in CORRESPONDING:
            self.assertEqual(store.objects[source_key(item)], item["file"])
        self.assertNotIn(orphan, store.objects)

    def test_a_php_source_no_build_staged_keeps_the_published_record(self):
        row, receipt = self.php()
        previous = {"8.5": {"latest": "8.5.9", "filename": "php-old.tar.gz", "deps": "e" * 64}}
        store = MemoryStore(
            {catalogue_name(row): json.dumps(previous), "php-old.tar.gz": "old", receipt["filename"]: "new"}
        )
        with tempfile.TemporaryDirectory() as staged:
            self.stage(staged, CORRESPONDING[:2])
            report = reconcile(store, [row], [receipt], tools=["php"], staged=staged)
        self.assertEqual(list(report["unmirrored"]), [source_key(CORRESPONDING[2])])
        self.assertEqual(json.loads(store.objects[catalogue_name(row)]), previous)


class KeyTests(unittest.TestCase):
    def test_keys_are_content_addressed_under_sources(self):
        entry_ = source("redis", "https://download.redis.io/releases/redis-8.12.1.tar.gz", "a" * 64)
        self.assertEqual(source_key(entry_), f"sources/{'a' * 64}/redis-8.12.1.tar.gz")


if __name__ == "__main__":
    unittest.main()
