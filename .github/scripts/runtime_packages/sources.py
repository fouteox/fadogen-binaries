"""Resolve official upstream objects; builders consume only the frozen URLs and hashes."""

import base64
import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from native_packages.common import digest, file_digest, read_json, retry_network, write_json
from native_packages.homebrew import version_key


def request(url, *, headers=None):
    headers = {"User-Agent": "Fadogen-Binaries", **(headers or {})}
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if urlparse(url).hostname == "api.github.com" and token:
        headers["Authorization"] = f"Bearer {token}"
    return Request(url, headers=headers)


def get_json(url):
    def download():
        with urlopen(request(url), timeout=60) as response:
            return json.load(response)

    return retry_network(download)


def composer_release(document):
    versions = [row for row in document["stable"] if not row.get("lts")]
    release = max(versions, key=lambda row: version_key(row["version"]))
    if release.get("path") != f"/download/{release['version']}/composer.phar":
        raise ValueError("Unexpected Composer download path")
    return release


# The npm suffix of each platform binary of vite-plus, the one its installer picks.
VP_PLATFORMS = {
    ("darwin", "arm64"): "darwin-arm64",
    ("linux", "arm64"): "linux-arm64-gnu",
    ("linux", "x86_64"): "linux-x64-gnu",
    ("windows", "arm64"): "win32-arm64-msvc",
    ("windows", "x86_64"): "win32-x64-msvc",
}


def vp_release(document, license):
    """The version npm tags latest for vite-plus, under the license the configuration declares."""
    version = document.get("version")
    if document.get("name") != "vite-plus" or not isinstance(version, str):
        raise ValueError("Missing vite-plus release")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("vite-plus latest is not a stable release")
    if document.get("license") != license:
        raise ValueError(f"vite-plus {version} declares {document.get('license')}, not {license}")
    return version


def vp_package(target):
    """The npm package that holds the vp binary of `target`."""
    return f"@voidzero-dev/vite-plus-cli-{VP_PLATFORMS[(target['os'], target['arch'])]}"


def vp_platform_package(document, target, version):
    """The tarball npm serves for the vp binary of one target, and its SHA-512 integrity."""
    name = vp_package(target)
    if document.get("name") != name or document.get("version") != version:
        raise ValueError(f"npm metadata does not describe {name}@{version}")
    dist = document.get("dist") or {}
    url = f"https://registry.npmjs.org/{name}/-/{name.split('/')[1]}-{version}.tgz"
    if dist.get("tarball") != url:
        raise ValueError(f"Unexpected tarball for {name}@{version}")
    integrity = dist.get("integrity")
    if not isinstance(integrity, str) or not re.fullmatch(r"sha512-[A-Za-z0-9+/]{85}[AQgw]==", integrity):
        raise ValueError(f"No SHA-512 integrity for {name}@{version}")
    return url, integrity


def npm_integrity(path):
    """The Subresource Integrity string npm records for the bytes at `path`."""
    return "sha512-" + base64.b64encode(hashlib.sha512(Path(path).read_bytes()).digest()).decode()


def stable_release(document):
    if document.get("draft") or document.get("prerelease"):
        raise ValueError("Upstream release is not stable")
    version = document.get("tag_name")
    if not isinstance(version, str):
        raise ValueError("Missing upstream version")
    version = version.removeprefix("v")
    version_key(version)
    return version


WINDOWS_RELEASES = "https://windows.php.net/downloads/releases/"


def windows_php_source(document, major, *, thread_safe=False):
    """The x64 ZIP windows.php.net built of a branch's release, without or with thread safety."""
    release = document[major]
    version = release["version"]
    version_key(version)
    if not version.startswith(major + "."):
        raise ValueError("PHP Windows release differs from its branch")
    flavor = "ts" if thread_safe else "nts"
    variants = [key for key in release if re.fullmatch(flavor + r"-vs[0-9]+-x64", key)]
    if len(variants) != 1:
        raise ValueError(f"Missing or ambiguous PHP Windows {flavor.upper()} x64 build")
    abi = variants[0].split("-")[1]
    archive = release[variants[0]]["zip"]
    expected = f"php-{version}-{'' if thread_safe else 'nts-'}Win32-{abi}-x64.zip"
    if archive.get("path") != expected or not re.fullmatch(r"[a-f0-9]{64}", archive.get("sha256", "")):
        raise ValueError("Invalid Windows PHP archive path or checksum")
    return {
        "name": "php",
        "version": version,
        "abi": abi,
        "sha256": archive["sha256"],
        "url": WINDOWS_RELEASES + expected,
    }


