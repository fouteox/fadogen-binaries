"""What each Windows archive keeps, decided once by windows_files.py for every builder."""

import json
import os
import shlex
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[2] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
from native_packages import windows_files
from native_packages.vendor import build_windows, vendor_source, verify_windows
from native_packages.windows_files import (
    MARIADB_CLIENT_PLUGINS,
    REQUIRED,
    check_zip,
    imported_libraries,
    kept,
    prune_tree,
    prune_zip,
    rule_for,
    unresolved_imports,
)

# The Windows archives published on 2026-12-16, and the official PHP 8.3.38
# laid out as its package, as file names with the DLLs each image imports,
# without the core system DLLs every image imports. Other files are listed only
# at the root or where a rule names them.
LAYOUTS = json.loads((Path(__file__).parent / "fixtures/windows-layouts.json").read_text())


def pe_image(imports=(), machine=0x8664):
    """A PE32+ image whose import directory names `imports`."""
    section_rva, section_raw = 0x1000, 0x200
    descriptors = 20 * (len(imports) + 1)
    names, offsets = b"", []
    for name in imports:
        offsets.append(section_rva + descriptors + len(names))
        names += name.encode("ascii") + b"\0"
    body = b"".join(struct.pack("<IIIII", 0, 0, 0, offset, 0) for offset in offsets)
    body += b"\0" * 20 + names
    optional = bytearray(240)
    struct.pack_into("<H", optional, 0, 0x20B)
    struct.pack_into("<I", optional, 108, 16)
    struct.pack_into("<II", optional, 112 + 8, section_rva if imports else 0, len(body))
    header = bytearray(64)
    header[:2] = b"MZ"
    struct.pack_into("<I", header, 0x3C, 64)
    file_header = struct.pack("<4sHHIIIHH", b"PE\0\0", machine, 1, 0, 0, 0, len(optional), 0x22)
    section = struct.pack(
        "<8sIIIIIIHHI", b".idata", len(body), section_rva, len(body), section_raw, 0, 0, 0, 0, 0
    )
    image = bytes(header) + file_header + bytes(optional) + section
    return image + b"\0" * (section_raw - len(image)) + body


def service_of(layout):
    return layout.split("-")[0]


class RulesTests(unittest.TestCase):
    def test_globs_match_one_segment_or_many_without_regard_to_case(self):
        self.assertFalse(kept("mariadb", "bin/MySQLDump.exe"))
        self.assertTrue(kept("mariadb", "bin/MariaDBd.exe"))
        # `*` stays inside a segment: bin/*.exe says nothing of a deeper file.
        self.assertTrue(kept("mariadb", "bin/sub/tool.exe"))
        self.assertFalse(kept("mariadb", "lib/plugin/deep/ha_x.dll"))
        self.assertFalse(kept("postgresql", "pgAdmin 4/python/Lib/site.py"))
        self.assertTrue(kept("postgresql", "pgAdmin 4.txt"))
        # A service without rules keeps everything.
        self.assertTrue(kept("mysql", "bin/mysqlpump.exe"))

    def test_every_rule_says_why(self):
        for service, rules in windows_files.RULES.items():
            for rule in rules:
                with self.subTest(service=service, pattern=rule.pattern):
                    self.assertGreater(len(rule.why), 10)

    def test_no_rule_leaves_out_a_required_file(self):
        for service, paths in REQUIRED.items():
            for path in paths:
                with self.subTest(path=path):
                    self.assertTrue(kept(service, path), rule_for(service, path))


