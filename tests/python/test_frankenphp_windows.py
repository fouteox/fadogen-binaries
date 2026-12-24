"""FrankenPHP on Windows, built by Go against the thread-safe PHP of windows.php.net."""

import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github/scripts"))
from native_packages.common import file_digest
from native_packages.planning import archive_name, fingerprint, identity
from runtime_packages.php import (
    EMBED_CLI_OBJECT,
    FRANKENPHP_WINDOWS_TAGS,
    archive_symbols,
    build_windows,
    declare_call_stack_intrinsic,
    declare_vectorcall_for_clang,
    frankenphp_go_build,
    frankenphp_go_environment,
    leave_tls_cache_to_embed,
    php_packager_digest,
    prune_thread_safe_tree,
    vcpkg_libraries,
    vcpkg_ports,
    visual_studio_llvm,
    windows_dlls,
    windows_frankenphp_package,
)
from runtime_packages.php_smoke import frankenphp_environment
from runtime_packages.smoke import Harness

FRANKENPHP = {"minimum": "1.13.2", "packages": ["brotli", "watcher"], "without": ["imap"]}
BASELINE = "817892b0ecbc6af994dd6df999c73faf795adbf2"


def static_library(symbols):
    """An archive whose first linker member names these symbols, as php8embed.lib's does."""
    names = b"".join(symbol.encode() + b"\0" for symbol in symbols)
    table = len(symbols).to_bytes(4, "big") + bytes(4 * len(symbols)) + names
    header = b"/".ljust(16) + b"0".ljust(12) + b"0".ljust(6) + b"0".ljust(6) + b"0".ljust(8)
    return b"!<arch>\n" + header + str(len(table)).encode().ljust(10) + b"`\n" + table


FRANKENPHP_C = (
    '#include "frankenphp.h"\n\n#if defined(PHP_WIN32) && defined(ZTS)\n'
    "/* php8embed.lib's objects reference this per-binary TLS cache pointer. */\n"
    "TSRMLS_MAIN_CACHE_DEFINE()\n#endif\n\nstatic const char *MODULES_TO_RELOAD[] = {};\n"
)


def windows_release(version, abi, *, thread_safe_abi=None):
    thread_safe_abi = thread_safe_abi or abi
    return {
        "version": version,
        f"nts-{abi}-x64": {
            "mtime": "2026-11-19T14:20:06+00:00",
            "zip": {"path": f"php-{version}-nts-Win32-{abi}-x64.zip", "sha256": "a" * 64},
        },
        f"ts-{thread_safe_abi}-x64": {
            "mtime": "2026-11-19T14:20:06+00:00",
            "zip": {"path": f"php-{version}-Win32-{thread_safe_abi}-x64.zip", "sha256": "b" * 64},
            "devel_pack": {
                "path": f"php-devel-pack-{version}-Win32-{thread_safe_abi}-x64.zip",
                "sha256": "c" * 64,
            },
        },
    }


WINDOWS = {"8.4": windows_release("8.4.28", "vs17"), "8.6": windows_release("8.6.0", "vs18")}
GO = {
    "name": "go",
    "version": "1.27.5",
    "sha256": "d" * 64,
    "url": "https://go.dev/dl/go1.27.5.windows-amd64.zip",
}


class Cache:
    """A source cache that names each URL's bytes by a checksum of the URL."""

    def source(self, url):
        return {"url": url, "sha256": f"{abs(hash(url)):064x}"[-64:]}


def windows_php(major="8.4", version="8.4.28"):
    return {
        "service": "php",
        "major": major,
        "version": version,
        "releaseDate": "2026-11-19T14:20:06+00:00",
        "os": "windows",
        "arch": "x86_64",
        "runner": "windows-2025",
        "packager": "e" * 64,
        "engine": "vendor",
        "xdebug": "3.5.0",
        "redis": "6.3.0",
        "components": [{"name": "php", "version": version, "url": "https://php.zip", "sha256": "a" * 64}],
    }


def thread_safe_dlls(major="8.4", abi="vs17"):
    return {
        "xdebug": ("3.5.0", f"https://xdebug.org/files/php_xdebug-3.5.0-{major}-ts-{abi}-x86_64.dll"),
        "redis": (
            "6.3.0",
            "https://downloads.php.net/~windows/pecl/releases/redis/6.3.0/"
            f"php_redis-6.3.0-{major}-ts-{abi}-x64.zip",
        ),
    }


