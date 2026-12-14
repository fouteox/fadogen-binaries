"""Windows vendor repackaging leaves out only the entries EXCLUDED names."""

import os
import shlex
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[2] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
from native_packages.vendor import EXCLUDED, EXECUTABLES, build_windows, vendor_source, verify_windows


def x64_executable():
    header = bytearray(90)
    header[:2] = b"MZ"
    struct.pack_into("<I", header, 0x3C, 64)
    header[64:68] = b"PE\0\0"
    struct.pack_into("<H", header, 68, 0x8664)
    return bytes(header)


# The layout of EnterpriseDB's postgresql-<version>-1-windows-x64-binaries.zip.
POSTGRESQL = [
    *EXECUTABLES["postgresql"],
    "bin/libpq.dll",
    "bin/stackbuilder.exe",
    "lib/plpgsql.dll",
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
    *EXECUTABLES["postgresql"],
    "bin/libpq.dll",
    "bin/stackbuilder.exe",
    "lib/plpgsql.dll",
    "share/timezone/Europe/Paris",
    "share/extension/pg_trgm.control",
    "share/postgres.bki",
    "StackBuilder/share/locale/fr_FR/StackBuilder.mo",
    "StackBuilder_3rd_party_licenses.txt",
    "commandlinetools_3rd_party_licenses.txt",
    "server_license.txt",
]


class VendorExclusionTests(unittest.TestCase):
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
                content = x64_executable() if member.endswith(".exe") else member.encode()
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

    def test_postgresql_leaves_out_pgadmin_documentation_and_headers(self):
        package, archive, files = self.repackage("postgresql", "18.7", POSTGRESQL)
        self.assertEqual(files, sorted(KEPT))
        self.assertTrue(verify_windows(package, archive)["pass"])

    def test_postgresql_without_pgadmin_repackages(self):
        members = [member for member in POSTGRESQL if "pgAdmin" not in member]
        _, _, files = self.repackage("postgresql", "19.0", members)
        self.assertEqual(files, sorted(KEPT))

    def test_other_services_keep_every_vendor_file(self):
        self.assertEqual(set(EXCLUDED), {"postgresql"})
        for service, version, extra in [
            (
                "mariadb",
                "12.3.3",
                ["include/mysql/mysql.h", "share/english/errmsg.sys", "lib/plugin/auth.dll"],
            ),
            ("mysql", "8.4.9", ["docs/INFO_SRC", "include/mysql.h", "share/english/errmsg.sys"]),
            ("redis", "8.10.3", ["redis.conf", "README.md", "doc/notes.txt"]),
        ]:
            with self.subTest(service=service):
                members = sorted([*EXECUTABLES[service], *extra])
                _, _, files = self.repackage(service, version, members)
                self.assertEqual(files, members)

    def test_verification_refuses_an_excluded_entry(self):
        archive = self.directory / "postgresql.zip"
        with zipfile.ZipFile(archive, "w") as output:
            for member in POSTGRESQL:
                output.writestr(f"postgresql-18.7/{member}", x64_executable())
        with self.assertRaisesRegex(ValueError, "pgAdmin 4"):
            verify_windows({"service": "postgresql", "version": "18.7"}, archive)

    def test_downloader_refuses_an_entry_outside_the_root(self):
        _, root = vendor_source("postgresql", "18.7")
        with zipfile.ZipFile(self.upstream, "w") as upstream:
            upstream.writestr(f"{root}/bin/postgres.exe", x64_executable())
        script = SCRIPTS / "services-windows-downloader.sh"
        for entry in ["../bin", "share/timezone", ".."]:
            with self.subTest(entry=entry):
                with tempfile.TemporaryDirectory() as directory:
                    result = subprocess.run(
                        ["bash", script, "postgresql", "18.7", "https://example.invalid/pg.zip", root, entry],
                        cwd=directory,
                        capture_output=True,
                        text=True,
                    )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Invalid excluded entry", result.stderr)


if __name__ == "__main__":
    unittest.main()
