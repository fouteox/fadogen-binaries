"""PHP builds must observe all source inputs and keep their exact planned release."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github/scripts"))
from native_packages.common import write_json
from runtime_packages.php import (
    LINUX_TARGETS,
    SPC_REGISTRY,
    check_fixes,
    check_pinned_sources,
    check_provenance,
    declared_artifacts,
    doctor_arguments,
    download_arguments,
    download_lock,
    environment,
    json_document,
    source_snapshot,
    supported_branches,
    toolchain_download_arguments,
)

PHP_SRC = "https://www.php.net/distributions/php-8.5.10.tar.xz"
XDEBUG = "https://xdebug.org/files/xdebug-3.5.3.tgz"
PACKAGE = {
    "service": "php",
    "os": "linux",
    "arch": "x86_64",
    "version": "8.5.10",
    "extensions": ["curl"],
    "shared_extensions": ["xdebug"],
    "components": [
        {"name": "php-src", "artifact": "php-src", "version": "8.5.10", "url": PHP_SRC, "sha256": "a" * 64},
        {"name": "xdebug", "artifact": "ext-xdebug", "version": "3.5.3", "url": XDEBUG, "sha256": "b" * 64},
        {"name": "spc", "url": "https://github.com/crazywhalecc/static-php-cli/releases/spc.tar.gz"},
    ],
}
CURL = {"type": "ghrel", "repo": "curl/curl", "match": "curl.+\\.tar\\.xz"}
ICONV = {"type": "filelist", "url": "https://ftp.gnu.org/gnu/libiconv/"}
ICONV_MIRROR = {"type": "filelist", "url": "https://ftpmirror.gnu.org/gnu/libiconv/"}
PKG_CONFIG = {"type": "ghrel", "repo": "static-php/hosted", "match": "pkg-config-x86_64-linux-musl-1.2.5.txz"}
DECLARED = {
    "curl": {"source": CURL},
    "libiconv": {"source": ICONV, "source-mirror": ICONV_MIRROR},
    "llvm-compiler-rt": {"source": {"type": "custom", "source-root": "compiler-rt"}},
    "pkg-config": {"source": {"type": "url"}, "binary": {"linux-x86_64": PKG_CONFIG}},
    "zig": {"binary": {"linux-x86_64": {"type": "custom"}}},
    "go-xcaddy": {"binary": "custom"},
    "openssl": {"source": {"type": "url"}, "binary": {"linux-x86_64": {"type": "hosted"}}},
}


def entry(kind, config, cache_type="archive", platform=None):
    result = {"lock_type": kind, "cache_type": cache_type, "config": config}
    return result | ({"platform": platform} if platform else {})


def pinned():
    return [
        ("php-src", "source", None, entry("source", {"url": PHP_SRC})),
        ("ext-xdebug", "source", None, entry("source", {"url": XDEBUG})),
    ]


def lock_archive(downloads, name, content, *, kind="source", version=None):
    """Write a download and the SPC lock entry that describes it."""
    path = downloads / f"{name}.tar.gz"
    path.write_bytes(content)
    cache_path = downloads / ".cache.json"
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    record = {
        "lock_type": kind,
        "cache_type": "archive",
        "filename": path.name,
        "hash": hashlib.sha1(content).hexdigest(),
        "version": version,
        "config": {},
    }
    if kind == "binary":
        cache[name] = {"source": None, "binary": {"linux-x86_64": record | {"platform": "linux-x86_64"}}}
    else:
        cache[name] = {"source": record, "binary": []}
    write_json(cache_path, cache)
    return path


class PhpInputTests(unittest.TestCase):
    def test_php_download_takes_planned_php_and_xdebug_bytes_and_no_suggestion(self):
        arguments = download_arguments("/test/spc", PACKAGE)
        self.assertEqual(arguments[:2], ["/test/spc", "download"])
        self.assertIn("--for-packages=php-cli,php-fpm,ext-curl,ext-xdebug", arguments)
        self.assertIn(f"--custom-url=php-src:{PHP_SRC}", arguments)
        self.assertIn(f"--custom-url=ext-xdebug:{XDEBUG}", arguments)
        self.assertEqual(sum(argument.startswith("--custom-url=") for argument in arguments), 2)
        self.assertIn("--without-suggests", arguments)
        # Options SPC 3 renamed or dropped make the command fail or mean nothing.
        for removed in ["--with-php", "--prefer-pre-built", "--shallow-clone", "--ignore-cache-sources"]:
            self.assertFalse(any(argument.startswith(removed) for argument in arguments), removed)

    def test_php_downloads_never_fall_back_to_mirrors_or_prebuilt_libraries(self):
        for arguments in [
            download_arguments("/test/spc", PACKAGE),
            toolchain_download_arguments("/test/spc"),
        ]:
            with self.subTest(arguments=arguments):
                self.assertIn("--no-alt", arguments)
                self.assertIn("--source-only", arguments)

    def test_only_github_runners_let_the_doctor_change_the_system(self):
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
            self.assertEqual(doctor_arguments("/test/spc"), ["/test/spc", "doctor", "--auto-fix"])
        with patch.dict(os.environ, {"GITHUB_ACTIONS": ""}):
            self.assertEqual(doctor_arguments("/test/spc"), ["/test/spc", "doctor", "--auto-fix=never"])

    def test_spc_gets_the_github_token_only_where_asked(self):
        inherited = {
            "GH_TOKEN": "secret",
            "GITHUB_USER": "someone",
            "SPC_LIBC": "glibc",
            "SPC_TOOLCHAIN": "x",
            "SPC_DEFAULT_LDFLAGS": "-Wl,-dead_strip",
            "SPC_EXTRA_PHP_VARS": "ac_cv_func_epoll_pwait2=yes",
            "SPC_CMD_VAR_FRANKENPHP_XCADDY_MODULES": "--with github.com/dunglas/mercure/caddy",
            "SPC_CMD_VAR_FRANKENPHP_GO_TAGS": "",
            "SPC_REGISTRIES": "/elsewhere/spc.registry.json",
        }
        with patch.dict(os.environ, inherited):
            authenticated = environment(PACKAGE, github_token=True)
            anonymous = environment(PACKAGE, github_token=False)
            macos = environment(PACKAGE | {"os": "darwin"}, github_token=False)
        self.assertEqual(authenticated["GITHUB_TOKEN"], "secret")
        for result in [authenticated, anonymous, macos]:
            self.assertNotIn("GH_TOKEN", result)
            self.assertNotIn("GITHUB_USER", result)
            self.assertNotIn("SPC_LIBC", result)
            self.assertNotIn("SPC_TOOLCHAIN", result)
            # PHP's own build has no Caddy, whatever the environment says.
            self.assertNotIn("SPC_CMD_VAR_FRANKENPHP_XCADDY_MODULES", result)
            self.assertNotIn("SPC_CMD_VAR_FRANKENPHP_GO_TAGS", result)
            # Every SPC command loads the recipes of the repository's registry, and no other.
            self.assertEqual(result["SPC_REGISTRIES"], str(SPC_REGISTRY))
        self.assertNotIn("GITHUB_TOKEN", anonymous)
        self.assertEqual(anonymous["SPC_TARGET"], "x86_64-linux-gnu.2.17")
        arm = environment(PACKAGE | {"arch": "arm64"}, github_token=False)
        self.assertEqual(arm["SPC_TARGET"], "aarch64-linux-gnu.2.17")
        # A native architecture would also select the build runner's CPU model.
        self.assertFalse(any("native" in target for target in LINUX_TARGETS.values()))
        self.assertNotIn("SPC_TARGET", macos)
        # SPC's own linker flags apply: since 3.0.1 they no longer strip from
        # macOS the PHP functions only extensions such as Xdebug call.
        for result in [anonymous, macos]:
            self.assertNotIn("SPC_DEFAULT_LDFLAGS", result)
        # glibc 2.17 has no epoll_pwait2, whatever Zig's headers declare.
        self.assertEqual(anonymous["SPC_EXTRA_PHP_VARS"], "ac_cv_have_decl_epoll_pwait2=no")
        self.assertNotIn("SPC_EXTRA_PHP_VARS", macos)

    def test_spc_fixes_stay_only_for_the_release_they_were_written_for(self):
        sources = {"icu": {"version": "79.1", "url": "https://example.test/icu4c-79.1-sources.tgz"}}
        self.assertEqual(
            check_fixes({"version": "3.0.0", "fixes": {"release": "3.0.0", "sources": sources}}), sources
        )
        with self.assertRaisesRegex(ValueError, "written for SPC 3.0.0, not 3.0.1"):
            check_fixes({"version": "3.0.1", "fixes": {"release": "3.0.0", "sources": sources}})
        with self.assertRaisesRegex(ValueError, "registry needs `spc.fixes`"):
            check_fixes({"version": "3.0.0"})
        for fixes in [
            {"release": "3.0.0", "sources": {"icu": {"version": "79.1"}}},
            {"release": "3.0.0", "sources": {"icu": sources["icu"] | {"version": "latest"}}},
            {"release": "3.0.0", "sources": {"icu": sources["icu"] | {"url": "http://example.test/icu.tgz"}}},
            {"release": "3.0.0", "sources": [], "registry": "3.0.0"},
            ["3.0.0"],
        ]:
            with self.subTest(fixes=fixes), self.assertRaisesRegex(ValueError, "no valid `spc.fixes`"):
                check_fixes({"version": "3.0.0", "fixes": fixes})
        with patch("runtime_packages.php.SPC_REGISTRY", Path("/nowhere/spc.registry.json")):
            self.assertEqual(check_fixes({"version": "3.0.1"}), {})
            with self.assertRaisesRegex(ValueError, "holds no fix"):
                check_fixes({"version": "3.0.1", "fixes": {"release": "3.0.1"}})
            self.assertNotIn("SPC_REGISTRIES", environment(PACKAGE, github_token=False))

    def test_the_spc_registry_only_replaces_builds(self):
        # SPC 3.0.1 settles every download before an outside registry loads,
        # so a recipe there would change what SPC reports, not what it downloads.
        registry = json.loads(SPC_REGISTRY.read_text())
        root = SPC_REGISTRY.parent
        self.assertEqual(set(registry), {"name", "package"})
        self.assertEqual(set(registry["package"]), {"classes"})
        self.assertEqual(
            sorted(path.name for path in root.iterdir()),
            sorted(["spc.registry.json", *registry["package"]["classes"].values()]),
        )
        for name, path in registry["package"]["classes"].items():
            with self.subTest(file=path):
                namespace, _, short = name.rpartition("\\")
                text = (root / path).read_text()
                self.assertIn(f"namespace {namespace};", text)
                self.assertIn(f"class {short}\n", text)
                self.assertIn("#[BuildFor(", text)

    def test_pinned_sources_name_a_version_the_stale_report_can_order(self):
        config = json.loads((SPC_REGISTRY.parents[1] / "php.json").read_text())
        sources = check_fixes(config["spc"])
        for name, row in sources.items():
            with self.subTest(source=name):
                self.assertRegex(row["version"], r"^[0-9]+(\.[0-9]+)+$")
                self.assertIn(name, config["homebrew"])

    def test_frankenphp_links_no_agpl_module(self):
        # SPC's env.ini adds Mercure and Vulcain, both under the AGPL.
        inherited = {"SPC_CMD_VAR_FRANKENPHP_XCADDY_MODULES": "--with github.com/dunglas/mercure/caddy"}
        with patch.dict(os.environ, inherited):
            for platform in [{}, {"os": "darwin", "arch": "arm64"}]:
                result = environment(PACKAGE | {"service": "frankenphp"} | platform, github_token=False)
                modules = result["SPC_CMD_VAR_FRANKENPHP_XCADDY_MODULES"]
                self.assertEqual(modules, "--with github.com/dunglas/caddy-cbrotli")
                self.assertNotIn("mercure", modules)
                self.assertNotIn("vulcain", modules)
                self.assertEqual(result["SPC_CMD_VAR_FRANKENPHP_GO_TAGS"], "nomercure")

    def test_downloaded_pinned_sources_must_match_their_planned_bytes(self):
        fixed = {
            "name": "icu",
            "artifact": "icu",
            "fix": True,
            "version": "79.1",
            "url": "https://x.test/icu.tgz",
        }
        package = PACKAGE | {"components": [*PACKAGE["components"], fixed | {"sha256": "c" * 64}]}
        check_pinned_sources(
            package,
            [
                {"name": "php-src", "kind": "source", "sha256": "a" * 64},
                {"name": "ext-xdebug", "kind": "source", "sha256": "b" * 64},
                {"name": "icu", "kind": "source", "sha256": "c" * 64},
            ],
        )
        with self.assertRaisesRegex(ValueError, "Downloaded icu"):
            check_pinned_sources(
                package,
                [
                    {"name": "php-src", "kind": "source", "sha256": "a" * 64},
                    {"name": "ext-xdebug", "kind": "source", "sha256": "b" * 64},
                    {"name": "icu", "kind": "source", "sha256": "d" * 64},
                ],
            )
        # A target that does not link ICU downloads none.
        check_pinned_sources(
            package,
            [
                {"name": "php-src", "kind": "source", "sha256": "a" * 64},
                {"name": "ext-xdebug", "kind": "source", "sha256": "b" * 64},
            ],
        )
        planned = [
            {"name": "php-src", "kind": "source", "sha256": "a" * 64},
            {"name": "ext-xdebug", "kind": "source", "sha256": "b" * 64},
            {"name": "libxml2", "kind": "source", "sha256": "d" * 64},
        ]
        check_pinned_sources(PACKAGE, planned)
        for sources in [
            [planned[0], {"name": "ext-xdebug", "kind": "source", "sha256": "e" * 64}, planned[2]],
            [planned[0], {"name": "ext-xdebug", "kind": "binary", "sha256": "b" * 64}, planned[2]],
            [planned[0], planned[2]],
        ]:
            with self.subTest(sources=sources), self.assertRaisesRegex(ValueError, "xdebug"):
                check_pinned_sources(PACKAGE, sources)

    def test_downloads_from_declared_primary_locations_pass_provenance(self):
        check_provenance(
            PACKAGE,
            [
                *pinned(),
                ("curl", "source", None, entry("source", CURL)),
                ("libiconv", "source", None, entry("source", ICONV)),
                (
                    "llvm-compiler-rt",
                    "source",
                    None,
                    entry("source", {"url": "https://example.test/rt.tar.xz"}),
                ),
                (
                    "pkg-config",
                    "binary",
                    "linux-x86_64",
                    entry("binary", PKG_CONFIG, platform="linux-x86_64"),
                ),
                ("zig", "binary", "linux-x86_64", entry("binary", {"url": "https://ziglang.org/zig.tar.xz"})),
                (
                    "go-xcaddy",
                    "binary",
                    "linux-x86_64",
                    entry("binary", {"url": "https://go.dev/dl/go1.26.4.linux-amd64.tar.gz"}),
                ),
            ],
            DECLARED,
        )

    def test_mirrors_undeclared_locations_and_prebuilt_libraries_fail_provenance(self):
        cases = {
            "mirror": ("libiconv", "source", None, entry("source", ICONV_MIRROR)),
            "does not declare": ("curl", "source", None, entry("source", CURL | {"repo": "fork/curl"})),
            "prebuilt": ("openssl", "binary", "linux-x86_64", entry("binary", {"type": "hosted"})),
            "declares no binary": ("pkg-config", "binary", "linux-aarch64", entry("binary", PKG_CONFIG)),
        }
        for message, row in cases.items():
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                check_provenance(PACKAGE, [*pinned(), row], DECLARED)

    def test_pinned_sources_must_come_from_their_planned_url(self):
        php_src, xdebug = pinned()
        moved = ("php-src", "source", None, entry("source", {"url": "https://mirror.test/php.tar.xz"}))
        for lock, message in [
            ([moved, xdebug], "php-src from its planned URL"),
            ([php_src], "did not download ext-xdebug"),
        ]:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                check_provenance(PACKAGE, lock, DECLARED)

    def test_artifact_declarations_are_read_after_log_lines(self):
        self.assertEqual(json_document('[WARNING] doctor\n{\n  "a": [1]\n}\n'), {"a": [1]})
        with self.assertRaises(ValueError):
            json_document("[ERROR] nothing\n")
        infos = {
            "curl": {"name": "curl", "artifact_name": None, "artifact": {"source": CURL}},
            "ncurses": {"name": "ncurses", "artifact_name": "ncurses-other", "artifact": {}},
        }
        with patch(
            "runtime_packages.php.run", side_effect=lambda arguments, **_: json.dumps(infos[arguments[2]])
        ):
            self.assertEqual(declared_artifacts("/test/spc", ["curl"], "/w", {}), {"curl": {"source": CURL}})
            with self.assertRaisesRegex(ValueError, "ncurses"):
                declared_artifacts("/test/spc", ["ncurses"], "/w", {})

    def test_invalid_upstream_support_cannot_retire_every_php_version(self):
        for response in [{}, {"8": {}}, {"8": {"supported_versions": []}}]:
            with self.subTest(response=response), self.assertRaises(ValueError):
                supported_branches(response, ["8.3", "8.4", "8.5"])
        self.assertEqual(
            supported_branches({"8": {"supported_versions": ["8.4", "8.5"]}}, ["8.3", "8.4", "8.5"]),
            ["8.4", "8.5"],
        )

    def test_snapshot_records_each_download_with_its_kind_and_version(self):
        with tempfile.TemporaryDirectory() as temporary:
            downloads = Path(temporary)
            lock_archive(downloads, "libsodium", b"sodium", version="1.0.21")
            lock_archive(downloads, "zig", b"zig", kind="binary", version="0.16.0")
            self.assertEqual(
                [(row["name"], row["kind"], row["version"]) for row in source_snapshot(downloads)],
                [("libsodium", "source", "1.0.21"), ("zig", "binary", "0.16.0")],
            )
            self.assertEqual(
                [row[:3] for row in download_lock(downloads)][1], ("zig", "binary", "linux-x86_64")
            )

    def test_source_byte_changes_are_detected_but_timestamps_are_not(self):
        with tempfile.TemporaryDirectory() as temporary:
            downloads = Path(temporary)
            source = lock_archive(downloads, "libsodium", b"old source")
            first = source_snapshot(downloads)
            source.touch()
            self.assertEqual(source_snapshot(downloads), first)
            lock_archive(downloads, "libsodium", b"new source")
            self.assertNotEqual(source_snapshot(downloads), first)
            # Bytes that no longer match SPC's own lock are never fingerprinted.
            source.write_bytes(b"patched source")
            with self.assertRaisesRegex(ValueError, "does not describe"):
                source_snapshot(downloads)

    def test_git_sources_are_fingerprinted_by_a_clean_locked_commit(self):
        with tempfile.TemporaryDirectory() as temporary:
            downloads = Path(temporary)
            repository = downloads / "libaom"
            repository.mkdir()

            def git(*arguments):
                return subprocess.run(
                    ["git", "-C", repository, "-c", "user.name=t", "-c", "user.email=t@t", *arguments],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()

            git("init", "-q")
            (repository / "README").write_text("aom")
            git("add", "README")
            git("commit", "-q", "-m", "aom")
            record = {"lock_type": "source", "cache_type": "git", "dirname": "libaom", "version": "dev-main"}
            write_json(
                downloads / ".cache.json", {"libaom": {"source": record | {"hash": git("rev-parse", "HEAD")}}}
            )
            self.assertEqual(source_snapshot(downloads)[0]["version"], "dev-main")
            (repository / "README").write_text("patched")
            with self.assertRaisesRegex(ValueError, "committed tree"):
                source_snapshot(downloads)
            write_json(downloads / ".cache.json", {"libaom": {"source": record | {"hash": "0" * 40}}})
            git("checkout", "-q", "README")
            with self.assertRaisesRegex(ValueError, "does not describe"):
                source_snapshot(downloads)

    def test_source_lock_cannot_read_outside_downloads_or_take_local_trees(self):
        for record in [
            {"lock_type": "source", "cache_type": "archive", "filename": "../private"},
            {"lock_type": "source", "cache_type": "local", "dirname": "elsewhere"},
            {"lock_type": "binary", "cache_type": "archive", "filename": "php.tar.xz"},
        ]:
            with tempfile.TemporaryDirectory() as temporary, self.subTest(record=record):
                downloads = Path(temporary)
                (downloads / "elsewhere").mkdir()
                write_json(downloads / ".cache.json", {"php-src": {"source": record}})
                with self.assertRaises(ValueError):
                    source_snapshot(downloads)


class DownloadRetryTests(unittest.TestCase):
    def attempt(self, codes, failed=None):
        """Run a download whose attempts exit with `codes`, each failure naming `failed`."""
        from runtime_packages.php import spc_download

        waits, calls, logs = [], iter(codes), []

        def run(arguments, cwd=None, env=None, **_):
            code = next(calls)
            logs.append(env["SPC_LOGS_DIR"])
            if code and failed:
                # As SPC 3.0.0 logs it, colours stripped.
                Path(env["SPC_LOGS_DIR"], "spc.output.log").write_text(
                    f"[INFO] Downloading\n Download failed\nFailed artifact: {failed}\n"
                )
            return subprocess.CompletedProcess(arguments, code)

        with (
            tempfile.TemporaryDirectory() as workspace,
            patch("runtime_packages.php.subprocess.run", side_effect=run),
        ):
            try:
                spc_download(["spc", "download"], workspace, {}, sleep=waits.append)
            finally:
                # Each attempt logs apart, inside the logs the job keeps.
                self.assertEqual(len(set(logs)), len(logs))
                for log in logs:
                    self.assertTrue(Path(log).is_relative_to(Path(workspace, "log")))
        return waits

    def test_a_failed_download_site_is_tried_again_after_a_wait(self):
        self.assertEqual(self.attempt([0]), [])
        self.assertEqual(self.attempt([75, 75, 0]), [60, 180])

    def test_other_failures_and_a_site_still_down_fail_the_preparation(self):
        from runtime_packages.php import SiteDown

        for codes in ([75, 75, 75], [1]):
            with self.subTest(codes=codes), self.assertRaises(subprocess.CalledProcessError):
                self.attempt(codes)
        with self.assertRaises(SiteDown) as down:
            self.attempt([75, 75, 75], failed="libtiff")
        self.assertEqual(down.exception.artifact, "libtiff")
        with self.assertRaises(SiteDown) as down:
            self.attempt([75, 75, 75])
        self.assertIsNone(down.exception.artifact)


MIRROR = "https://binaries.fadogen.app/"
TIFF = b"tiff 4.7.2 as osgeo served it"
TIFF_SHA = hashlib.sha256(TIFF).hexdigest()
TIFF_URL = f"{MIRROR}sources/{TIFF_SHA}/tiff-4.7.2.tar.xz"
SHIPPED_TIFF = {"name": "libtiff", "version": "4.7.2", "sha256": TIFF_SHA, "url": TIFF_URL}
AOM_URL = f"{MIRROR}sources/{'c' * 64}/libaom-0123456789ab.tar.gz"
SHIPPED_AOM = {"name": "libaom", "version": "dev-main", "sha256": "c" * 64, "url": AOM_URL}
SHIPPED_IMAP = {
    "name": "imap",
    "version": "2007f",
    "sha256": "e" * 64,
    "url": f"{MIRROR}sources/{'e' * 64}/imap.tgz",
}


class FakeSpc:
    """SPC's download and dev:info, with some upstream sites down."""

    def __init__(self, workspace, *, needed, down, declared, served=None, failure=75, names=True):
        self.downloads = Path(workspace) / "downloads"
        self.needed, self.down, self.declared = needed, set(down), declared
        self.served = {TIFF_URL: TIFF} | (served or {})
        self.failure, self.names = failure, names
        self.calls = []

    def lock(self, name, filename, content, config, version):
        self.downloads.mkdir(exist_ok=True)
        (self.downloads / filename).write_bytes(content)
        path = self.downloads / ".cache.json"
        cache = json.loads(path.read_text()) if path.exists() else {}
        cache[name] = {
            "source": {
                "lock_type": "source",
                "cache_type": "archive",
                "filename": filename,
                "hash": hashlib.sha1(content).hexdigest(),
                "version": version,
                "config": config,
            },
            "binary": [],
        }
        write_json(path, cache)

    def __call__(self, arguments, cwd=None, env=None, **_):
        self.calls.append(list(arguments))
        command = arguments[1]
        if command == "dev:info":
            name = arguments[2]
            if name not in self.declared:
                return subprocess.CompletedProcess(arguments, 1, "", "unknown")
            document = {"name": name, "artifact": {"source": self.declared[name]}}
            return subprocess.CompletedProcess(arguments, 0, "[INFO] spc\n" + json.dumps(document), "")
        redirects = dict(
            argument.removeprefix("--custom-url=").split(":", 1)
            for argument in arguments
            if argument.startswith("--custom-url=")
        )
        path = self.downloads / ".cache.json"
        for name in self.needed:
            if path.exists() and name in json.loads(path.read_text()):
                continue
            if name in redirects:
                url = redirects[name]
                self.lock(name, url.rsplit("/", 1)[1], self.served[url], {"url": url}, None)
            elif name in self.down:
                # SPC stops at the first artifact that fails and names it.
                if self.names:
                    Path(env["SPC_LOGS_DIR"], "spc.output.log").write_text(f"Failed artifact: {name}\n")
                return subprocess.CompletedProcess(arguments, self.failure)
            else:
                self.lock(name, f"{name}.tar.gz", name.encode(), self.declared[name], "1.0")
        return subprocess.CompletedProcess(arguments, 0)