def planned(package):
    package = dict(package)
    package["deps"] = fingerprint(package)
    package["id"] = identity(package)
    package["filename"] = archive_name(package, package["deps"])
    return package


def frankenphp_package(*, release="1.14.1", dlls=None, php=None):
    return windows_frankenphp_package(
        php or windows_php(),
        WINDOWS,
        FRANKENPHP,
        {"frankenphp": release, "go": GO, "dlls": thread_safe_dlls() if dlls is None else dlls},
        Cache(),
    )


class WindowsFrankenPHPPlanTests(unittest.TestCase):
    def test_a_branch_builds_frankenphp_from_the_thread_safe_build_of_its_php(self):
        package = planned(frankenphp_package())
        self.assertEqual(package["id"], "frankenphp-8.4-windows-x86_64")
        self.assertEqual(
            {
                key: package[key]
                for key in ["service", "engine", "version", "runner", "frankenphp", "without"]
            },
            {
                "service": "frankenphp",
                "engine": "go",
                "version": "8.4.28",
                "runner": "windows-2025",
                "frankenphp": "1.14.1",
                "without": [],
            },
        )
        names = [row["name"] for row in package["components"]]
        self.assertEqual(names, ["php", "php-devel", "xdebug", "redis", "frankenphp", "go", "recipe"])
        php, devel = package["components"][:2]
        self.assertEqual(
            (php["url"], php["sha256"]),
            ("https://windows.php.net/downloads/releases/php-8.4.28-Win32-vs17-x64.zip", "b" * 64),
        )
        self.assertEqual(
            (devel["url"], devel["sha256"]),
            ("https://windows.php.net/downloads/releases/php-devel-pack-8.4.28-Win32-vs17-x64.zip", "c" * 64),
        )
        self.assertIn("-8.4-ts-vs17-", package["components"][2]["url"])
        self.assertEqual(
            package["components"][4]["url"],
            "https://github.com/php/frankenphp/archive/refs/tags/v1.14.1.tar.gz",
        )
        self.assertEqual(package["components"][5], GO)
        # The PECL releases it loads are those of the thread-safe DLLs it carries.
        self.assertEqual((package["xdebug"], package["redis"]), ("3.5.0", "6.3.0"))
        self.assertNotEqual(package["deps"], planned(windows_php())["deps"])

    def test_a_dll_without_a_thread_safe_build_is_left_out_by_name(self):
        package = frankenphp_package(dlls={"redis": thread_safe_dlls()["redis"]})
        self.assertNotIn("xdebug", package)
        self.assertEqual(package["redis"], "6.3.0")
        self.assertNotIn("xdebug", [row["name"] for row in package["components"]])
        # Publication expects the modules of the PHP package less those it names.
        self.assertEqual(package["without"], ["xdebug"])

    def test_only_the_dlls_of_the_php_package_are_carried(self):
        php = windows_php()
        del php["redis"]
        package = frankenphp_package(php=php)
        self.assertNotIn("redis", package)
        self.assertNotIn("redis", [row["name"] for row in package["components"]])
        self.assertEqual((package["xdebug"], package["without"]), ("3.5.0", []))

    def test_a_thread_safe_dll_of_another_release_fails_the_plan(self):
        dlls = thread_safe_dlls() | {"redis": ("6.2.0", thread_safe_dlls()["redis"][1])}
        with self.assertRaisesRegex(ValueError, "another release"):
            frankenphp_package(dlls=dlls)

    def test_a_release_below_the_floor_fails_the_plan(self):
        for release in ["1.13.1", "latest"]:
            with self.subTest(release=release), self.assertRaisesRegex(ValueError, "FrankenPHP"):
                frankenphp_package(release=release)

    def test_a_thread_safe_build_of_another_release_or_compiler_fails_the_plan(self):
        missing = windows_release("8.4.28", "vs17")
        del missing["ts-vs17-x64"]
        for windows, php in [
            ({"8.4": windows_release("8.4.28", "vs17", thread_safe_abi="vs16")}, windows_php()),
            (WINDOWS, windows_php(version="8.4.27")),
            ({"8.4": missing}, windows_php()),
        ]:
            with self.subTest(windows=windows, version=php["version"]), self.assertRaises(ValueError):
                windows_frankenphp_package(
                    php,
                    windows,
                    FRANKENPHP,
                    {"frankenphp": "1.14.1", "go": GO, "dlls": thread_safe_dlls()},
                    Cache(),
                )

    def test_the_thread_safe_dlls_are_probed_at_their_own_urls(self):
        expected = {name: url for name, (_, url) in thread_safe_dlls().items()}
        with patch("runtime_packages.php.published", lambda url: url in expected.values()):
            dlls = windows_dlls(
                {"8.4": WINDOWS["8.4"]},
                ["8.4"],
                {"xdebug": ("3.5.0", ["8.4"]), "redis": ("6.3.0", ["8.4"])},
                thread_safe=True,
            )
        self.assertEqual({name: url for name, (_, url) in dlls["8.4"].items()}, expected)


