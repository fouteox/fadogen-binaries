"""The Visual C++ runtime a Windows archive carries beside its programs.

Images compiled with MSVC import it, and Windows does not provide it: without
the copy in the archive they start only where the user installed the Visual
C++ Redistributable. Microsoft lets an application carry these DLLs beside its
programs, where the loader looks before System32.

Every Windows archive takes them from the same package of Visual Studio, whose
URL and checksum are pinned here. The runtime of one major version serves the
images of every earlier toolset, back to Visual Studio 2015, but not those of a
later one: `check_zip` refuses an image linked by a toolset newer than the
runtime, which asks for a newer pin. Microsoft lists the packages in the
manifest that https://aka.ms/vs/18/stable/channel names, as
`Microsoft.VC.<toolset>.CRT.Redist.<architecture>.base`.
"""

import re
import zipfile
from pathlib import Path, PurePosixPath

from .windows_files import (
    REQUIRED,
    RUNTIME_LIBRARY,
    WINDOWS_MACHINES,
    imported_libraries,
    pe_machine,
)

RUNTIME_VERSION = "14.52.37029"
_DOWNLOADS = "https://download.visualstudio.microsoft.com/download/pr/aad09a18-fd5d-45d3-91e5-9fc87e932d9f"
RUNTIME_PACKAGES = {
    "x86_64": {
        "url": f"{_DOWNLOADS}/40d09d7e3ee369b84c7fb47cb76e773c54f2614e24d72fbcbf38a3821f67f86b/"
        "Microsoft.VC.14.52.CRT.Redist.X64.base.vsix",
        "sha256": "40d09d7e3ee369b84c7fb47cb76e773c54f2614e24d72fbcbf38a3821f67f86b",
    },
    "arm64": {
        "url": f"{_DOWNLOADS}/3ec7dc6c7d665e64b86f0f517d090377e9f08b4b479447e163ecc2376d481613/"
        "Microsoft.VC.14.52.CRT.Redist.ARM64.base.vsix",
        "sha256": "3ec7dc6c7d665e64b86f0f517d090377e9f08b4b479447e163ecc2376d481613",
    },
}
# The release runtime, as opposed to the debug one below debug_nonredist,
# which nobody may redistribute.
_MEMBER = re.compile(r"Contents/VC/Redist/MSVC/[\d.]+/\w+/Microsoft\.VC\d+\.CRT/[^/]+\.dll", re.IGNORECASE)


def runtime_libraries(arch, downloader):
    """The DLLs of the pinned runtime for `arch`, by lower-case name."""
    package = RUNTIME_PACKAGES[arch]
    libraries = {}
    with zipfile.ZipFile(downloader.fetch(package["url"], package["sha256"])) as archive:
        for member in archive.namelist():
            if not _MEMBER.fullmatch(member):
                continue
            data = archive.read(member)
            # The Arm64 package also holds the x64 vcruntime140_1.dll, for the
            # x64 code of an Arm64EC process.
            if pe_machine(data) == WINDOWS_MACHINES[arch]:
                libraries[PurePosixPath(member).name.lower()] = data
    if "vcruntime140.dll" not in libraries:
        raise ValueError(f"The Visual C++ package holds no {arch} runtime")
    return libraries


def is_runtime(path):
    return RUNTIME_LIBRARY.fullmatch(PurePosixPath(path).name.lower()) is not None


def runtime_files(service, images, arch, downloader):
    """The runtime DLLs the archive of `service` carries, by path relative to its root.

    `images` yields the bytes of its executables and DLLs. None of them imports
    the runtime when another toolchain built them all: the archive then needs none.
    """
    if not any(is_runtime(name) for image in images for name in imported_libraries(image)):
        return {}
    programs = PurePosixPath(REQUIRED[service][0]).parent
    return {
        (programs / name).as_posix(): data
        for name, data in sorted(runtime_libraries(arch, downloader).items())
    }


def add_runtime(service, root, arch, downloader):
    """Put the pinned runtime beside the programs of the package at `root`.

    It replaces the copy the upstream build may carry, so every archive holds
    the same one. Returns the version the archive carries, or None.
    """
    root = Path(root)
    images = [path for path in root.rglob("*") if path.suffix.lower() in {".exe", ".dll"}]
    carried = [path for path in images if is_runtime(path.name)]
    files = runtime_files(
        service, (path.read_bytes() for path in images if path not in carried), arch, downloader
    )
    if not files:
        return None
    for path in carried:
        path.unlink()
    for relative, data in files.items():
        (root / relative).write_bytes(data)
    return RUNTIME_VERSION
