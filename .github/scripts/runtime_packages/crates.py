"""Notices of the crates a Rust runtime links, read from the exact source tree it is built from.

Neither vp nor Garage embeds `cargo auditable` data, so the crate set cannot be read from
the binary. cargo-about resolves it from the source tree and its Cargo.lock instead, for
the package, features and target triple of the published binary, and every crate it
reports must be one that lock pins.
"""

import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import textwrap
import tomllib
from pathlib import Path

from native_packages.copyleft import copyleft, source

CONFIG = Path(__file__).resolve().parents[2] / "config/crate-notices.toml"

TRIPLES = {
    ("darwin", "arm64"): "aarch64-apple-darwin",
    ("linux", "arm64"): "aarch64-unknown-linux-gnu",
    ("linux", "x86_64"): "x86_64-unknown-linux-gnu",
    ("windows", "arm64"): "aarch64-pc-windows-msvc",
    ("windows", "x86_64"): "x86_64-pc-windows-msvc",
}

NOTICE = "THIRD_PARTY.md"


def locked_packages(lock):
    """The name, version and source of every package a Cargo.lock pins."""
    return {
        (row["name"], row["version"], row.get("source")) for row in tomllib.loads(lock).get("package", [])
    }


def toolchain(tree):
    """The channel a tree pins through rust-toolchain.toml or rust-toolchain, or None."""
    for name in ["rust-toolchain.toml", "rust-toolchain"]:
        path = tree / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        if name == "rust-toolchain" and "[toolchain]" not in text:
            channel = text.strip()
        else:
            channel = tomllib.loads(text).get("toolchain", {}).get("channel")
        if not isinstance(channel, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", channel):
            raise ValueError(f"Unreadable toolchain channel in {name}")
        return channel
    return None


def narrow_members(manifest, members):
    """Rewrites the workspace members of `manifest` to `members`.

    A workspace can list members the published binary never links, which need sources
    its release build checks out separately. Cargo keeps every version the lock pins
    for the crates that remain, and the lock check after resolution proves it.
    """
    text = manifest.read_text(encoding="utf-8")
    pattern = re.compile(r"^members\s*=\s*\[[^\]]*\]", re.MULTILINE)
    if len(pattern.findall(text)) != 1:
        raise ValueError(f"No single workspace member list in {manifest}")
    manifest.write_text(pattern.sub("members = " + json.dumps(members), text), encoding="utf-8")


def configuration(accepted):
    """The cargo-about configuration with `accepted` licenses added to the shared list."""
    text = CONFIG.read_text(encoding="utf-8")
    shared = tomllib.loads(text)["accepted"]
    merged = [*shared, *[name for name in accepted if name not in shared]]
    pattern = re.compile(r"^accepted\s*=\s*\[[^\]]*\]", re.MULTILINE)
    if len(pattern.findall(text)) != 1:
        raise ValueError("The crate notice configuration must hold one accepted list")
    return pattern.sub("accepted = " + json.dumps(merged), text)


CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"


def cargo_lock(archive):
    """The Cargo.lock at the root of a source archive."""
    with tarfile.open(archive) as compressed:
        members = [
            member for member in compressed.getmembers() if Path(member.name).parts[1:] == ("Cargo.lock",)
        ]
        if len(members) != 1 or not members[0].isfile():
            raise ValueError("The crate source archive has no single Cargo.lock at its root")
        return compressed.extractfile(members[0]).read().decode()


def mirrored_crates(crates, cache):
    """The crates.io archive of each copyleft crate a Rust runtime names, at the version its Cargo.lock pins.

    The crates of the tree itself are inside its own source archive; a crate from
    crates.io is not, and its archive is checked against the checksum the lock records.
    """
    names = crates.get("mirrored", [])
    if not names:
        return []
    packages = tomllib.loads(cargo_lock(cache.content(crates))).get("package", [])
    sources = []
    for name in names:
        pinned = [row for row in packages if row["name"] == name and row.get("source") == CRATES_IO]
        if len(pinned) != 1 or not re.fullmatch(r"[a-f0-9]{64}", pinned[0].get("checksum", "")):
            raise ValueError(f"Cargo.lock pins no single {name} from crates.io with a checksum")
        version = pinned[0]["version"]
        url = f"https://static.crates.io/crates/{name}/{name}-{version}.crate"
        planned = cache.source(url, expected=pinned[0]["checksum"])
        sources.append(source(name, url, planned["sha256"]) | {"version": version})
    return sources


def unmirrored_copyleft(report, mirrored):
    """The crates.io crates of a cargo-about report under a copyleft license whose source the plan does not mirror."""
    missing = set()
    for license in report["licenses"]:
        if "id" not in license:
            raise ValueError(f"cargo-about names no SPDX id for {license.get('name')}")
        if not copyleft(license["id"], license["id"]):
            continue
        for row in license["used_by"]:
            crate = row["crate"]
            if crate.get("source") is not None and crate["name"] not in mirrored:
                missing.add(f"{crate['name']} {crate['version']}")
    return sorted(missing)


def checked(report, lock, tree):
    """The crates of a cargo-about report, each proven to be one the lock pins.

    A crate without a source is a path crate, which must live inside the tree.
    """
    crates = []
    for row in report["crates"]:
        package = row["package"]
        name, version, source = package["name"], package["version"], package.get("source")
        if source is None:
            manifest = Path(package["manifest_path"]).resolve()
            if not manifest.is_relative_to(tree.resolve()):
                raise ValueError(f"Path crate {name} lies outside the source tree")
        elif (name, version, source) not in lock:
            raise ValueError(f"{name} {version} from {source} is not pinned by Cargo.lock")
        crates.append((name, version))
    if not crates:
        raise ValueError("cargo-about reported no crate")
    return sorted(crates)


def render(report, title, target):
    """The Markdown notice of a cargo-about report: each license text with the crates under it."""
    introduction = (
        f"The {target} build of {title} links the Rust crates below. This file is generated by "
        "cargo-about from the Cargo.lock of the source it is built from. Every section reproduces "
        "one license text and lists the crates distributed under it."
    )
    lines = [
        f"# Rust crates in {title}",
        "",
        textwrap.fill(introduction, 88),
        "",
        "## Overview",
        "",
    ]
    lines += [f"- {row['name']}: {row['count']}" for row in report["overview"]]
    for license in report["licenses"]:
        lines += ["", f"## {license['name']}", "", "Used by:", ""]
        for row in license["used_by"]:
            crate = row["crate"]
            repository = f", {crate['repository']}" if crate.get("repository") else ""
            lines.append(f"- {crate['name']} {crate['version']}{repository}")
        lines += ["", "````text", license["text"].rstrip("\n"), "````"]
    return "\n".join(lines) + "\n"


def extract(source, destination):
    with tarfile.open(source) as archive:
        archive.extractall(destination, filter="data")
    roots = list(destination.iterdir())
    if len(roots) != 1 or not roots[0].is_dir():
        raise ValueError("Crate source archive has an unexpected root")
    return roots[0]


def generate(source, crates, os_name, arch, title, destination):
    """Writes the crate notice of one target of a Rust runtime to `destination`.

    `source` is the planned source archive and `crates` the plan's settings: the
    manifest of the binary's package, the workspace members to keep, and the licenses
    accepted beyond the shared list.
    """
    cargo_about = shutil.which("cargo-about")
    if cargo_about is None:
        raise RuntimeError("cargo-about is required to write the crate notices")
    target = TRIPLES[(os_name, arch)]
    with tempfile.TemporaryDirectory() as temporary:
        temporary = Path(temporary)
        tree = extract(source, temporary / "source")
        lock = locked_packages((tree / "Cargo.lock").read_text(encoding="utf-8"))
        if crates.get("members"):
            narrow_members(tree / "Cargo.toml", crates["members"])
        config = temporary / "about.toml"
        config.write_text(configuration(crates.get("licenses", [])), encoding="utf-8")
        report = temporary / "report.json"
        environment = dict(os.environ)
        if channel := toolchain(tree):
            subprocess.run(["rustup", "toolchain", "install", channel, "--profile", "minimal"], check=True)
            environment["RUSTUP_TOOLCHAIN"] = channel
        command = [
            cargo_about,
            "about",
            "generate",
            "--manifest-path",
            tree / crates["manifest"],
            "--config",
            config,
            "--target",
            target,
            "--fail",
            "--format",
            "json",
            "--output-file",
            report,
        ]
        # A narrowed workspace drops lock entries, which --locked would refuse; the
        # check below holds every reported crate to the original lock instead.
        if not crates.get("members"):
            command.append("--locked")
        # cargo reads the tree's own configuration, the unstable flags its release
        # build relies on included, as it does in that build.
        subprocess.run(command, cwd=tree, env=environment, check=True)
        document = json.loads(report.read_text(encoding="utf-8"))
        checked(document, lock, tree)
        if missing := unmirrored_copyleft(document, crates.get("mirrored", [])):
            raise ValueError(f"Copyleft crates without a mirrored source: {', '.join(missing)}")
        destination.write_text(render(document, title, target), encoding="utf-8")