class WindowsFrankenPHPBuildTests(unittest.TestCase):
    def test_vcpkg_installs_the_ports_of_frankenphps_manifest_at_its_baseline(self):
        manifest = {"dependencies": ["brotli", {"name": "pthreads"}], "builtin-baseline": BASELINE}
        self.assertEqual(vcpkg_ports(manifest), (BASELINE, ["brotli", "pthreads"]))
        for broken in [
            {"dependencies": ["brotli"]},
            {"dependencies": ["brotli"], "builtin-baseline": "main"},
            {"dependencies": [], "builtin-baseline": BASELINE},
            {"dependencies": ["brotli --head"], "builtin-baseline": BASELINE},
            {"dependencies": [{"features": []}], "builtin-baseline": BASELINE},
        ]:
            with self.subTest(manifest=broken), self.assertRaisesRegex(ValueError, "vcpkg"):
                vcpkg_ports(broken)

    def test_pkgconf_comes_from_the_same_vcpkg_in_a_tree_apart_from_the_ports(self):
        commands = []
        with tempfile.TemporaryDirectory() as temporary:
            source, root = Path(temporary, "source"), Path(temporary, "vcpkg")
            source.mkdir()
            (source / "vcpkg.json").write_text(
                json.dumps({"dependencies": ["brotli", "pthreads"], "builtin-baseline": BASELINE})
            )
            with patch("runtime_packages.php.subprocess.run", lambda command, **_: commands.append(command)):
                libraries, ports, pkg_config = vcpkg_libraries(source, root)
        installs = {
            next(part for part in command if str(part).startswith("--x-install-root=")): command[
                command.index("--disable-metrics") + 1 :
            ]
            for command in commands
            if command[1:2] == ["install"]
        }
        self.assertEqual(
            installs,
            {
                f"--x-install-root={root / 'installed'}": ["brotli", "pthreads"],
                f"--x-install-root={root / 'tools'}": ["pkgconf"],
            },
        )
        self.assertEqual((libraries, ports), (root / "installed/x64-windows", ["brotli", "pthreads"]))
        self.assertEqual(pkg_config, root / "tools/x64-windows/tools/pkgconf/pkgconf.exe")

    def test_the_llvm_of_visual_studio_is_the_x64_hosted_one_with_every_tool(self):
        tools = ["clang.exe", "lld-link.exe", "llvm-ar.exe"]
        with tempfile.TemporaryDirectory() as temporary:
            installation = Path(temporary)

            def lookup():
                with (
                    patch.dict(os.environ, {"ProgramFiles(x86)": temporary}),
                    patch("runtime_packages.php.run", return_value=f"{installation}\r\n"),
                ):
                    return visual_studio_llvm()

            with self.assertRaisesRegex(ValueError, "no directory with clang.exe"):
                lookup()
            older = installation / "VC/Tools/Llvm/bin"
            older.mkdir(parents=True)
            for tool in tools:
                (older / tool).touch()
            self.assertEqual(lookup(), older)
            x64 = installation / "VC/Tools/Llvm/x64/bin"
            x64.mkdir(parents=True)
            for tool in tools[:-1]:
                (x64 / tool).touch()
            self.assertEqual(lookup(), older)
            (x64 / tools[-1]).touch()
            self.assertEqual(lookup(), x64)
        with (
            patch.dict(os.environ, {"ProgramFiles(x86)": "C:/x86"}),
            patch("runtime_packages.php.run", return_value="\r\n"),
            self.assertRaisesRegex(ValueError, "No Visual Studio installation has the clang component"),
        ):
            visual_studio_llvm()

    def test_an_arm64_build_takes_the_arm64_hosted_llvm_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            installation = Path(temporary)
            for directory in ["VC/Tools/Llvm/x64/bin", "VC/Tools/Llvm/ARM64/bin"]:
                (installation / directory).mkdir(parents=True)
                for tool in ["clang.exe", "lld-link.exe", "llvm-ar.exe"]:
                    (installation / directory / tool).touch()
            with (
                patch.dict(os.environ, {"ProgramFiles(x86)": temporary}),
                patch("runtime_packages.php.run", return_value=f"{installation}\r\n"),
            ):
                self.assertEqual(visual_studio_llvm("arm64"), installation / "VC/Tools/Llvm/ARM64/bin")
                self.assertEqual(visual_studio_llvm(), installation / "VC/Tools/Llvm/x64/bin")

    def test_the_call_stack_header_of_php_8_3_gets_the_intrinsics_php_8_4_includes(self):
        php83 = (
            '#ifndef ZEND_CALL_STACK_H\r\n#include "zend.h"\r\n#include "zend_portability.h"\r\n'
            "#ifdef __APPLE__\r\n# include <pthread.h>\r\n#endif\r\n"
            "static inline void *zend_call_stack_position(void) {\r\n"
            "\treturn _AddressOfReturnAddress();\r\n}\r\n"
        )
        php84 = php83.replace(
            '"zend_portability.h"\r\n',
            '"zend_portability.h"\r\n#ifdef _MSC_VER\r\n# include <intrin.h>\r\n#endif\r\n',
        )
        with tempfile.TemporaryDirectory() as temporary:
            header = Path(temporary, "include/Zend/zend_call_stack.h")
            header.parent.mkdir(parents=True)
            header.write_bytes(php83.encode())
            declare_call_stack_intrinsic(temporary)
            self.assertEqual(header.read_bytes().decode(), php84)
            declare_call_stack_intrinsic(temporary)
            self.assertEqual(header.read_bytes().decode(), php84)
            header.write_bytes(php83.replace('#include "zend_portability.h"', "").encode())
            with self.assertRaisesRegex(ValueError, "zend_portability"):
                declare_call_stack_intrinsic(temporary)

    def test_clang_calls_the_fastcall_functions_of_php_8_3_under_vectorcall_as_php_8_4_does(self):
        php83 = (
            "#if defined(__GNUC__) && ZEND_GCC_VERSION >= 3004 && defined(__i386__)\r\n"
            "# define ZEND_FASTCALL __attribute__((fastcall))\r\n"
            "#elif defined(_MSC_VER) && defined(_M_IX86) && _MSC_VER == 1700\r\n# define ZEND_FASTCALL __fastcall\r\n"
            "#elif defined(_MSC_VER) && _MSC_VER >= 1800 && !defined(__clang__)\r\n"
            "# define ZEND_FASTCALL __vectorcall\r\n#else\r\n# define ZEND_FASTCALL\r\n#endif\r\n"
        )
        php84 = php83.replace(" && !defined(__clang__)", "")
        with tempfile.TemporaryDirectory() as temporary:
            header = Path(temporary, "include/Zend/zend_portability.h")
            header.parent.mkdir(parents=True)
            header.write_bytes(php83.encode())
            declare_vectorcall_for_clang(temporary)
            self.assertEqual(header.read_bytes().decode(), php84)
            declare_vectorcall_for_clang(temporary)
            self.assertEqual(header.read_bytes().decode(), php84)
            header.write_bytes((php83 + php83).encode())
            with self.assertRaisesRegex(ValueError, "more than once"):
                declare_vectorcall_for_clang(temporary)

    def test_the_symbol_table_of_a_static_library_names_what_its_members_define(self):
        with tempfile.TemporaryDirectory() as temporary:
            library = Path(temporary, "php8embed.lib")
            library.write_bytes(static_library(["_tsrm_ls_cache", "__imp_php_embed_init", "php_embed_init"]))
            self.assertEqual(
                archive_symbols(library), {"_tsrm_ls_cache", "__imp_php_embed_init", "php_embed_init"}
            )
            library.write_bytes(b"!<arch>\n" + b"php_embed.obj/".ljust(16) + b" " * 44)
            with self.assertRaisesRegex(ValueError, "not an archive with a symbol table"):
                archive_symbols(library)
            library.write_bytes(b"embed")
            with self.assertRaisesRegex(ValueError, "not an archive with a symbol table"):
                archive_symbols(library)

    def test_the_embed_library_of_php_before_8_6_keeps_the_only_tls_cache(self):
        with tempfile.TemporaryDirectory() as temporary:
            source, library = Path(temporary), Path(temporary, "php8embed.lib")
            frankenphp_c = source / "frankenphp.c"
            # From PHP 8.6, the stripped CLI objects took the definition with them.
            library.write_bytes(static_library(["php_embed_init"]))
            frankenphp_c.write_bytes(FRANKENPHP_C.encode())
            leave_tls_cache_to_embed(source, library)
            self.assertEqual(frankenphp_c.read_bytes().decode(), FRANKENPHP_C)
            # Before PHP 8.6, php_embed.obj defines it.
            library.write_bytes(static_library(["_tsrm_ls_cache", "php_embed_init"]))
            leave_tls_cache_to_embed(source, library)
            self.assertEqual(
                frankenphp_c.read_bytes().decode(), FRANKENPHP_C.replace("TSRMLS_MAIN_CACHE_DEFINE()", "")
            )
            leave_tls_cache_to_embed(source, library)
            self.assertNotIn("TSRMLS_MAIN_CACHE_DEFINE", frankenphp_c.read_text())
            frankenphp_c.write_bytes((FRANKENPHP_C + "TSRMLS_MAIN_CACHE_DEFINE()\n").encode())
            with self.assertRaisesRegex(ValueError, "more than once"):
                leave_tls_cache_to_embed(source, library)

    def test_only_the_objects_of_the_cli_sapi_leave_the_embed_library(self):
        for member in [r"x64\Release_TS\sapi\cli\php_cli.obj", r"D:\b\sapi\cli\ps_title.obj"]:
            self.assertTrue(EMBED_CLI_OBJECT.fullmatch(member), member)
        for member in [r"x64\Release_TS\sapi\embed\php_embed.obj", r"x64\Release_TS\main\main.obj"]:
            self.assertFalse(EMBED_CLI_OBJECT.fullmatch(member), member)

    def test_go_compiles_against_the_thread_safe_php_with_clang_and_lld(self):
        package = frankenphp_package()
        toolchain = {
            "goroot": Path("D:/w/go"),
            "gopath": Path("D:/w/gopath"),
            "llvm": Path("/vs/llvm/bin"),
            "pkg_config": Path("D:/w/pkgconf.exe"),
        }
        with patch.dict(os.environ, {"PATH": "C:/Windows", "GH_TOKEN": "secret", "SPC_TARGET": "x"}):
            env = frankenphp_go_environment(
                package, toolchain, Path("D:/w/vcpkg"), Path("D:/w/devel"), Path("D:/w/link")
            )
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("SPC_TARGET", env)
        self.assertEqual(env["PATH"].split(os.pathsep)[0], str(Path("/vs/llvm/bin")))
        self.assertEqual(
            (env["CC"], env["CXX"], env["CGO_ENABLED"], env["GOTOOLCHAIN"]),
            ("clang", "clang++", "1", "local"),
        )
        # cgo asks this pkgconf, never the runner's, for the flags of Brotli.
        self.assertEqual(env["PKG_CONFIG"], str(Path("D:/w/pkgconf.exe")))
        cflags = env["CGO_CFLAGS"].split()
        # cgo also preprocesses the assembly of Go's runtime with these flags.
        self.assertNotIn("-include", cflags)
        self.assertIn("-DFRANKENPHP_VERSION=1.14.1", cflags)
        for directory in ["include/", "include/main", "include/TSRM", "include/Zend", "include/ext"]:
            self.assertIn(f"-ID:/w/devel/{directory}".rstrip("/"), [flag.rstrip("/") for flag in cflags])
        self.assertEqual(
            env["CGO_LDFLAGS"].split(),
            ["-LD:/w/vcpkg/lib", "-lbrotlienc", "-LD:/w/link", "-LD:/w/devel/lib", "-lphp8ts", "-lphp8embed"],
        )
        command = frankenphp_go_build(package, Path("D:/w/go"), Path("D:/w/frankenphp.exe"))
        self.assertEqual(command[1:4], ["build", "-tags", FRANKENPHP_WINDOWS_TAGS])
        self.assertEqual(set(FRANKENPHP_WINDOWS_TAGS.split(",")), {"nomercure", "novulcain", "nowatcher"})
        # The qualification reads this release and PHP version from `frankenphp version`.
        self.assertIn("CustomVersion=FrankenPHP v1.14.1 PHP 8.4.28 Caddy'", command[5])
        self.assertIn("-extldflags=-fuse-ld=lld", command[5])
        self.assertEqual(command[-3:], ["-o", str(Path("D:/w/frankenphp.exe")), "."])

    def test_the_thread_safe_tree_keeps_what_frankenphp_loads(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            kept = [
                "php8ts.dll",
                "libcrypto-3-x64.dll",
                "brotlidec.dll",
                "license.txt",
                "extras/ssl/openssl.cnf",
            ]
            kept += ["ext/php_curl.dll", "lib/enchant/libenchant2_hunspell.dll"]
            left = ["php.exe", "php-cgi.exe", "php-win.exe", "phpdbg.exe", "deplister.exe", "phar.phar.bat"]
            left += [
                "pharcommand.phar",
                "php8embed.lib",
                "php8apache2_4.dll",
                "php8phpdbg.dll",
                "dev/php8ts.lib",
            ]
            for name in kept + left:
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(name)
            prune_thread_safe_tree(root)
            remaining = sorted(
                str(path.relative_to(root)).replace("\\", "/") for path in root.rglob("*") if path.is_file()
            )
            self.assertEqual(remaining, sorted(kept))
            (root / "php8ts.dll").unlink()
            (root / "dev").mkdir()
            with self.assertRaisesRegex(ValueError, "php8ts.dll"):
                prune_thread_safe_tree(root)

    def test_the_archive_holds_frankenphp_beside_its_php_with_every_license(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            cache = work / "cache"
            cache.mkdir()

            def cached(name, content):
                path = work / name
                path.write_bytes(content)
                checksum = file_digest(path)
                path.rename(cache / f"{checksum}.tar.gz")
                return checksum

            def zipped(files):
                buffer = io.BytesIO()
                with zipfile.ZipFile(buffer, "w") as archive:
                    for name, content in files.items():
                        archive.writestr(name, content)
                return buffer.getvalue()

            def tarred(files):
                buffer = io.BytesIO()
                with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
                    for name, content in files.items():
                        info = tarfile.TarInfo(name)
                        info.size = len(content)
                        archive.addfile(info, io.BytesIO(content))
                return buffer.getvalue()

            php = {
                "php.exe": b"cli",
                "php-cgi.exe": b"cgi",
                "php8ts.dll": b"php",
                "php8embed.lib": static_library(["_tsrm_ls_cache", "php_embed_init"]),
                "brotlidec.dll": b"php brotli",
                "license.txt": b"PHP License",
                "dev/php8ts.lib": b"import",
                "ext/php_curl.dll": b"curl",
            }
            checksums = {
                "php": cached("php", zipped(php)),
                "php-devel": cached(
                    "devel",
                    zipped(
                        {
                            "php-8.4.28-devel-vs17-x64/include/main/php.h": b"",
                            "php-8.4.28-devel-vs17-x64/include/Zend/zend_call_stack.h": b"#include <intrin.h>\n",
                            "php-8.4.28-devel-vs17-x64/include/Zend/zend_portability.h": (
                                b"#elif defined(_MSC_VER) && _MSC_VER >= 1800\n# define ZEND_FASTCALL __vectorcall\n"
                            ),
                        }
                    ),
                ),
                "xdebug": cached("xdebug", b"xdebug ts"),
                "redis": cached("redis", zipped({"php_redis.dll": b"redis ts"})),
                "frankenphp": cached(
                    "frankenphp",
                    tarred(
                        {
                            "frankenphp-1.14.1/LICENSE": b"MIT",
                            "frankenphp-1.14.1/vcpkg.json": json.dumps(
                                {"dependencies": ["brotli", "pthreads"], "builtin-baseline": BASELINE}
                            ).encode(),
                            "frankenphp-1.14.1/caddy/frankenphp/main.go": b"package main",
                            "frankenphp-1.14.1/frankenphp.c": FRANKENPHP_C.encode(),
                        }
                    ),
                ),
                "go": cached("go", zipped({"go/bin/go.exe": b"go"})),
            }
            package = frankenphp_package() | {"packager": php_packager_digest(windows=True)}
            for component in package["components"]:
                if component["name"] in checksums:
                    component["sha256"] = checksums[component["name"]]
            package = planned(package)
            libraries = work / "vcpkg/installed/x64-windows"
            for name, content in {
                "bin/brotlidec.dll": b"vcpkg brotli",
                "bin/brotlienc.dll": b"vcpkg brotli encoder",
                "bin/pthreadVC3.dll": b"pthreads",
                "share/brotli/copyright": b"MIT brotli",
                "share/pthreads/copyright": b"Apache pthreads4w",
            }.items():
                (libraries / name).parent.mkdir(parents=True, exist_ok=True)
                (libraries / name).write_bytes(content)
            built = []

            def go_build(arguments, *, cwd, env, check):
                self.assertTrue(check)
                self.assertEqual(Path(cwd).parts[-2:], ("caddy", "frankenphp"))
                self.assertTrue((Path(env["CGO_LDFLAGS"].split()[2][2:]) / "php8embed.lib").is_file())
                self.assertNotIn("TSRMLS_MAIN_CACHE_DEFINE", Path(cwd, "../../frankenphp.c").read_text())
                Path(arguments[arguments.index("-o") + 1]).write_bytes(b"frankenphp")
                built.append(arguments)

            def licenses(goroot, cache, binary, destination):
                self.assertEqual(Path(binary).read_bytes(), b"frankenphp")
                (destination / "github.com/caddyserver/caddy/v2@v2.11.0").mkdir(parents=True)
                (destination / "SOURCES.txt").write_text("go@go1.27.5\n")

            with (
                patch("runtime_packages.php.visual_studio_llvm", return_value=work / "llvm"),
                patch(
                    "runtime_packages.php.vcpkg_libraries",
                    return_value=(libraries, ["brotli", "pthreads"], work / "pkgconf.exe"),
                ),
                patch("runtime_packages.php.strip_cli_objects"),
                patch("runtime_packages.php.subprocess.run", go_build),
                patch("runtime_packages.php.go_module_licenses", licenses),
                # The fixture's images are not PE files: their imports are not read.
                patch("runtime_packages.php.add_runtime", return_value="14.52") as runtime,
                patch("runtime_packages.php.check_zip") as checked,
                patch.dict(os.environ, {"GITHUB_SHA": "f" * 40}),
            ):
                result = build_windows(package, work / "output", cache, work / "workspace")
            checked.assert_called_once()
            runtime.assert_called_once()
            self.assertEqual((runtime.call_args.args[0], runtime.call_args.args[2]), ("frankenphp", "x86_64"))
            self.assertEqual(checked.call_args.args[0::2], ("frankenphp", ""))
            self.assertEqual(len(built), 1)
            with zipfile.ZipFile(work / "output" / result["filename"]) as archive:
                names = sorted(archive.namelist())
                contents = {name: archive.read(name) for name in names}
            self.assertEqual(
                names,
                [
                    "PROVENANCE.json",
                    "brotlidec.dll",
                    "brotlienc.dll",
                    "ext/php_curl.dll",
                    "ext/php_redis.dll",
                    "ext/php_xdebug.dll",
                    "frankenphp.exe",
                    "license.txt",
                    "license/brotli/copyright",
                    "license/frankenphp/LICENSE",
                    "license/go/SOURCES.txt",
                    "license/pthreads/copyright",
                    "php8ts.dll",
                    "pthreadVC3.dll",
                ],
            )
            # FrankenPHP's Brotli replaces the one PHP ships, as in FrankenPHP's own release.
            self.assertEqual(contents["brotlidec.dll"], b"vcpkg brotli")
            self.assertEqual(contents["ext/php_xdebug.dll"], b"xdebug ts")
            self.assertEqual(contents["ext/php_redis.dll"], b"redis ts")
            provenance = json.loads(contents["PROVENANCE.json"])
            self.assertEqual((provenance["frankenphp"], provenance["visual_c_runtime"]), ("1.14.1", "14.52"))


class WindowsFrankenPHPQualificationTests(unittest.TestCase):
    def test_caddy_keeps_its_files_in_the_scratch_directory_on_windows(self):
        with tempfile.TemporaryDirectory() as temporary:
            scratch = Path(temporary)
            harness = Harness(scratch / "root", scratch, scratch / "evidence", native=False)
            package = frankenphp_package() | {"os": "windows"}
            environment, _ = frankenphp_environment(harness, package)
            self.assertEqual(environment["APPDATA"], str(scratch / "appdata"))
            self.assertIn("extension=redis", (scratch / "frankenphp-ini/php.ini").read_text())
            harness.close()


if __name__ == "__main__":
    unittest.main()
