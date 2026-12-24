"""Redis compiles for Windows with a pinned MSYS2 toolchain, whose runtime its archive carries."""

import importlib.util
import io
import re
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[2] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
from native_packages import msys2, windows_source
from native_packages.common import file_digest, read_json, write_json
from native_packages.copyleft import source_key
from native_packages.planning import archive_name, merge_results
from test_planning import formula

spec = importlib.util.spec_from_file_location("package_services", SCRIPTS / "package-services.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)

RELEASE = "https://download.redis.io/releases/redis-{0}.tar.gz"


def database(packages):
    """A pacman database describing `packages`, a name to (version, dependencies, provisions) mapping."""
    content = io.BytesIO()
    with tarfile.open(fileobj=content, mode="w:gz") as archive:
        for name, (version, depends, provides) in packages.items():
            file = f"{name}-{version}-x86_64.pkg.tar.zst"
            blocks = [
                f"%FILENAME%\n{file}",
                f"%NAME%\n{name}",
                f"%VERSION%\n{version}",
                f"%SHA256SUM%\n{'a' * 64}",
            ]
            for field, values in [("DEPENDS", depends), ("PROVIDES", provides)]:
                if values:
                    blocks.append(f"%{field}%\n" + "\n".join(values))
            description = ("\n\n".join(blocks) + "\n").encode()
            member = tarfile.TarInfo(f"{name}-{version}/desc")
            member.size = len(description)
            archive.addfile(member, io.BytesIO(description))
    return content.getvalue()


class PinTests(unittest.TestCase):
    def test_the_pins_hold_every_tool_and_the_source_of_the_runtime_they_ship(self):
        pins = read_json(msys2.PINS)
        packages = {package["name"]: package for package in pins["packages"]}
        self.assertLessEqual({*msys2.TOOLS, msys2.RUNTIME}, packages.keys())
        for package in pins["packages"]:
            self.assertRegex(package["sha256"], r"^[a-f0-9]{64}$")
            self.assertTrue(package["file"].startswith(f"{package['name']}-{package['version']}-"))
        version = re.escape(packages[msys2.RUNTIME]["version"])
        self.assertRegex(pins["runtime_source"]["file"], rf"^msys2-runtime-{version}\.src\.")

    def test_a_tool_brings_what_it_depends_on_by_name_or_by_provision(self):
        content = database(
            {
                "make": ("4.4", ["sh", "libintl>=0.22"], []),
                "bash": ("5.3", ["msys2-runtime"], ["sh=5.3"]),
                "libintl": ("0.22", [], []),
                "msys2-runtime": ("3.6", [], []),
                "perl": ("5.42", [], []),
            }
        )
        self.assertEqual(
            [package["name"] for package in msys2.resolve(content, ["make"])],
            ["bash", "libintl", "make", "msys2-runtime"],
        )
        with self.assertRaisesRegex(ValueError, "no package named ruby"):
            msys2.resolve(content, ["ruby"])

    def test_the_update_pins_the_source_of_the_runtime_it_takes(self):
        content = database({name: ("1.0-1", ["msys2-runtime"], []) for name in msys2.TOOLS + [msys2.RUNTIME]})
        served = {
            "https://repo.msys2.org/msys/x86_64/msys.db": content,
            "https://repo.msys2.org/msys/sources/msys2-runtime-1.0-1.src.tar.zst": b"source",
        }
        pins = msys2.updated_pins(served.__getitem__)
        self.assertEqual(len(pins["packages"]), len(msys2.TOOLS) + 1)
        self.assertEqual(
            pins["runtime_source"],
            {
                "file": "msys2-runtime-1.0-1.src.tar.zst",
                "sha256": "41cf6794ba4200b839c53531555f0f3998df4cbb01a4d5cb0b94e3ca5e23947d",
            },
        )


class RedisPlanTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def plan(self, arch):
        document = formula("redis", "8.12.2")
        document["urls"] = {"stable": {"url": RELEASE.format("8.12.2"), "checksum": "c" * 64}}
        write_json(self.directory / "api/redis.json", document)
        options = {
            "--output": self.directory / "plan.json",
            "--metadata": self.directory / "metadata",
            "--api-directory": self.directory / "api",
            "--services": "redis",
            "--os": "windows",
            "--arch": arch,
        }
        arguments = cli.parser().parse_args(
            ["plan", *(str(item) for pair in options.items() for item in pair)]
        )
        with redirect_stdout(io.StringIO()):
            cli.plan(arguments, pins={}, digest_of=self.fail)
        [package] = read_json(self.directory / "plan.json")["packages"]
        return package

    def test_redis_compiles_from_its_release_and_mirrors_the_source_of_the_runtime(self):
        package = self.plan("x86_64")
        self.assertEqual((package["engine"], package["runner"]), ("source", "windows-2025"))
        self.assertEqual(package["source"], {"url": RELEASE.format("8.12.2"), "sha256": "c" * 64})
        self.assertNotIn("emulated", package)
        pins = read_json(msys2.PINS)
        self.assertEqual(
            [source_key(entry) for entry in package["corresponding_sources"]],
            [
                f"sources/{pins['runtime_source']['sha256']}/{pins['runtime_source']['file']}",
                f"sources/{'c' * 64}/redis-8.12.2.tar.gz",
            ],
        )

    def test_another_toolchain_is_another_package(self):
        before = self.plan("x86_64")["deps"]
        pins = read_json(msys2.PINS)
        pins["packages"][0]["sha256"] = "0" * 64
        write_json(self.directory / "msys2.json", pins)
        with mock.patch.object(msys2, "PINS", self.directory / "msys2.json"):
            self.assertNotEqual(self.plan("x86_64")["deps"], before)

    def test_windows_arm64_serves_an_x64_build_marked_as_emulated(self):
        package = self.plan("arm64")
        self.assertEqual((package["engine"], package["runner"]), ("source", "windows-2025"))
        receipt = package | {"sha256": "a" * 64, "verified_sha256": "a" * 64}
        receipt["filename"] = archive_name(package, receipt["sha256"])
        entry = merge_results({}, [receipt], [package])["windows-arm64"]["redis"]["8"]
        self.assertTrue(entry["emulated"])


class FakeToolchain:
    """Stands for the unpacked packages: `make` leaves the programs it is asked for."""

    failing = None

    def __init__(self, root, downloader):
        self.root, self.calls = Path(root), []
        FakeToolchain.last = self
        for path in [msys2.RUNTIME_LIBRARY, msys2.RUNTIME_LICENSE, "usr/bin/procps.exe"]:
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(path)

    def run(self, arguments, environment, *, cwd):
        self.calls.append(arguments[0])
        if arguments[0] == "make":
            for program in windows_source.REDIS_PROGRAMS:
                (cwd / f"src/{program}.exe").write_text(program)
        if arguments[0] == "sh":
            (cwd / "tests/tmp/server.1").mkdir(parents=True)
            (cwd / "tests/tmp/server.1/stdout").write_text("log of the server")
        if arguments[0] == self.failing:
            raise RuntimeError(f"{arguments[0]} failed")


class RedisBuildTests(unittest.TestCase):
    expiry_tests = "test one {\n        after 3000\n}\ntest two {\n        after 3000\n}\n"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        release = self.directory / "release.tar.gz"
        with tarfile.open(release, "w:gz") as archive:
            linenoise = (
                "/* linenoise.c\n * ---\n *\n * Copyright (c) Someone\n *\n * Terms.\n *\n * ---\n */\n"
            )
            files = dict.fromkeys(windows_source.REDIS_NOTICES.values(), "notice")
            files |= {
                "src/server.c": "int main;",
                "deps/linenoise/linenoise.c": linenoise,
                windows_source.REDIS_EXPIRY_TESTS: self.expiry_tests,
            }
            for name, content in files.items():
                member = tarfile.TarInfo(f"redis-8.12.2/{name}")
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content.encode()))
        checksum = file_digest(release)
        cache = self.directory / "cache"
        cache.mkdir()
        release.rename(cache / f"{checksum}.tar.gz")
        self.package = {
            "version": "8.12.2",
            "source": {"url": RELEASE.format("8.12.2"), "sha256": checksum},
        }

    def build(self, failing=None):
        work = self.directory / "work"
        work.mkdir()
        with (
            mock.patch.object(msys2, "Toolchain", FakeToolchain),
            mock.patch.object(FakeToolchain, "failing", failing),
        ):
            return windows_source.build_redis(self.package, work, self.directory / "cache")

    def test_the_archive_holds_the_programs_the_application_runs_their_runtime_and_the_notices(self):
        root, _ = self.build()
        self.assertEqual(FakeToolchain.last.calls, ["make", "sh", "strip"])
        self.assertEqual(
            sorted(path.name for path in root.iterdir()),
            ["licenses", "msys-2.0.dll", "redis-cli.exe", "redis-server.exe"],
        )
        self.assertEqual(
            {path.name for path in (root / "licenses").iterdir()},
            {*windows_source.REDIS_NOTICES, "linenoise.txt", "msys2-runtime.txt"},
        )
        self.assertEqual((root / "licenses/linenoise.txt").read_text(), "Copyright (c) Someone\n\nTerms.\n\n")

    def test_the_suite_waits_long_enough_for_an_expiry(self):
        self.build()
        [suite] = self.directory.glob(f"work/source/**/{windows_source.REDIS_EXPIRY_TESTS}")
        self.assertEqual(suite.read_text(), self.expiry_tests.replace("3000", "3500"))
        with self.assertRaisesRegex(ValueError, "changed"):
            windows_source.widen_expiry_wait(suite.parents[3])

    def test_a_failed_test_suite_fails_the_build_and_leaves_the_logs_of_its_servers(self):
        with self.assertRaisesRegex(RuntimeError, "sh failed"):
            self.build(failing="sh")
        self.assertEqual((self.directory / "work/logs/server.1/stdout").read_text(), "log of the server")


if __name__ == "__main__":
    unittest.main()