class CatalogueFallbackTests(unittest.TestCase):
    DECLARED = {
        "curl": CURL,
        "libtiff": {"type": "filelist", "url": "https://download.osgeo.org/libtiff/"},
        "libaom": {"type": "git", "url": "https://aomedia.googlesource.com/aom"},
        "imap": {"type": "url", "url": "https://imap.test/imap.tgz"},
    }

    def download(self, workspace, shipped, **fake):
        from runtime_packages.php import download_sources

        spc = FakeSpc(workspace, declared=self.DECLARED, **fake)
        with patch("runtime_packages.php.subprocess.run", side_effect=spc):
            taken = download_sources(
                ["spc", "download", "--for-packages=php-cli"],
                "spc",
                workspace,
                {},
                shipped,
                sleep=lambda _: None,
            )
        return taken, spc

    def test_the_catalogue_ships_each_mirrored_source_with_a_version_the_target_record_first(self):
        from runtime_packages.php import shipped_sources

        newer = SHIPPED_TIFF | {"version": "4.7.3"}
        icu = {"name": "icu", "version": "release-77-1", "sha256": "a" * 64, "url": TIFF_URL}
        shipped = shipped_sources(
            # The plan pins php-src and ICU: the catalogue cannot stand in for their planned bytes.
            {"php-src", "ext-xdebug", "icu"},
            [
                SHIPPED_TIFF,
                {"name": "php-src", "version": "8.5.10", "sha256": "a" * 64, "url": TIFF_URL},
                icu,
            ],
            [
                newer,
                SHIPPED_IMAP,
                {"name": "bzip2", "sha256": "f" * 64, "url": f"{MIRROR}sources/{'f' * 64}/b.tgz"},
            ],
            None,
        )
        self.assertEqual(shipped, {"libtiff": SHIPPED_TIFF, "imap": SHIPPED_IMAP})
        for row in [
            SHIPPED_TIFF | {"url": "https://download.osgeo.org/libtiff/tiff-4.7.2.tar.xz"},
            SHIPPED_TIFF | {"sha256": "d" * 64},
            SHIPPED_TIFF | {"version": 4.7},
        ]:
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, "not a mirrored archive"):
                shipped_sources(set(), [row])

    def test_a_source_whose_site_stays_down_comes_from_the_archive_the_catalogue_ships(self):
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(StringIO()) as output:
            taken, spc = self.download(
                temporary,
                {"libtiff": SHIPPED_TIFF, "imap": SHIPPED_IMAP, "libaom": SHIPPED_AOM},
                needed=["curl", "libtiff", "libaom"],
                down=["libtiff"],
            )
            self.assertEqual(taken, {"libtiff": SHIPPED_TIFF})
            downloads = Path(temporary) / "downloads"
            lock = {name: entry for name, _, _, entry in download_lock(downloads)}
            self.assertEqual(lock["libtiff"]["version"], "4.7.2")
            self.assertEqual(lock["libtiff"]["config"], {"url": TIFF_URL})
            self.assertEqual(lock["curl"]["config"], CURL)
            snapshot = {row["name"]: row for row in source_snapshot(downloads)}
            self.assertEqual(snapshot["libtiff"]["sha256"], TIFF_SHA)
            self.assertEqual(sorted(lock), ["curl", "libaom", "libtiff"])
        # SPC named libtiff: only libtiff came from the catalogue, the Git tree and the rest from upstream.
        inspected = [call[2] for call in spc.calls if call[1] == "dev:info"]
        self.assertEqual(inspected, ["libtiff"])
        self.assertIn("::warning::The site of libtiff failed", output.getvalue())

    def test_a_second_site_down_costs_another_round(self):
        imap = b"imap 2007f as its site served it"
        sha = hashlib.sha256(imap).hexdigest()
        imap_row = SHIPPED_IMAP | {"sha256": sha, "url": f"{MIRROR}sources/{sha}/imap.tgz"}
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(StringIO()) as output:
            taken, spc = self.download(
                temporary,
                {"libtiff": SHIPPED_TIFF, "imap": imap_row},
                needed=["libtiff", "imap"],
                down=["libtiff", "imap"],
                served={imap_row["url"]: imap},
            )
        self.assertEqual(taken, {"libtiff": SHIPPED_TIFF, "imap": imap_row})
        builds = [call for call in spc.calls if call[1] == "download"]
        # Three attempts per round, the third round downloading both from the catalogue.
        self.assertEqual(len(builds), 7)
        self.assertEqual(
            [argument for argument in builds[-1] if argument.startswith("--custom-url=")],
            [f"--custom-url=imap:{imap_row['url']}", f"--custom-url=libtiff:{TIFF_URL}"],
        )
        self.assertIn("::warning::The site of imap failed", output.getvalue())

    def test_a_shipped_source_the_target_does_not_request_stays_out_of_what_it_took(self):
        # FrankenPHP leaves imap out while the PHP record beside it ships imap.
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(StringIO()) as output:
            taken, _ = self.download(
                temporary,
                {"libtiff": SHIPPED_TIFF, "imap": SHIPPED_IMAP},
                needed=["curl", "libtiff"],
                down=["libtiff", "imap"],
            )
            self.assertEqual(taken, {"libtiff": SHIPPED_TIFF})
            lock = {name: entry for name, _, _, entry in download_lock(Path(temporary) / "downloads")}
            self.assertEqual(sorted(lock), ["curl", "libtiff"])
        self.assertIn("::warning::The site of libtiff failed", output.getvalue())
        self.assertNotIn("::warning::The site of imap failed", output.getvalue())

    def test_the_lock_check_accepts_a_taken_source_only_from_its_shipped_url(self):
        taken = {"libtiff": SHIPPED_TIFF}
        check_provenance(
            PACKAGE,
            [*pinned(), ("libtiff", "source", None, entry("source", {"url": TIFF_URL}))],
            DECLARED,
            taken,
        )
        moved = (
            "libtiff",
            "source",
            None,
            entry("source", {"url": f"{MIRROR}sources/{'d' * 64}/tiff.tar.xz"}),
        )
        with self.assertRaisesRegex(ValueError, "libtiff from its planned URL"):
            check_provenance(PACKAGE, [*pinned(), moved], DECLARED, taken)

    def test_nothing_the_catalogue_cannot_stand_in_for_is_taken_from_it(self):
        cases = {
            "not shipped": {"shipped": {}, "down": ["libtiff"], "needed": ["curl", "libtiff"]},
            "a Git tree": {"shipped": {"libaom": SHIPPED_AOM}, "down": ["libaom"], "needed": ["libaom"]},
            "not a site failure": {
                "shipped": {"libtiff": SHIPPED_TIFF},
                "down": ["libtiff"],
                "needed": ["libtiff"],
                "failure": 1,
            },
            "no artifact named": {
                "shipped": {"libtiff": SHIPPED_TIFF},
                "down": ["libtiff"],
                "needed": ["libtiff"],
                "names": False,
            },
        }
        for case, fake in cases.items():
            shipped = fake.pop("shipped")
            with (
                self.subTest(case=case),
                tempfile.TemporaryDirectory() as temporary,
                redirect_stdout(StringIO()),
                self.assertRaises(subprocess.CalledProcessError),
            ):
                self.download(temporary, shipped, **fake)

    def test_bytes_other_than_the_shipped_ones_fail_the_preparation(self):
        with (
            tempfile.TemporaryDirectory() as temporary,
            redirect_stdout(StringIO()),
            self.assertRaisesRegex(ValueError, "differs from the archive the catalogue ships"),
        ):
            self.download(
                temporary,
                {"libtiff": SHIPPED_TIFF},
                needed=["libtiff"],
                down=["libtiff"],
                served={TIFF_URL: b"other bytes"},
            )


