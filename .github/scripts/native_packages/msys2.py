"""The MSYS2 toolchain that compiles for Windows a service written for POSIX alone.

Redis calls fork to save its data set, which Windows does not offer: Cygwin's
runtime does, and MSYS2 distributes it with a GCC that targets it. A program
compiled so loads `msys-2.0.dll`, which its archive carries beside it.

Every package is pinned by version and SHA-256 in msys2.json, with the source
of the runtime, the one file of the toolchain an archive ships. They are
unpacked into a directory of their own: the MSYS2 of the runner image, whose
versions move with it, takes no part in the build.
"""

import hashlib
import io
import os
import re
import subprocess
import tarfile
from pathlib import Path

from .common import read_json
from .copyleft import source

REPOSITORY = "https://repo.msys2.org/msys"
PINS = Path(__file__).resolve().parents[2] / "config/msys2.json"

# What Redis's Makefile and its test suite run; `resolve` adds what these need.
TOOLS = [
    "bash",
    "coreutils",
    "filesystem",
    "findutils",
    "gawk",
    "gcc",
    "grep",
    "make",
    "procps-ng",
    "sed",
    "tcl",
    "which",
]
RUNTIME = "msys2-runtime"
RUNTIME_LIBRARY = "usr/bin/msys-2.0.dll"
RUNTIME_LICENSE = "usr/share/doc/Cygwin/CYGWIN_LICENSE"


def package_url(package):
    return f"{REPOSITORY}/x86_64/{package['file']}"


def runtime_source(pins):
    """The corresponding source of the runtime, which is under the LGPL."""
    entry = pins["runtime_source"]
    return source(RUNTIME, f"{REPOSITORY}/sources/{entry['file']}", entry["sha256"])


def components(pins):
    """The packages of the toolchain, which the fingerprint of an archive covers."""
    return [
        {
            "name": package["name"],
            "version": package["version"],
            "sha256": package["sha256"],
            "role": "library" if package["name"] == RUNTIME else "tool",
        }
        for package in pins["packages"]
    ]


def read_database(content):
    """The packages a pacman database describes, by name, and the package that provides each other name."""
    packages, provided = {}, {}
    with tarfile.open(fileobj=io.BytesIO(content)) as database:
        for member in database:
            if not member.name.endswith("/desc"):
                continue
            blocks = database.extractfile(member).read().decode().strip().split("\n\n")
            fields = {rows[0].strip("%"): rows[1:] for rows in (block.split("\n") for block in blocks)}
            [name] = fields["NAME"]
            packages[name] = fields
            for provision in fields.get("PROVIDES", []):
                provided.setdefault(_name(provision), name)
    return packages, provided


def _name(dependency):
    """The package name of a dependency, without the version it asks for."""
    return re.split(r"[<>=]", dependency)[0]


def resolve(database, tools=TOOLS):
    """The pins of `tools` and of all they depend on, from a pacman database."""
    packages, provided = read_database(database)
    pending, closure = list(tools), {}
    while pending:
        wanted = _name(pending.pop())
        name = wanted if wanted in packages else provided.get(wanted)
        if name is None:
            raise ValueError(f"MSYS2 has no package named {wanted}")
        if name not in closure:
            fields = packages[name]
            closure[name] = {
                "name": name,
                "version": fields["VERSION"][0],
                "file": fields["FILENAME"][0],
                "sha256": fields["SHA256SUM"][0],
            }
            pending += fields.get("DEPENDS", [])
    return [closure[name] for name in sorted(closure)]


def updated_pins(fetch):
    """The pins of the toolchain MSYS2 serves today; `fetch` returns the content of a URL."""
    packages = resolve(fetch(f"{REPOSITORY}/x86_64/msys.db"))
    [runtime] = [package for package in packages if package["name"] == RUNTIME]
    file = f"{RUNTIME}-{runtime['version']}.src.tar.zst"
    return {
        "packages": packages,
        "runtime_source": {
            "file": file,
            "sha256": hashlib.sha256(fetch(f"{REPOSITORY}/sources/{file}")).hexdigest(),
        },
    }


class Toolchain:
    """The pinned packages, unpacked below `root`."""

    def __init__(self, root, downloader, pins=None):
        self.root = Path(root)
        for package in (pins or read_json(PINS))["packages"]:
            archive = downloader.fetch(package_url(package), package["sha256"])
            with tarfile.open(archive) as members:
                members.extractall(self.root, filter="data")
        # The runtime maps /tmp to this folder, where GCC and the tests write.
        (self.root / "tmp").mkdir(exist_ok=True)

    def run(self, arguments, environment, **kwargs):
        """Run a program of the toolchain, which sees no other tool of the runner."""
        program, *rest = arguments
        print("+ " + " ".join(str(argument) for argument in arguments), flush=True)
        subprocess.run(
            [str(self.root / "usr/bin" / f"{program}.exe"), *(str(argument) for argument in rest)],
            check=True,
            env={
                "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
                "PATH": str(self.root / "usr/bin"),
                "MSYSTEM": "MSYS",
                "HOME": "/tmp",
                "LANG": "C.UTF-8",
                **environment,
            },
            **kwargs,
        )