def windows_php_source_archive(document, major):
    """The source ZIP windows.php.net publishes of a branch's release, the tree its builds start from."""
    release = document[major]
    version = release["version"]
    version_key(version)
    if not version.startswith(major + "."):
        raise ValueError("PHP Windows release differs from its branch")
    archive = release.get("source") or {}
    expected = f"php-{version}-src.zip"
    if archive.get("path") != expected or not re.fullmatch(r"[a-f0-9]{64}", archive.get("sha256", "")):
        raise ValueError("Invalid Windows PHP source archive path or checksum")
    return {
        "name": "php-src",
        "version": version,
        "sha256": archive["sha256"],
        "url": WINDOWS_RELEASES + expected,
    }


# The dependencies windows.php.net builds PHP against: one series per branch,
# compiler and architecture, listing one ZIP per library by versioned name.
WINDOWS_DEPS = "https://downloads.php.net/~windows/php-sdk/deps/"


def windows_deps_series(major, abi, arch):
    """The URL of the stable dependency series of a branch for one compiler and architecture."""
    if not re.fullmatch(r"[0-9]+\.[0-9]+", major) or not re.fullmatch(r"vs[0-9]+", abi):
        raise ValueError("Invalid PHP branch or compiler for a dependency series")
    if arch not in {"x64", "arm64"}:
        raise ValueError("Invalid architecture for a dependency series")
    return f"{WINDOWS_DEPS}series/packages-{major}-{abi}-{arch}-stable.txt"


def windows_deps_packages(series, abi, arch):
    """The URL of each ZIP a dependency series lists, refused if a name leaves its directory."""
    names = [line.strip() for line in series.splitlines() if line.strip()]
    if not names or len(set(names)) != len(names):
        raise ValueError("Empty or repeated dependency series")
    pattern = r"[A-Za-z0-9][A-Za-z0-9._+-]*-" + re.escape(abi) + "-" + re.escape(arch) + r"\.zip"
    for name in names:
        if not re.fullmatch(pattern, name):
            raise ValueError(f"Invalid dependency package name: {name!r}")
    return {name: f"{WINDOWS_DEPS}{abi}/{arch}/{name}" for name in names}


def windows_devel_source(document, major):
    """The devel pack of a branch's thread-safe Windows build: PHP's headers and import library."""
    php = windows_php_source(document, major, thread_safe=True)
    pack = document[major][f"ts-{php['abi']}-x64"].get("devel_pack") or {}
    expected = f"php-devel-pack-{php['version']}-Win32-{php['abi']}-x64.zip"
    if pack.get("path") != expected or not re.fullmatch(r"[a-f0-9]{64}", pack.get("sha256", "")):
        raise ValueError("Invalid Windows PHP devel pack path or checksum")
    return {
        "name": "php-devel",
        "version": php["version"],
        "sha256": pack["sha256"],
        "url": WINDOWS_RELEASES + expected,
    }


def go_release(document, arch="amd64"):
    """The latest stable Go release, as the ZIP of its Windows toolchain for `arch`."""
    releases = [row for row in document if row.get("stable")]
    if not releases:
        raise ValueError("go.dev lists no stable Go release")
    version = releases[0].get("version", "")
    if not re.fullmatch(r"go[0-9]+\.[0-9]+(?:\.[0-9]+)?", version):
        raise ValueError("Invalid Go release")
    archives = [
        row
        for row in releases[0].get("files", [])
        if row.get("os") == "windows" and row.get("arch") == arch and row.get("kind") == "archive"
    ]
    if len(archives) != 1:
        raise ValueError(f"Missing or ambiguous Go archive for windows-{arch}")
    archive = archives[0]
    if archive.get("filename") != f"{version}.windows-{arch}.zip" or not re.fullmatch(
        r"[a-f0-9]{64}", archive.get("sha256", "")
    ):
        raise ValueError("Invalid Go archive name or checksum")
    return {
        "name": "go",
        "version": version.removeprefix("go"),
        "sha256": archive["sha256"],
        "url": f"https://go.dev/dl/{archive['filename']}",
    }