class PublishedLayoutTests(unittest.TestCase):
    """The rules applied to the archives as they are published."""

    def pruned(self, layout):
        service = service_of(layout)
        return {path: imports for path, imports in LAYOUTS[layout].items() if kept(service, path)}

    def test_each_archive_keeps_what_the_application_runs_and_every_library_it_loads(self):
        for layout in LAYOUTS:
            with self.subTest(layout=layout):
                service = service_of(layout)
                files = self.pruned(layout)
                self.assertLessEqual(set(REQUIRED[service]), set(files))
                images = {path: pe_image(imports) for path, imports in files.items() if imports is not None}
                self.assertEqual(unresolved_imports(service, images, {Path(path).name for path in files}), {})

    def test_leaving_out_a_library_an_image_loads_is_caught(self):
        files = self.pruned("mariadb-12.3.4-windows-arm64")
        del files["bin/libssl-3-arm64.dll"]
        images = {path: pe_image(imports) for path, imports in files.items() if imports is not None}
        missing = unresolved_imports("mariadb", images, {Path(path).name for path in files})
        self.assertIn("bin/mariadb.exe", missing)
        self.assertIn("lib/libmariadb.dll", missing)

    def executables(self, layout):
        return sorted(path for path in self.pruned(layout) if path.lower().endswith(".exe"))

    def test_mariadb_keeps_the_server_its_installer_and_three_clients(self):
        expected = sorted(path for path in REQUIRED["mariadb"] if path.endswith(".exe"))
        for layout in ["mariadb-11.8.10-windows-x86_64", "mariadb-12.3.4-windows-arm64"]:
            with self.subTest(layout=layout):
                self.assertEqual(self.executables(layout), expected)
                plugins = sorted(path for path in self.pruned(layout) if path.startswith("lib/plugin/"))
                self.assertTrue(plugins)
                for plugin in plugins:
                    self.assertIn(Path(plugin).stem, MARIADB_CLIENT_PLUGINS)
                self.assertIn("bin/server.dll", self.pruned(layout))
                self.assertIn("lib/libmariadb.dll", self.pruned(layout))
        published = LAYOUTS["mariadb-11.8.10-windows-x86_64"]
        for left_out in [
            "bin/mysql.exe",
            "bin/aria_chk.exe",
            "bin/mariadb-backup.exe",
            "lib/plugin/ha_rocksdb.dll",
        ]:
            self.assertIn(left_out, published)
            self.assertFalse(kept("mariadb", left_out))

    def test_postgresql_keeps_bin_lib_and_share_without_stackbuilder(self):
        for layout in ["postgresql-18.7-windows-x86_64", "postgresql-19.0-windows-arm64"]:
            with self.subTest(layout=layout):
                published, files = LAYOUTS[layout], self.pruned(layout)
                self.assertFalse([path for path in files if "stackbuilder" in path.lower()])
                self.assertFalse([path for path in files if path.startswith(("lib/pgxs/", "include/"))])
                # Every extension and conversion library stays: a project may create any extension.
                libraries = [path for path in published if path.count("/") == 1 and path.endswith(".dll")]
                self.assertTrue(libraries)
                self.assertLessEqual(
                    {path for path in libraries if path.startswith("lib/")},
                    set(files),
                )
                tools = {
                    path
                    for path in published
                    if path.startswith("bin/") and path.endswith(".exe") and "stackbuilder" not in path
                }
                tools -= {"bin/test_cloexec.exe"}
                self.assertLessEqual(tools, set(files))

    def test_php_leaves_out_its_debugger_test_extensions_and_tools(self):
        for layout in ["php-8.5.13-windows-x86_64"]:
            files = self.pruned(layout)
            self.assertEqual(self.executables(layout), ["php-cgi.exe", "php-cli.exe"])
            for left_out in ["php8phpdbg.dll", "ext/php_dl_test.dll", "ext/php_zend_test.dll"]:
                self.assertIn(left_out, LAYOUTS[layout])
                self.assertNotIn(left_out, files)
            extensions = {path for path in LAYOUTS[layout] if path.startswith("ext/")}
            self.assertEqual(
                extensions - set(files),
                {
                    "ext/php_dl_test.dll",
                    "ext/php_zend_test.dll",
                    "ext/php_pdo_firebird.dll",
                    "ext/php_snmp.dll",
                    "ext/php_com_dotnet.dll",
                },
            )

    def test_php_leaves_out_the_oracle_drivers_whose_client_no_archive_ships(self):
        layout = "php-8.3.38-windows-x86_64"
        for driver in ["ext/php_oci8_19.dll", "ext/php_pdo_oci.dll"]:
            with self.subTest(driver=driver):
                self.assertIn("OCI.dll", LAYOUTS[layout][driver])
                self.assertNotIn(driver, self.pruned(layout))
                # The thread-safe ZIP FrankenPHP starts from carries the same two.
                self.assertFalse(kept("frankenphp", driver))
        self.assertIn("ext/php_pdo_odbc.dll", self.pruned(layout))

    def test_frankenphp_keeps_the_pthreads_flavour_it_imports(self):
        for layout in ["frankenphp-8.5.13-windows-x86_64", "frankenphp-8.3.37-windows-arm64"]:
            with self.subTest(layout=layout):
                files = self.pruned(layout)
                self.assertEqual(self.executables(layout), ["frankenphp.exe"])
                self.assertIn("pthreadVC3.dll", LAYOUTS[layout]["frankenphp.exe"])
                self.assertIn("pthreadVC3.dll", files)
                self.assertNotIn("pthreadVCE3.dll", files)
                self.assertNotIn("pthreadVSE3.dll", files)
                self.assertNotIn("ext/php_zend_test.dll", files)
                for left_out in ["ext/php_pdo_firebird.dll", "ext/php_snmp.dll", "ext/php_com_dotnet.dll"]:
                    self.assertIn(left_out, LAYOUTS[layout])
                    self.assertNotIn(left_out, files)

    def test_mysql_leaves_out_the_debug_plugins_only_mysqld_debug_loads(self):
        for layout in ["mysql-8.4.13.1-windows-x86_64", "mysql-9.7.4.1-windows-x86_64"]:
            with self.subTest(layout=layout):
                published, files = LAYOUTS[layout], self.pruned(layout)
                debug = [path for path in published if path.startswith("lib/plugin/debug/")]
                self.assertTrue(debug)
                self.assertIn("mysqld-debug.exe", published[debug[0]])
                self.assertNotIn("bin/mysqld-debug.exe", published)
                self.assertEqual(set(published) - set(files), set(debug))

    def test_redis_keeps_its_server_and_client(self):
        self.assertEqual(
            self.executables("redis-8.12.0-windows-x86_64"), ["redis-cli.exe", "redis-server.exe"]
        )


