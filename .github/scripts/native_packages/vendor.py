"""Keep the existing Windows vendor source, with explicit structural validation."""

import json
import os
import re
import struct
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from .common import file_digest, retry_network, run
from .homebrew import Unavailable, version_key
from .planning import archive_name

EXECUTABLES = {
    "mariadb": ["bin/mariadbd.exe", "bin/mariadb.exe", "bin/mysql_install_db.exe"],
    "mysql": ["bin/mysqld.exe", "bin/mysql.exe"],
    "postgresql": [
        "bin/postgres.exe",
        "bin/initdb.exe",
        "bin/psql.exe",
        "bin/pg_ctl.exe",
        "bin/pg_dump.exe",
        "bin/pg_restore.exe",
        "bin/pg_isready.exe",
    ],
    "redis": ["redis-server.exe", "redis-cli.exe"],
}

# Top-level entries of a vendor archive that Fadogen never uses, left out of
# its Windows package. EnterpriseDB bundles pgAdmin 4 with PostgreSQL 18 and
# older: a complete graphical client with its own Python, whose 44 executables
# and libraries are the only unsigned files of the archive. Smart App Control
# refuses to load an unsigned binary, and pgAdmin is most of the archive's size.
# Its license files go with it. The documentation sources and C headers are
# dropped as the Homebrew packages drop doc and include (layout.runtime_files).
# bin, lib, share and StackBuilder stay as EnterpriseDB signs them.
EXCLUDED = {
    "postgresql": [
        "pgAdmin 4",
        "pgAdmin_license.txt",
        "pgAdmin_3rd_party_licenses.txt",
        "doc",
        "include",
    ],
}

REDIS_RELEASES = "https://api.github.com/repos/zkteco-home/redis-windows/releases?per_page=100"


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


def _request(url, *, method="GET", headers=None):
    """A request that carries the workflow's token to the GitHub API only:
    an anonymous call shares the runner address's hourly limit."""
    headers = {"User-Agent": "Fadogen-Binaries", **(headers or {})}
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if urlparse(url).hostname == "api.github.com" and token:
        headers["Authorization"] = f"Bearer {token}"
    return Request(url, method=method, headers=headers)


def _open(url, *, method="GET", headers=None):
    request = _request(url, method=method, headers=headers)
    return retry_network(lambda: urlopen(request, timeout=60))


def published(url):
    """Distinguish a missing release from an upstream outage, which must stop the plan."""
    try:
        with _open(url, headers={"Range": "bytes=0-0"}) as response:
            return response.status in (200, 206)
    except HTTPError as error:
        if error.code in (404, 410):
            return False
        raise


def listed_releases(service):
    """Vendor releases that can stand in while the vendor lags behind Homebrew."""
    if service != "redis":
        return []
    with _open(REDIS_RELEASES, headers={"Accept": "application/vnd.github+json"}) as response:
        releases = json.load(response)
    return [
        release["tag_name"]
        for release in releases
        if not release.get("draft")
        and not release.get("prerelease")
        and re.fullmatch(r"\d+(?:\.\d+)+", release.get("tag_name", ""))
    ]


class VendorSources:
    """Resolve, at plan time, the newest vendor archive of a major that actually exists."""

    def __init__(self, *, probe=published, releases=listed_releases):
        self.probe, self.releases = probe, releases

    def resolve(self, service, major, version, previous=None):
        wanted = version_key(version)
        fallbacks = {
            candidate
            for candidate in [*self.releases(service), previous]
            if candidate and candidate.split(".")[0] == major and version_key(candidate) < wanted
        }
        for candidate in [version, *sorted(fallbacks, key=version_key, reverse=True)]:
            url, root = vendor_source(service, candidate)
            if self.probe(url):
                return {"version": candidate, "url": url, "root": root}
        raise Unavailable(f"No Windows vendor archive for {service}@{major} up to {version}")


def verify_windows(package, archive):
    prefix = PurePosixPath(f"{package['service']}-{package['version']}")
    with zipfile.ZipFile(archive) as source:
        for name in source.namelist():
            path = PurePosixPath(name)
            if not path.is_relative_to(prefix) or ".." in path.parts or "\\" in name:
                raise ValueError(f"Unsafe Windows archive member: {name}")
        if source.testzip() is not None:
            raise ValueError("Corrupt Windows archive")
        top_level = {PurePosixPath(name).relative_to(prefix).parts[:1] for name in source.namelist()}
        for excluded in EXCLUDED.get(package["service"], []):
            if (excluded,) in top_level:
                raise ValueError(f"Excluded vendor entry was packaged: {excluded}")
        for executable in EXECUTABLES[package["service"]]:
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
    return {
        "archive_sha256": file_digest(archive),
        "pass": True,
        "tests": ["zip-integrity", "excluded-entries-absent", "required-PE-x64-executables"],
        "level": "structural-only",
    }


def build_windows(package, output):
    script = Path(__file__).resolve().parent.parent / "services-windows-downloader.sh"
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="vendor-", dir=output) as directory:
        upstream = package["source"]
        if (upstream["url"], upstream["root"]) != vendor_source(package["service"], package["version"]):
            raise ValueError(f"Windows source differs from its version: {package['id']}")
        run(
            [
                "bash",
                script,
                package["service"],
                package["version"],
                upstream["url"],
                upstream["root"],
                *EXCLUDED.get(package["service"], []),
            ],
            cwd=directory,
        )
        source = Path(directory) / f"{package['service']}-{package['version']}-windows-x86_64.zip"
        checksum = file_digest(source)
        name = archive_name(package, checksum)
        source.rename(output / name)
    return {**package, "filename": name, "sha256": checksum, "bytes": (output / name).stat().st_size}
