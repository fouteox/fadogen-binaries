"""Repackage the Windows archives vendors publish, with explicit structural validation."""

import shutil
import struct
import zipfile
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .common import digest, file_digest, retry_network
from .download import Downloader
from .homebrew import Unavailable, version_key
from .planning import archive_name
from .windows_files import REQUIRED, check_zip, digest_files, kept
from .windows_runtime import is_runtime, runtime_files

# The files a Windows package keeps, and those the application runs, are
# listed once for every Windows archive, in windows_files.py.

PINS = Path(__file__).resolve().parents[2] / "config/windows-vendors.json"


def packager_digest():
    files = {"vendor.py": Path(__file__), **digest_files()}
    return digest({name: file_digest(path) for name, path in files.items()})


def vendor_source(service, version):
    """Locate the upstream Windows archive and the directory it unpacks to."""
    version_key(version)
    if service == "mysql":
        series = ".".join(version.split(".")[:2])
        root = f"mysql-{version}-winx64"
        return f"https://cdn.mysql.com/Downloads/MySQL-{series}/{root}.zip", root
    if service == "mariadb":
        root = f"mariadb-{version}-winx64"
        return f"https://archive.mariadb.org/mariadb-{version}/winx64-packages/{root}.zip", root
    if service == "postgresql":
        return (
            f"https://get.enterprisedb.com/postgresql/postgresql-{version}-1-windows-x64-binaries.zip",
            "pgsql",
        )
    if service == "redis":
        return (
            f"https://github.com/zkteco-home/redis-windows/archive/refs/tags/{version}.zip",
            f"redis-windows-{version}",
        )
    raise Unavailable(f"No Windows distribution configured for: {service}")


def published(url):
    """Distinguish a missing release from an upstream outage, which must stop the update."""
    request = Request(url, headers={"User-Agent": "Fadogen-Binaries", "Range": "bytes=0-0"})
    try:
        with retry_network(lambda: urlopen(request, timeout=60)) as response:
            return response.status in (200, 206)
    except HTTPError as error:
        if error.code in (404, 410):
            return False
        raise


def pinned_source(service, major, pins):
    """The vendor archive of a major whose version and checksum the repository pins.

    A vendor publishes no checksum the plan could trust more than the archive
    itself: the content is fixed by a reviewed change to windows-vendors.json.
    """
    pin = pins.get(service, {}).get(major)
    if pin is None:
        raise Unavailable(f"No Windows vendor archive pinned for {service}@{major}")
    url, root = vendor_source(service, pin["version"])
    return {"version": pin["version"], "url": url, "root": root, "sha256": pin["sha256"]}


def updated_pins(pins, versions, *, probe=published, digest_of):
    """The pins moved to the versions Homebrew serves, where the vendor publishes them.

    `versions` maps each (service, major) to pin to Homebrew's version, or to
    None when it serves none. The vendor may publish later: its pin then stays
    until it does. A pin never moves back.
    """
    updated = {}
    for (service, major), version in sorted(versions.items()):
        pin = pins.get(service, {}).get(major)
        if version and (pin is None or version_key(version) > version_key(pin["version"])):
            url, _ = vendor_source(service, version)
            if probe(url):
                pin = {"version": version, "sha256": digest_of(url)}
        if pin is not None:
            updated.setdefault(service, {})[major] = pin
    return updated


def verify_windows(package, archive):
    prefix = PurePosixPath(f"{package['service']}-{package['version']}")
    with zipfile.ZipFile(archive) as source:
        for name in source.namelist():
            path = PurePosixPath(name)
            if not path.is_relative_to(prefix) or ".." in path.parts or "\\" in name:
                raise ValueError(f"Unsafe Windows archive member: {name}")
        if source.testzip() is not None:
            raise ValueError("Corrupt Windows archive")
        for executable in REQUIRED[package["service"]]:
            path = str(prefix / executable)
            if path not in source.namelist():
                raise ValueError(f"Missing native executable: {path}")
            with source.open(path) as stream:
                header = stream.read(64)
                if len(header) < 64 or header[:2] != b"MZ":
                    raise ValueError(f"Not a PE executable: {path}")
                offset = struct.unpack_from("<I", header, 0x3C)[0]
                stream.seek(offset)
                pe = stream.read(6)
                if pe[:4] != b"PE\0\0" or pe[4:] != struct.pack("<H", 0x8664):
                    raise ValueError(f"Not a Windows x64 executable: {path}")
    checks = check_zip(package["service"], archive, prefix)
    return {
        "archive_sha256": file_digest(archive),
        "pass": True,
        "tests": ["zip-integrity", "required-PE-x64-executables", *checks],
        "level": "structural-only",
    }


def repackage(service, source, root, destination, prefix, downloader):
    """Write the vendor archive `source` as Fadogen's package, named from `prefix`.

    The files windows_files.py leaves out stay behind and the Visual C++
    runtime joins the programs. Names are sorted and dates fixed, so the same
    vendor archive always gives the same package.
    """
    with zipfile.ZipFile(source) as upstream:
        members = {}
        for info in upstream.infolist():
            relative = PurePosixPath(info.filename).relative_to(root).as_posix()
            if not info.is_dir() and kept(service, relative):
                members[relative] = info
        images = [path for path in members if path.lower().endswith((".exe", ".dll"))]
        runtime = runtime_files(
            service,
            (upstream.read(members[path]) for path in images if not is_runtime(path)),
            # A target Windows runs under emulation serves the same x64 archive.
            "x86_64",
            downloader,
        )
        if runtime:
            members = {path: info for path, info in members.items() if not is_runtime(path)}
        with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as package:
            for path in sorted([*members, *runtime]):
                entry = zipfile.ZipInfo(f"{prefix}/{path}", (1980, 1, 1, 0, 0, 0))
                entry.compress_type = zipfile.ZIP_DEFLATED
                entry.external_attr = 0o644 << 16
                if path in runtime:
                    package.writestr(entry, runtime[path])
                    continue
                entry.file_size = members[path].file_size
                with upstream.open(members[path]) as stream, package.open(entry, "w") as output:
                    shutil.copyfileobj(stream, output, 1 << 20)


def build_windows(package, output, cache=".cache/sources"):
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    source = package["source"]
    if (source["url"], source["root"]) != vendor_source(package["service"], package["version"]):
        raise ValueError(f"Windows source differs from its version: {package['id']}")
    downloader = Downloader(cache)
    upstream = downloader.fetch(source["url"], source["sha256"])
    staged = output / f"{package['id']}.zip"
    prefix = f"{package['service']}-{package['version']}"
    repackage(package["service"], upstream, source["root"], staged, prefix, downloader)
    checksum = file_digest(staged)
    archive = staged.rename(output / archive_name(package, checksum))
    return {**package, "filename": archive.name, "sha256": checksum, "bytes": archive.stat().st_size}