class PinnedVersionTests(unittest.TestCase):
    ICU = {"version": "79.1", "url": "https://x.test/icu4c-79.1-sources.tgz"}

    def lock(self, downloads, content, config, version=None):
        path = lock_archive(downloads, "icu", content, version=version)
        cache = json.loads((downloads / ".cache.json").read_text())
        cache["icu"]["source"]["config"] = config
        write_json(downloads / ".cache.json", cache)
        return path

    def test_a_pinned_source_locks_the_version_its_plan_names(self):
        from runtime_packages.php import record_versions

        with tempfile.TemporaryDirectory() as temporary:
            downloads = Path(temporary)
            self.lock(downloads, b"icu", {"url": self.ICU["url"]})
            row = self.ICU | {"sha256": hashlib.sha256(b"icu").hexdigest()}
            record_versions(downloads, {"icu": row}, "its planned URL")
            [source] = source_snapshot(downloads)
            self.assertEqual(source["version"], "79.1")

    def test_a_pinned_source_from_elsewhere_or_with_other_bytes_fails(self):
        from runtime_packages.php import record_versions

        row = self.ICU | {"sha256": hashlib.sha256(b"icu").hexdigest()}
        for content, config, version, message in [
            (b"other", {"url": self.ICU["url"]}, None, "Downloaded icu differs from its planned URL"),
            (
                b"icu",
                {"url": "https://mirror.test/icu.tgz"},
                None,
                "did not download icu from its planned URL",
            ),
            # SPC resolved a release of its own instead of taking the planned URL.
            (b"icu", {"type": "ghrel", "repo": "unicode-org/icu"}, "77.1", "did not download icu"),
        ]:
            with (
                self.subTest(message=message),
                tempfile.TemporaryDirectory() as temporary,
                self.assertRaisesRegex(ValueError, message),
            ):
                self.lock(Path(temporary), content, config, version)
                record_versions(Path(temporary), {"icu": row}, "its planned URL")
        with (
            tempfile.TemporaryDirectory() as temporary,
            self.assertRaisesRegex(ValueError, "did not download icu"),
        ):
            write_json(Path(temporary) / ".cache.json", {})
            record_versions(Path(temporary), {"icu": row}, "its planned URL")

    def test_a_pinned_source_is_downloaded_from_its_planned_url(self):
        from runtime_packages.php import pinned_artifacts

        fixed = self.ICU | {"name": "icu", "artifact": "icu", "fix": True, "sha256": "c" * 64}
        package = PACKAGE | {"components": [*PACKAGE["components"], fixed]}
        arguments = download_arguments("/test/spc", package)
        self.assertIn(f"--custom-url=icu:{self.ICU['url']}", arguments)
        self.assertEqual(sum(argument.startswith("--custom-url=") for argument in arguments), 3)
        check_provenance(
            package, [*pinned(), ("icu", "source", None, entry("source", {"url": self.ICU["url"]}))], {}
        )
        with self.assertRaisesRegex(ValueError, "icu from its planned URL"):
            check_provenance(
                package,
                [*pinned(), ("icu", "source", None, entry("source", {"url": "https://x.test/77.tgz"}))],
                {},
            )
        # A fix replaces SPC's source only where the target downloads that library,
        # PHP 8.6 leaving out the extensions that link unixODBC for instance.
        check_provenance(package, pinned(), {})
        self.assertEqual(
            sorted(pinned_artifacts(package, {"php-src", "ext-xdebug"})), ["ext-xdebug", "php-src"]
        )
        self.assertEqual(sorted(pinned_artifacts(package)), ["ext-xdebug", "icu", "php-src"])
        # php-src and Xdebug have no such exception.
        with self.assertRaisesRegex(ValueError, "did not download ext-xdebug"):
            check_provenance(package, pinned()[:1], {})


