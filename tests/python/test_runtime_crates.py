"""A Rust runtime carries the notice of the crates it links, read from the source it is built from."""

import hashlib
import io
import json
import sys
import tarfile
import tempfile
import tomllib
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github/scripts"))
from native_packages.common import digest, read_json
from runtime_packages import crates
from runtime_packages.build import assemble_runtime
from runtime_packages.planning import crate_source, packager_digest
from runtime_packages.sources import SourceCache

CONFIG = Path(__file__).resolve().parents[2] / ".github/config/runtimes.json"
REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"

LOCK = f"""version = 4

[[package]]
name = "serde"
version = "1.0.228"
source = "{REGISTRY}"

[[package]]
name = "vp_global_cli"
version = "1.10.0"
"""

WORKSPACE = """[workspace]
resolver = "3"
members = ["bench", "crates/*", "packages/cli/binding"]
exclude = ["oxc-node"]
"""


def report(tree, rows=None, text="Permission is hereby granted\n"):
    """A cargo-about JSON report naming `rows`, or serde and the tree's own crate, under `text`."""
    rows = rows or [
        {"name": "serde", "version": "1.0.228", "source": REGISTRY},
        {"name": "vp_global_cli", "version": "1.10.0", "source": None},
    ]
    packages = [
        {
            **row,
            "manifest_path": str(Path(tree) / "crates" / row["name"] / "Cargo.toml"),
            "repository": "https://example.test/repository",
        }
        for row in rows
    ]
    return {
        "overview": [{"name": "MIT License", "count": len(packages)}],
        "licenses": [
            {
                "name": "MIT License",
                "id": "MIT",
                "text": text,
                "used_by": [{"crate": package} for package in packages],
            }
        ],
        "crates": [{"package": package} for package in packages],
    }