class ImportTests(unittest.TestCase):
    def test_imports_are_read_from_the_import_directory(self):
        self.assertEqual(
            imported_libraries(pe_image(["server.dll", "KERNEL32.dll"])), ["server.dll", "KERNEL32.dll"]
        )
        self.assertEqual(imported_libraries(pe_image()), [])

    def test_an_optional_runtime_need_not_be_shipped(self):
        images = {"ext/php_pdo_firebird.dll": pe_image(["php8.dll", "fbclient.dll", "VCRUNTIME140.dll"])}
        self.assertEqual(unresolved_imports("php", images, {"php8.dll"}), {})
        self.assertEqual(
            unresolved_imports("mariadb", images, {"php8.dll"}),
            {"ext/php_pdo_firebird.dll": ["fbclient.dll"]},
        )

    def test_a_file_that_is_no_image_is_refused(self):
        with self.assertRaisesRegex(ValueError, "bin/broken.dll"):
            unresolved_imports("mariadb", {"bin/broken.dll": b"text"}, set())


class PruneTests(unittest.TestCase):
    def test_a_tree_loses_the_files_left_out_and_the_folders_they_emptied(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for path in [
                "bin/redis-server.exe",
                "redis-benchmark.exe",
                "redis-server.exe",
                "doc/x/notes.txt",
            ]:
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text(path)
            self.assertEqual(prune_tree("redis", root), ["redis-benchmark.exe"])
            self.assertTrue((root / "doc/x/notes.txt").is_file())
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "pgAdmin 4/python").mkdir(parents=True)
            (root / "pgAdmin 4/python/python.exe").write_text("python")
            (root / "bin").mkdir()
            (root / "bin/postgres.exe").write_text("postgres")
            prune_tree("postgresql", root)
            self.assertEqual(sorted(path.name for path in root.iterdir()), ["bin"])

    def test_a_zip_keeps_the_dates_and_modes_of_what_it_keeps(self):
        with tempfile.TemporaryDirectory() as temporary:
            source, pruned = Path(temporary) / "source.zip", Path(temporary) / "pruned.zip"
            with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as output:
                for name in [
                    "redis-8/",
                    "redis-8/doc/",
                    "redis-8/redis-server.exe",
                    "redis-8/redis-benchmark.exe",
                ]:
                    info = zipfile.ZipInfo(name, (2026, 1, 2, 3, 4, 6))
                    info.external_attr = 0o755 << 16
                    output.writestr(info, b"" if name.endswith("/") else name.encode())
            self.assertEqual(prune_zip("redis", source, pruned, "redis-8"), ["redis-benchmark.exe"])
            with zipfile.ZipFile(pruned) as result:
                self.assertEqual(result.namelist(), ["redis-8/", "redis-8/redis-server.exe"])
                info = result.getinfo("redis-8/redis-server.exe")
                self.assertEqual(info.date_time, (2026, 1, 2, 3, 4, 6))
                self.assertEqual(info.external_attr >> 16, 0o755)
                self.assertEqual(result.read(info), b"redis-8/redis-server.exe")