class DowngradeTests(unittest.TestCase):
    def test_locked_versions_order_whatever_their_spelling(self):
        from runtime_packages.php import version_key

        ordered = [
            ["3.2.17RC1", "3.2.17", "3.2.18-alpha", "3.2.18b2", "3.2.18"],
            ["release-77-1", "release-78-2"],
            ["curl-8_9_0", "curl-8_23_0"],
            ["VER-2-14-3", "VER-2-15-0"],
            ["7.1.2-9", "7.1.2-37"],
            ["v1.19", "1.19.1"],
        ]
        for versions in ordered:
            with self.subTest(versions=versions):
                keys = [version_key(version) for version in versions]
                self.assertEqual(keys, sorted(keys))
                self.assertEqual(len(set(keys)), len(keys))
        self.assertEqual(version_key("1.19.0"), version_key("v1.19"))
        self.assertEqual(version_key("1.0.22-RELEASE"), version_key("1.0.22"))
        for version in ["main", "1.2.3p1", "6.5+20250216", "1.2.3-custom"]:
            with self.subTest(version=version):
                self.assertIsNone(version_key(version))

    def check(self, version, published, *, downgrades=None, git=False):
        from runtime_packages.php import check_downgrades

        lock = [("icu", "source", None, {"cache_type": "git" if git else "archive"})]
        sources = [{"name": "icu", "kind": "source", "version": version, "sha256": "a" * 64}]
        package = {"downgrades": downgrades or {}}
        check_downgrades(
            package, lock, sources, [{"name": "icu", "url": "u", "sha256": "b" * 64} | published]
        )

    def test_an_older_artifact_fails_unless_php_json_names_it(self):
        with self.assertRaisesRegex(ValueError, "icu release-77-1 is older than the published release-79-1"):
            self.check("release-77-1", {"version": "release-79-1"})
        for version, published in [("main", "release-79-1"), ("1.2.3", "1.2.3p1")]:
            with self.subTest(version=version), self.assertRaisesRegex(ValueError, "Cannot order icu"):
                self.check(version, {"version": published})
        self.check("release-77-1", {"version": "release-79-1"}, downgrades={"icu": "release-77-1"})
        for version, published in [
            ("release-79-1", {"version": "release-79-1"}),
            ("release-80-1", {"version": "release-79-1"}),
            ("release-77-1", {}),
            (None, {"version": "release-79-1"}),
        ]:
            with self.subTest(version=version, published=published):
                self.check(version, published)
        self.check("dev-main+073dd79", {"version": "dev-main+ffffff0"}, git=True)
        # A recipe that moves from a branch to releases, as libaom did in SPC 3.0.1.
        self.check("3.15.3", {"version": "dev-main+41abf48"})
        with self.assertRaisesRegex(ValueError, "Cannot order icu"):
            self.check("3.15.3", {"version": "dev-main"})


if __name__ == "__main__":
    unittest.main()