def source_archive(files):
    """A source tarball holding `files` below one root directory, as GitHub and Homebrew serve it."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in files.items():
            info = tarfile.TarInfo(f"vite-plus-1.10.0/{name}")
            data = content.encode()
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class LockTests(unittest.TestCase):
    def test_every_crate_the_report_names_is_one_the_lock_pins(self):
        with tempfile.TemporaryDirectory() as tree:
            self.assertEqual(
                crates.checked(report(tree), crates.locked_packages(LOCK), Path(tree)),
                [("serde", "1.0.228"), ("vp_global_cli", "1.10.0")],
            )

    def test_another_version_another_source_or_a_path_outside_the_tree_is_refused(self):
        lock = crates.locked_packages(LOCK)
        with tempfile.TemporaryDirectory() as tree, tempfile.TemporaryDirectory() as elsewhere:
            outside = report(elsewhere, [{"name": "vp_global_cli", "version": "1.10.0", "source": None}])
            for document in [
                report(tree, [{"name": "serde", "version": "1.0.229", "source": REGISTRY}]),
                report(tree, [{"name": "serde", "version": "1.0.228", "source": "git+https://example.test"}]),
                outside,
                {"crates": []},
            ]:
                with self.subTest(document=document["crates"]), self.assertRaises(ValueError):
                    crates.checked(document, lock, Path(tree))


class WorkspaceTests(unittest.TestCase):
    def test_the_members_become_those_the_binary_links(self):
        with tempfile.TemporaryDirectory() as temporary:
            manifest = Path(temporary) / "Cargo.toml"
            manifest.write_text(WORKSPACE)
            crates.narrow_members(manifest, ["crates/*"])
            workspace = tomllib.loads(manifest.read_text())["workspace"]
            self.assertEqual(workspace["members"], ["crates/*"])
            self.assertEqual(workspace["exclude"], ["oxc-node"])

    def test_a_manifest_without_one_member_list_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            manifest = Path(temporary) / "Cargo.toml"
            manifest.write_text('[package]\nname = "garage"\n')
            with self.assertRaises(ValueError):
                crates.narrow_members(manifest, ["crates/*"])

    def test_the_toolchain_is_the_channel_the_tree_pins(self):
        with tempfile.TemporaryDirectory() as temporary:
            tree = Path(temporary)
            self.assertIsNone(crates.toolchain(tree))
            (tree / "rust-toolchain").write_text("1.92.0\n")
            self.assertEqual(crates.toolchain(tree), "1.92.0")
            (tree / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "nightly-2026-08-02"\n')
            self.assertEqual(crates.toolchain(tree), "nightly-2026-08-02")
            (tree / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "nightly; rm -rf /"\n')
            with self.assertRaises(ValueError):
                crates.toolchain(tree)


class ConfigurationTests(unittest.TestCase):
    def test_a_tool_adds_its_own_licenses_to_the_shared_list(self):
        shared = tomllib.loads(crates.CONFIG.read_text())
        merged = tomllib.loads(crates.configuration(["AGPL-3.0", "MIT"]))
        self.assertEqual(merged["accepted"], [*shared["accepted"], "AGPL-3.0"])
        self.assertEqual(merged["kuska-handshake"], shared["kuska-handshake"])
        self.assertTrue(merged["ignore-build-dependencies"] and merged["ignore-dev-dependencies"])

    def test_no_copyleft_license_is_shared_by_every_tool(self):
        accepted = tomllib.loads(crates.CONFIG.read_text())["accepted"]
        self.assertFalse([name for name in accepted if "GPL" in name])

    def test_only_garage_accepts_the_agpl_of_its_own_crates(self):
        settings = read_json(CONFIG)["crates"]
        self.assertEqual(set(settings), {"vp", "garage"})
        self.assertNotIn("licenses", settings["vp"])
        self.assertEqual(settings["garage"]["licenses"], ["AGPL-3.0", "AGPL-3.0-only"])


class RenderTests(unittest.TestCase):
    def test_each_license_text_follows_the_crates_under_it(self):
        text = crates.render(report("/tree"), "vp 1.10.0", "x86_64-pc-windows-msvc")
        self.assertTrue(text.startswith("# Rust crates in vp 1.10.0\n"))
        self.assertIn("x86_64-pc-windows-msvc build of vp 1.10.0", text)
        self.assertIn("- MIT License: 2\n", text)
        self.assertIn(
            "## MIT License\n\nUsed by:\n\n- serde 1.0.228, https://example.test/repository\n", text
        )
        self.assertIn("````text\nPermission is hereby granted\n````\n", text)


class GenerateTests(unittest.TestCase):
    def generate(self, settings, files, os_name="windows", arch="x86_64", **reported):
        """Runs `generate` against a fake cargo-about, returning its commands and the notice."""
        calls = []

        def run(command, *, check, cwd=None, env=None):
            command = list(map(str, command))
            calls.append({"command": command, "cwd": cwd, "env": env})
            if command[0] == "cargo-about":
                tree = Path(cwd)
                calls[-1]["manifest"] = (tree / "Cargo.toml").read_text(encoding="utf-8")
                output = Path(command[command.index("--output-file") + 1])
                # cargo-about writes its report without escaping it to ASCII.
                document = json.dumps(report(tree, **reported), ensure_ascii=False)
                output.write_text(document, encoding="utf-8")
                config = Path(command[command.index("--config") + 1])
                calls[-1]["config"] = tomllib.loads(config.read_text(encoding="utf-8"))

        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.tar.gz"
            source.write_bytes(source_archive(files))
            notice = Path(temporary) / "THIRD_PARTY.md"
            with (
                patch("runtime_packages.crates.shutil.which", return_value="cargo-about"),
                patch("runtime_packages.crates.subprocess.run", side_effect=run),
            ):
                crates.generate(source, settings, os_name, arch, "vp 1.10.0", notice)
            return calls, notice.read_text(encoding="utf-8")

    def test_vp_is_resolved_with_its_pinned_nightly_and_the_members_it_links(self):
        calls, notice = self.generate(
            {"manifest": "crates/vp_global_cli/Cargo.toml", "members": ["crates/*"]},
            {
                "Cargo.toml": WORKSPACE,
                "Cargo.lock": LOCK,
                "rust-toolchain.toml": '[toolchain]\nchannel = "nightly-2026-08-02"\n',
            },
        )
        install, about = calls
        self.assertEqual(
            install["command"],
            ["rustup", "toolchain", "install", "nightly-2026-08-02", "--profile", "minimal"],
        )
        self.assertEqual(about["env"]["RUSTUP_TOOLCHAIN"], "nightly-2026-08-02")
        self.assertEqual(Path(about["cwd"]).name, "vite-plus-1.10.0")
        self.assertIn('members = ["crates/*"]', about["manifest"])
        command = about["command"]
        self.assertEqual(command[command.index("--target") + 1], "x86_64-pc-windows-msvc")
        self.assertTrue(
            command[command.index("--manifest-path") + 1].endswith("crates/vp_global_cli/Cargo.toml")
        )
        self.assertIn("--fail", command)
        self.assertNotIn("--locked", command)
        self.assertIn("- serde 1.0.228", notice)

    def test_a_runner_whose_code_page_is_not_utf_8_keeps_every_character(self):
        text = "Copyright Łukasz \u201cana\u201d 日本"
        workspace = f"# {text}\n{WORKSPACE}"
        with patch("io.text_encoding", side_effect=lambda encoding, stacklevel=2: encoding or "cp1252"):
            calls, notice = self.generate(
                {"manifest": "crates/vp_global_cli/Cargo.toml", "members": ["crates/*"]},
                {
                    "Cargo.toml": workspace,
                    "Cargo.lock": f"# {text}\n{LOCK}",
                    "rust-toolchain.toml": f'# {text}\n[toolchain]\nchannel = "nightly-2026-08-02"\n',
                },
                text=f"{text}\n",
            )
            self.assertIn(text, calls[1]["manifest"])
            self.assertIn(f"````text\n{text}\n````\n", notice)

    def test_garage_is_resolved_locked_under_the_licenses_it_adds(self):
        calls, _ = self.generate(
            {"manifest": "src/garage/Cargo.toml", "licenses": ["AGPL-3.0"]},
            {"Cargo.toml": WORKSPACE, "Cargo.lock": LOCK},
            "linux",
            "arm64",
        )
        (about,) = calls
        self.assertNotIn("RUSTUP_TOOLCHAIN", about["env"] or {})
        self.assertIn("--locked", about["command"])
        self.assertEqual(about["manifest"], WORKSPACE)
        self.assertIn("aarch64-unknown-linux-gnu", about["command"])
        self.assertIn("AGPL-3.0", about["config"]["accepted"])

    def test_a_missing_cargo_about_is_reported(self):
        with (
            tempfile.TemporaryDirectory() as temporary,
            patch("runtime_packages.crates.shutil.which", return_value=None),
            self.assertRaisesRegex(RuntimeError, "cargo-about"),
        ):
            crates.generate(
                Path(temporary) / "source", {}, "linux", "x86_64", "vp", Path(temporary) / "notice"
            )


class CopyleftCrateTests(unittest.TestCase):
    def agpl_report(self, tree, rows):
        document = report(tree, rows)
        document["licenses"].append(
            {
                "name": "GNU Affero General Public License v3.0 only",
                "id": "AGPL-3.0-only",
                "text": "GNU AFFERO GENERAL PUBLIC LICENSE\n",
                "used_by": [{"crate": row} for row in rows],
            }
        )
        return document

    def test_a_copyleft_crate_from_crates_io_needs_its_source_mirrored(self):
        rows = [
            {"name": "kuska-handshake", "version": "0.2.0", "source": REGISTRY},
            {"name": "garage_util", "version": "2.6.0", "source": None},
        ]
        document = self.agpl_report("/tree", rows)
        self.assertEqual(crates.unmirrored_copyleft(document, []), ["kuska-handshake 0.2.0"])
        self.assertEqual(crates.unmirrored_copyleft(document, ["kuska-handshake"]), [])
        self.assertEqual(crates.unmirrored_copyleft(report("/tree"), []), [])
        del document["licenses"][0]["id"]
        with self.assertRaisesRegex(ValueError, "no SPDX id for MIT License"):
            crates.unmirrored_copyleft(document, ["kuska-handshake"])

    def test_the_build_refuses_a_copyleft_crate_the_plan_does_not_mirror(self):
        rows = [{"name": "serde", "version": "1.0.228", "source": REGISTRY}]

        def run(command, *, check, cwd=None, env=None):
            command = list(map(str, command))
            output = Path(command[command.index("--output-file") + 1])
            output.write_text(json.dumps(self.agpl_report(cwd, rows)))

        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.tar.gz"
            source.write_bytes(source_archive({"Cargo.toml": WORKSPACE, "Cargo.lock": LOCK}))
            with (
                patch("runtime_packages.crates.shutil.which", return_value="cargo-about"),
                patch("runtime_packages.crates.subprocess.run", side_effect=run),
                self.assertRaisesRegex(
                    ValueError, "Copyleft crates without a mirrored source: serde 1.0.228"
                ),
            ):
                crates.generate(
                    source,
                    {"manifest": "src/garage/Cargo.toml"},
                    "linux",
                    "x86_64",
                    "garage",
                    Path(temporary) / "n",
                )

    def test_the_plan_mirrors_each_named_crate_at_the_version_and_checksum_of_the_lock(self):
        crate = b"kuska-handshake crate"
        checksum = hashlib.sha256(crate).hexdigest()
        lock = f"""version = 4