class CheckTests(unittest.TestCase):
    def archive(self, directory, members):
        archive = Path(directory) / "redis.zip"
        with zipfile.ZipFile(archive, "w") as output:
            for name, content in members.items():
                output.writestr(f"redis-8/{name}", content)
        return archive

    def test_a_complete_archive_passes(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = self.archive(directory, {"redis-server.exe": pe_image(), "redis-cli.exe": pe_image()})
            self.assertEqual(
                check_zip("redis", archive, "redis-8"),
                ["left-out-files-absent", "required-files-present", "PE-imports-resolved"],
            )

    def test_an_archive_is_refused_for_each_kind_of_fault(self):
        server, client = pe_image(), pe_image()
        for members, message in [
            (
                {"redis-server.exe": server, "redis-cli.exe": client, "redis-benchmark.exe": server},
                "benchmark",
            ),
            ({"redis-server.exe": server}, "lacks redis-cli.exe"),
            ({"redis-server.exe": pe_image(["msys-2.0.dll"]), "redis-cli.exe": client}, "msys-2.0.dll"),
        ]:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as directory:
                with self.assertRaisesRegex(ValueError, message):
                    check_zip("redis", self.archive(directory, members), "redis-8")


class DigestTests(unittest.TestCase):
    def test_changing_the_rules_repackages_every_windows_archive(self):
        from native_packages import windows_source
        from runtime_packages import php

        with tempfile.NamedTemporaryFile("w", suffix=".py") as other:
            other.write("RULES = {}\n")
            other.flush()
            for module, digest in [
                (windows_source, windows_source.packager_digest),
                (php, lambda: php.php_packager_digest(windows=True)),
            ]:
                with self.subTest(module=module.__name__):
                    before, unix = digest(), php.php_packager_digest()
                    with mock.patch.object(
                        module, "digest_files", return_value={"windows_files.py": Path(other.name)}
                    ):
                        self.assertNotEqual(digest(), before)
                        # PHP and FrankenPHP for macOS and Linux are not rebuilt.
                        self.assertEqual(php.php_packager_digest(), unix)
        planner = (SCRIPTS / "package-services.py").read_text()
        self.assertIn('"scripts/native_packages/windows_files.py"', planner)


# The layout of EnterpriseDB's postgresql-<version>-1-windows-x64-binaries.zip.
POSTGRESQL = [
    *REQUIRED["postgresql"],
    "bin/libpq.dll",
    "bin/stackbuilder.exe",
    "bin/wxbase3212u_vc_x64_custom.dll",
    "lib/plpgsql.dll",
    "lib/postgres.lib",
    "lib/pgxs/src/makefiles/pgxs.mk",
    "share/timezone/Europe/Paris",
    "share/extension/pg_trgm.control",
    "share/postgres.bki",
    "StackBuilder/share/locale/fr_FR/StackBuilder.mo",
    "StackBuilder_3rd_party_licenses.txt",
    "commandlinetools_3rd_party_licenses.txt",
    "server_license.txt",
    "pgAdmin 4/runtime/pgAdmin4.exe",
    "pgAdmin 4/python/python.exe",
    "pgAdmin_license.txt",
    "pgAdmin_3rd_party_licenses.txt",
    "doc/src/sgml/html/index.html",
    "include/libpq-fe.h",
]

KEPT = [
    *REQUIRED["postgresql"],
    "bin/libpq.dll",
    "lib/plpgsql.dll",
    "share/timezone/Europe/Paris",
    "share/extension/pg_trgm.control",
    "share/postgres.bki",
    "commandlinetools_3rd_party_licenses.txt",
    "server_license.txt",
]


class VendorRepackagingTests(unittest.TestCase):
    """The real downloader script and vendor.py, against a served fixture."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        # A curl that serves the fixture, so the real downloader script runs offline.
        tools = self.directory / "tools"
        tools.mkdir()
        self.upstream = self.directory / "upstream.zip"
        curl = tools / "curl"
        curl.write_text(
            "#!/usr/bin/env bash\n"
            "while [[ $# -gt 0 ]]; do\n"
            '  if [[ "$1" == -o ]]; then cp ' + shlex.quote(str(self.upstream)) + ' "$2"; exit; fi\n'
            "  shift\n"
            "done\n"
            "exit 1\n"
        )
        curl.chmod(0o755)
        path = mock.patch.dict(os.environ, {"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"})
        path.start()
        self.addCleanup(path.stop)

    def repackage(self, service, version, members):
        url, root = vendor_source(service, version)
        with zipfile.ZipFile(self.upstream, "w") as upstream:
            for member in members:
                content = pe_image() if member.endswith((".exe", ".dll")) else member.encode()
                upstream.writestr(f"{root}/{member}", content)
        package = {
            "id": f"{service}-{version.split('.')[0]}-windows-x86_64",
            "service": service,
            "version": version,
            "os": "windows",
            "arch": "x86_64",
            "source": {"url": url, "root": root},
        }
        receipt = build_windows(package, self.directory / "dist")
        archive = self.directory / "dist" / receipt["filename"]
        with zipfile.ZipFile(archive) as packaged:
            prefix = f"{service}-{version}/"
            files = sorted(
                name.removeprefix(prefix) for name in packaged.namelist() if not name.endswith("/")
            )
        return package, archive, files

    def test_postgresql_leaves_out_pgadmin_stackbuilder_and_build_files(self):
        package, archive, files = self.repackage("postgresql", "18.7", POSTGRESQL)
        self.assertEqual(files, sorted(KEPT))
        self.assertTrue(verify_windows(package, archive)["pass"])

    def test_postgresql_without_pgadmin_repackages(self):
        members = [member for member in POSTGRESQL if "pgAdmin" not in member]
        _, _, files = self.repackage("postgresql", "19.0", members)
        self.assertEqual(files, sorted(KEPT))

    def test_mariadb_and_redis_keep_what_the_application_runs(self):
        for service, version, extra, left_out in [
            (
                "mariadb",
                "12.3.3",
                ["share/english/errmsg.sys", "lib/plugin/dialog.dll", "bin/vcruntime140.dll"],
                ["include/mysql/mysql.h", "bin/mysql.exe", "lib/plugin/ha_spider.dll", "share/Mongo3.jar"],
            ),
            ("redis", "8.10.3", ["redis.conf", "README.md"], ["redis-benchmark.exe", "redis-check-aof.exe"]),
        ]:
            with self.subTest(service=service):
                kept_members = sorted([*REQUIRED[service], *extra])
                package, archive, files = self.repackage(service, version, [*kept_members, *left_out])
                self.assertEqual(files, kept_members)
                self.assertTrue(verify_windows(package, archive)["pass"])

    def test_mysql_keeps_every_vendor_file_but_its_debug_plugins(self):
        members = sorted([*REQUIRED["mysql"], "docs/INFO_SRC", "include/mysql.h", "bin/mysqlpump.exe"])
        debug = ["lib/plugin/debug/adt_null.dll"]
        package, archive, files = self.repackage("mysql", "8.4.9", [*members, *debug])
        self.assertEqual(files, members)
        self.assertTrue(verify_windows(package, archive)["pass"])

    def test_verification_refuses_a_file_the_rules_leave_out(self):
        archive = self.directory / "postgresql.zip"
        with zipfile.ZipFile(archive, "w") as output:
            for member in POSTGRESQL:
                output.writestr(f"postgresql-18.7/{member}", pe_image())
        with self.assertRaisesRegex(ValueError, "leave out"):
            verify_windows({"service": "postgresql", "version": "18.7"}, archive)


if __name__ == "__main__":
    unittest.main()
