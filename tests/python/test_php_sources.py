"""A compiled PHP ships the license of each input and publishes the input itself."""

import hashlib
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github/scripts"))
from native_packages.common import write_json
from native_packages.copyleft import source_key
from runtime_packages.php import (
    check_licenses,
    combinable_with_php,
    corresponding_sources,
    stage_sources,
    tree_archive,
)

SPC_SOURCE = "https://github.com/crazywhalecc/static-php-cli/archive/refs/tags/3.0.0.tar.gz"


def git(repository, *arguments):
    return subprocess.run(
        [
            "git",
            "-C",
            repository,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "-c",
            "protocol.file.allow=always",
            *arguments,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def repository(path, files):
    path.mkdir(parents=True)
    git(path, "init", "-q")
    for name, content in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(content)
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "tree")
    return git(path, "rev-parse", "HEAD")


def package(sources, licenses=None):
    return {
        "version": "8.5.10",
        "xdebug": "3.5.3",
        "sources": sources,
        "licenses": licenses or {},
        "components": [{"name": "spc-source", "version": "3.0.0", "url": SPC_SOURCE, "sha256": "f" * 64}],
    }


def snapshot(*names, kind="source"):
    return [{"name": name, "kind": kind, "version": None, "sha256": "a" * 64} for name in names]


class LicenseTests(unittest.TestCase):
    def test_php_combines_with_permissive_and_lgpl_terms_only(self):
        for expression in [
            "MIT",
            "LGPL-2.1-only",
            "LGPL-3.0-or-later OR GPL-2.0-or-later",
            "GPL-3.0-or-later WITH GCC-exception-3.1",
        ]:
            with self.subTest(expression=expression):
                self.assertTrue(combinable_with_php(expression))
        for expression in [
            "GPL-2.0-only",
            "AGPL-3.0-or-later",
            "GPL-2.0-only OR AGPL-3.0-only",
            "MIT AND GPL-3.0",
            "(GPL-2.0-only OR MIT) AND BSD-3-Clause",
        ]:
            with self.subTest(expression=expression):
                self.assertFalse(combinable_with_php(expression))

    def check(self, summary, sources, licenses=None):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "buildroot/license"
            directory.mkdir(parents=True)
            write_json(directory / "SUMMARY.json", {"artifacts": summary})
            return check_licenses(package(sources, licenses), temporary)

    def test_php_json_names_what_spc_leaves_undeclared(self):
        summary = {"zlib": {"license": "Zlib-Custom"}, "gmp": {"license": "Custom"}, "libheif": {}}
        licenses = {
            "gmp": "LGPL-3.0-or-later OR GPL-2.0-or-later",
            "libheif": "LGPL-3.0-or-later",
            "zlib": "MIT",
        }
        result = self.check(
            summary, snapshot("zlib", "gmp", "libheif") + snapshot("zig", kind="binary"), licenses
        )
        self.assertEqual(
            result,
            {"zlib": "Zlib-Custom", "gmp": licenses["gmp"], "libheif": "LGPL-3.0-or-later"},
        )

    def test_an_unknown_missing_or_incompatible_license_fails_the_build(self):
        cases = [
            ({"libde265": {}}, "No license is known for libde265"),
            ({}, "SPC dumped no license for libde265"),
            ({"libde265": {"license": "GPL-3.0-only"}}, "PHP cannot be combined with"),
        ]
        for summary, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.check(summary, snapshot("libde265"))


class SourceTests(unittest.TestCase):
    def test_a_git_tree_archive_is_reproducible_and_holds_only_tracked_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repository(root / "highway", {"hwy/base.h": "highway"})
            repository(root / "libjxl", {"CMakeLists.txt": "jxl", ".gitignore": "build/\n"})
            repository(root / "testdata", {"sample.jxl": "image"})
            git(root / "libjxl", "submodule", "add", "-q", str(root / "highway"), "third_party/highway")
            git(root / "libjxl", "submodule", "add", "-q", str(root / "testdata"), "testdata")
            git(root / "libjxl", "commit", "-q", "-m", "submodule")
            # SPC leaves the submodules a source does not name uninitialized.
            git(root / "libjxl", "submodule", "deinit", "-q", "-f", "testdata")
            (root / "libjxl/build").mkdir()
            (root / "libjxl/build/cache.o").write_text("object")
            first = tree_archive(root / "libjxl", "libjxl-0123456789ab", root / "first.tar.gz")
            second = tree_archive(root / "libjxl", "libjxl-0123456789ab", root / "second.tar.gz")
            self.assertEqual(first.read_bytes(), second.read_bytes())
            with tarfile.open(first) as tar:
                members = {member.name: member for member in tar.getmembers()}
            self.assertEqual(
                sorted(members),
                [
                    "libjxl-0123456789ab/.gitignore",
                    "libjxl-0123456789ab/.gitmodules",
                    "libjxl-0123456789ab/CMakeLists.txt",
                    "libjxl-0123456789ab/third_party/highway/hwy/base.h",
                ],
            )
            self.assertTrue(all(member.mtime == 0 and member.uid == 0 for member in members.values()))
            (root / "libjxl/testdata/sample.jxl").write_text("image")
            with self.assertRaisesRegex(ValueError, "did not check out in submodule testdata"):
                tree_archive(root / "libjxl", "libjxl-0123456789ab", root / "third.tar.gz")

    def test_the_complete_input_is_gathered_under_its_keys(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary) / "workspace"
            downloads = workspace / "downloads"
            downloads.mkdir(parents=True)
            commit = repository(downloads / "libaom", {"aom.h": "aom"})
            (downloads / "php-8.5.10.tar.xz").write_bytes(b"php")
            (downloads / "curl-8.23.0.tar.xz").write_bytes(b"curl")
            source = Path(temporary) / "spc.tar.gz"
            source.write_bytes(b"spc")

            def archive(name, version):
                content = (downloads / name).read_bytes()
                return {
                    "lock_type": "source",
                    "cache_type": "archive",
                    "filename": name,
                    "hash": hashlib.sha1(content).hexdigest(),
                    "version": version,
                }

            write_json(
                downloads / ".cache.json",
                {
                    # Preparation locks the planned version of each pinned source.
                    "php-src": {"source": archive("php-8.5.10.tar.xz", "8.5.10"), "binary": []},
                    "curl": {"source": archive("curl-8.23.0.tar.xz", "curl-8_23_0"), "binary": []},
                    "libaom": {
                        "source": {
                            "lock_type": "source",
                            "cache_type": "git",
                            "dirname": "libaom",
                            "hash": commit,
                            "version": "dev-main+" + commit[:7],
                        },
                        "binary": [],
                    },
                    "zig": {
                        "source": None,
                        "binary": {"linux-x86_64": {"lock_type": "binary", "platform": "linux-x86_64"}},
                    },
                },
            )
            with patch("runtime_packages.php.Downloader") as downloader:
                downloader.return_value.fetch.return_value = source
                entries = corresponding_sources(package([]), workspace, Path(temporary) / "cache")
            downloader.return_value.fetch.assert_called_once_with(SPC_SOURCE, "f" * 64)
            self.assertEqual(
                [(entry["name"], entry["version"], entry["file"]) for entry in entries],
                [
                    ("curl", "curl-8_23_0", "curl-8.23.0.tar.xz"),
                    ("libaom", "dev-main+" + commit[:7], f"libaom-{commit[:12]}.tar.gz"),
                    ("php-src", "8.5.10", "php-8.5.10.tar.xz"),
                    ("spc-source", "3.0.0", "static-php-cli-3.0.0.tar.gz"),
                ],
            )
            for entry in entries:
                path = workspace / "corresponding" / source_key(entry)
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), entry["sha256"])

    def test_only_sources_the_bucket_lacks_are_staged(self):
        def entry(name, content):
            return {
                "name": name,
                "version": "1",
                "file": f"{name}.tar.gz",
                "sha256": hashlib.sha256(content).hexdigest(),
            }

        entries = [entry("php-src", b"php"), entry("spc-source", b"spc"), entry("libiconv", b"iconv")]
        with tempfile.TemporaryDirectory() as temporary:
            workspace, staged = Path(temporary) / "workspace", Path(temporary) / "staged"
            for item, content in zip(entries, [b"php", b"spc", b"iconv"], strict=True):
                path = workspace / "corresponding" / source_key(item)
                path.parent.mkdir(parents=True)
                path.write_bytes(content)
            receipt = {"corresponding_sources": entries}
            keys = stage_sources(receipt, workspace, staged, {source_key(entries[0])}.__contains__)
            self.assertEqual(keys, [source_key(entries[1]), source_key(entries[2])])
            self.assertEqual((staged / source_key(entries[2])).read_bytes(), b"iconv")
            self.assertFalse((staged / source_key(entries[0])).exists())
            (workspace / "corresponding" / source_key(entries[2])).write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "changed after the build"):
                stage_sources(receipt, workspace, Path(temporary) / "again", lambda key: False)

    def test_provenance_names_the_recipe_commit(self):
        from runtime_packages.php import recipe_commit

        with patch.dict("os.environ", {"GITHUB_SHA": "b" * 40}):
            self.assertEqual(recipe_commit(), "b" * 40)
        with patch.dict("os.environ", {"GITHUB_SHA": "main"}), self.assertRaises(ValueError):
            recipe_commit()


if __name__ == "__main__":
    unittest.main()