[[package]]
name = "kuska-handshake"
version = "0.2.0"
source = "{REGISTRY}"
checksum = "{checksum}"
"""
        with tempfile.TemporaryDirectory() as temporary:
            cache = SourceCache(temporary)
            tree = cache.directory / f"{'a' * 64}.tar.gz"
            tree.write_bytes(source_archive({"Cargo.lock": lock}))
            requested = []

            def source(url, *, expected=None):
                requested.append((url, expected))
                return {"url": url, "sha256": checksum}

            cache.source = source
            settings = {"mirrored": ["kuska-handshake"], "url": "tree", "sha256": "a" * 64}
            [mirrored] = crates.mirrored_crates(settings, cache)
            url = "https://static.crates.io/crates/kuska-handshake/kuska-handshake-0.2.0.crate"
            self.assertEqual(requested, [(url, checksum)])
            self.assertEqual(
                mirrored,
                {
                    "name": "kuska-handshake",
                    "file": "kuska-handshake-0.2.0.crate",
                    "upstream": url,
                    "sha256": checksum,
                    "version": "0.2.0",
                },
            )
            self.assertEqual(crates.mirrored_crates({"url": "tree", "sha256": "a" * 64}, cache), [])
            with self.assertRaisesRegex(ValueError, "no single serde from crates.io"):
                crates.mirrored_crates(settings | {"mirrored": ["serde"]}, cache)

    def test_garage_mirrors_the_agpl_crate_it_links_from_crates_io(self):
        self.assertEqual(read_json(CONFIG)["crates"]["garage"]["mirrored"], ["kuska-handshake"])
        self.assertNotIn("mirrored", read_json(CONFIG)["crates"]["vp"])


class PlanTests(unittest.TestCase):
    def cache(self, temporary):
        cache = SourceCache(temporary)

        def source(url, *, expected=None):
            checksum = hashlib.sha256(url.encode()).hexdigest()
            if expected is not None and expected != checksum:
                raise ValueError("Upstream checksum mismatch")
            return {"url": url, "sha256": checksum}

        cache.source = source
        return cache

    def test_vp_is_read_from_the_tree_of_its_release_tag(self):
        with tempfile.TemporaryDirectory() as temporary:
            settings = read_json(CONFIG)["crates"]["vp"]
            source = crate_source("vp", settings, self.cache(temporary), version="1.10.0")
        url = "https://github.com/voidzero-dev/vite-plus/archive/refs/tags/v1.10.0.tar.gz"
        self.assertEqual(source, {**settings, "url": url, "sha256": hashlib.sha256(url.encode()).hexdigest()})

    def test_garage_is_read_from_the_source_its_formula_builds_under_the_declared_checksum(self):
        url = "https://git.deuxfleurs.fr/Deuxfleurs/garage/archive/v2.6.0.tar.gz"
        formula = {"urls": {"stable": {"url": url, "checksum": hashlib.sha256(url.encode()).hexdigest()}}}
        settings = read_json(CONFIG)["crates"]["garage"]
        with tempfile.TemporaryDirectory() as temporary:
            source = crate_source("garage", settings, self.cache(temporary), formula=formula)
            self.assertEqual(source["url"], url)
            self.assertEqual(source["manifest"], "src/garage/Cargo.toml")
            for checksum in [None, "c" * 64]:
                broken = {"urls": {"stable": {"url": url, "checksum": checksum}}}
                with self.subTest(checksum=checksum), self.assertRaises(ValueError):
                    crate_source("garage", settings, self.cache(temporary), formula=broken)

    def test_the_cache_keeps_the_crate_source_of_a_planned_package(self):
        with tempfile.TemporaryDirectory() as temporary:
            cache = SourceCache(temporary)
            url = "https://example.test/garage.tar.gz"
            kept = [f"{digest(url)}.json", f"{'a' * 64}.tar.gz"]
            for name in [*kept, f"{'b' * 64}.tar.gz"]:
                (Path(temporary) / name).write_text("{}")
            cache.prune([{"components": [], "crates": {"url": url, "sha256": "a" * 64}}])
            self.assertEqual(sorted(path.name for path in Path(temporary).iterdir()), sorted(kept))


class BuildTests(unittest.TestCase):
    def test_a_rust_runtime_gets_its_notice_beside_its_license(self):
        crate_settings = {"manifest": "src/garage/Cargo.toml", "url": "source", "sha256": "c" * 64}
        package = {
            "service": "garage",
            "version": "2.6.0",
            "engine": "homebrew",
            "os": "linux",
            "arch": "arm64",
            "packager": packager_digest(),
            "components": [],
            "crates": crate_settings,
        }
        with tempfile.TemporaryDirectory() as temporary, chdir(temporary):
            cache = Path(".cache")

            def assemble(package, root, cache, **_):
                (root / "bin").mkdir(parents=True)

            with (
                patch("runtime_packages.build.assemble", side_effect=assemble),
                patch("runtime_packages.build.Downloader.fetch", return_value=Path("source.tar.gz")) as fetch,
                patch("runtime_packages.build.generate") as generate,
            ):
                assemble_runtime(package, Path("result"), cache)
            fetch.assert_called_once_with("source", "c" * 64)
            generate.assert_called_once_with(
                Path("source.tar.gz"),
                crate_settings,
                "linux",
                "arm64",
                "garage 2.6.0",
                Path("result/THIRD_PARTY.md"),
            )

    def test_a_runtime_without_crates_gets_no_notice(self):
        with patch("runtime_packages.build.generate") as generate:
            from runtime_packages.build import crate_notice

            crate_notice({"service": "composer"}, Path("result"), Path(".cache"))
        generate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