def identifies_bytes(url, etag):
    """Whether a 304 answer to this ETag proves that the cached bytes are still current."""
    if not etag or etag.startswith("W/"):
        # A weak validator promises equivalent content, not the same bytes.
        return False
    parsed = urlparse(url)
    # A GitHub archive keeps the ETag of its commit, while its top-level directory follows the
    # repository's current name: a rename or a transfer changes the bytes under the same ETag.
    archive = (parsed.hostname == "api.github.com" and re.search(r"/(?:tarball|zipball)/", parsed.path)) or (
        parsed.hostname == "github.com" and "/archive/" in parsed.path
    )
    return not (archive or parsed.hostname == "codeload.github.com")


class SourceCache:
    """Conditional HTTP cache whose stored bytes are rehashed before reuse."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def source(self, url, *, expected=None):
        if urlparse(url).scheme != "https":
            raise ValueError("Upstream downloads require HTTPS")
        key = digest(url)
        index = self.directory / f"{key}.json"
        previous = read_json(index) if index.exists() else {}
        checksum = previous.get("sha256", "")
        content = self.directory / f"{checksum}.tar.gz" if re.fullmatch(r"[a-f0-9]{64}", checksum) else None
        valid = content is not None and content.is_file() and checksum == file_digest(content)
        headers = {}
        if valid and identifies_bytes(url, previous.get("etag")):
            headers["If-None-Match"] = previous["etag"]

        def download():
            temporary = index.with_suffix(".part")
            try:
                with urlopen(request(url, headers=headers), timeout=120) as response:
                    with temporary.open("wb") as destination:
                        shutil.copyfileobj(response, destination)
                    checksum = file_digest(temporary)
                    if expected is not None and checksum != expected:
                        raise ValueError(f"Upstream checksum mismatch: {url}")
                    temporary.replace(self.directory / f"{checksum}.tar.gz")
                    write_json(index, {"etag": response.headers.get("ETag"), "sha256": checksum})
            except HTTPError as error:
                try:
                    if error.code != 304 or not valid:
                        raise
                finally:
                    error.close()
            finally:
                temporary.unlink(missing_ok=True)

        retry_network(download)
        checksum = read_json(index)["sha256"]
        content = self.directory / f"{checksum}.tar.gz"
        if file_digest(content) != checksum:
            raise ValueError("Source cache changed during resolution")
        if expected is not None and checksum != expected:
            raise ValueError(f"Cached upstream checksum mismatch: {url}")
        return {"url": url, "sha256": checksum}

    def content(self, source):
        """The cached bytes of a source this cache resolved."""
        return self.directory / f"{source['sha256']}.tar.gz"

    def prune(self, packages):
        retained = set()
        for package in packages:
            for source in package["components"]:
                if "url" in source:
                    retained.update([f"{digest(source['url'])}.json", f"{source['sha256']}.tar.gz"])
            for source in package.get("corresponding_sources", []):
                retained.update([f"{digest(source['upstream'])}.json", f"{source['sha256']}.tar.gz"])
            if crates := package.get("crates"):
                retained.update([f"{digest(crates['url'])}.json", f"{crates['sha256']}.tar.gz"])
            for notice in package.get("notices", []):
                for planned in [notice.get("archive"), *notice["files"]]:
                    if planned is not None and "url" in planned:
                        retained.update([f"{digest(planned['url'])}.json", f"{planned['sha256']}.tar.gz"])
            if tree := package.get("tree_notices"):
                for planned in [tree["archive"], *(row.get("text") or {} for row in tree["components"])]:
                    if "url" in planned:
                        retained.update([f"{digest(planned['url'])}.json", f"{planned['sha256']}.tar.gz"])
        for path in self.directory.iterdir():
            if re.fullmatch(r"[a-f0-9]{64}\.(?:json|tar\.gz)", path.name) and path.name not in retained:
                path.unlink()
