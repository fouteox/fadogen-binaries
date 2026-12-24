"""Compile PHP from frozen sources, reusing SPC's upstream dependency recipes."""

import glob
import gzip
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath
from urllib.request import urlopen
from xml.etree import ElementTree

from native_packages.archive import create_archive
from native_packages.common import digest, file_digest, read_json, run, write_json
from native_packages.copyleft import MIRROR, SOURCE_KEY, file_name, source_key
from native_packages.download import Downloader
from native_packages.planning import archive_name, fingerprint, identity, validate_receipt
from native_packages.relocate import MACHO, binary_files, relocate_elf, sign_macho
from native_packages.signing import plan_fields as signing_fields
from native_packages.vendor import published
from native_packages.windows_files import check_zip, digest_files, prune_tree
from native_packages.windows_runtime import add_runtime

from .sources import (
    SourceCache,
    get_json,
    go_release,
    request,
    stable_release,
    windows_deps_packages,
    windows_deps_series,
    windows_devel_source,
    windows_php_source,
    windows_php_source_archive,
)

# Build tools SPC installs from a prebuilt binary. Nothing they contain is linked
# into PHP; every library is compiled from its source. Go's runtime and standard
# library do link into FrankenPHP, and their license texts ship with it.
HOST_TOOLS = {"pkg-config", "zig", "go-xcaddy"}

# The services this recipe compiles: PHP's CLI and FPM, and FrankenPHP, a second
# build of the same branch with thread safety, which FrankenPHP requires.
COMPILED = {"php", "frankenphp"}

# License texts at the root of a Go module.
GO_LICENSE_FILE = re.compile(r"(?:LICEN[CS]E|COPYING|NOTICE|PATENTS)(?:[._-][A-Za-z0-9._-]*)?", re.IGNORECASE)
# The header of every GNU license. Go links each module statically: PHP cannot be
# combined with the GPL or the AGPL, and the LGPL would ask for the module's
# corresponding source and the means to relink, which no Go build offers.
GO_GNU_LICENSE = re.compile(r"GNU (?:AFFERO |LESSER |LIBRARY )?GENERAL PUBLIC LICENSE\s+Version")

# Zig links Linux PHP against glibc 2.17 symbols, so the archive runs on any
# glibc distribution since then and can still load shared extensions. The
# architecture is named: a native one also makes Zig compile for the build
# runner's own CPU model, whose AVX-512 or SVE most machines lack.
LINUX_TARGETS = {"x86_64": "x86_64-linux-gnu.2.17", "arm64": "aarch64-linux-gnu.2.17"}

# A registry SPC loads after its own. Its classes replace the build of a
# library whose fix SPC has not released, and `spc.fixes` in php.json names the
# SPC release they were written for.
SPC_REGISTRY = Path(__file__).resolve().parents[2] / "config/spc-registry/spc.registry.json"

# SPC's source at its release tag. It carries the license texts SPC ships for
# libraries whose archives lack one.
SPC_SOURCE = "https://github.com/crazywhalecc/static-php-cli/archive/refs/tags/{version}.tar.gz"
BUNDLED_LICENSES = re.compile(r"[A-Za-z0-9][^/]*/src/globals/licenses/([A-Za-z0-9][A-Za-z0-9._-]*\.txt)")

# PHP's license cannot be combined with the GPL or the AGPL. The LGPL can.
STRONG_COPYLEFT = re.compile(r"A?GPL-[0-9][A-Za-z0-9.+-]*", re.IGNORECASE)

# A version SPC locks reads as its numbers, whatever separates them, then an
# optional pre-release tag: `v1.2.1`, `curl-8_23_0`, `release-77-1`, `3.2.17RC1`.
# A whole locked version: a name prefix, numbers, then a pre-release tag or a
# release marker such as libsodium's "-RELEASE". Any other suffix is unordered.
VERSION = re.compile(
    r"[^0-9]*([0-9]+(?:[._-][0-9]+)*)"
    r"(?:[._-]?(dev|alpha|beta|pre|rc|a|b)[._-]?([0-9]*)|[._-](?:release|stable|final))?",
    re.IGNORECASE,
)
PRERELEASES = ["dev", "alpha", "beta", "pre", "rc"]

# How SPC locks the version of an artifact it cloned: the branch, then the commit.
GIT_SNAPSHOT = re.compile(r"dev-.+\+[0-9a-f]{7,40}")

TOKEN_VARIABLES = {"GH_TOKEN", "GITHUB_TOKEN", "GITHUB_USER"}

# The recipe owns the toolchain: an inherited selection would change the build.
TOOLCHAIN_VARIABLES = {
    "SPC_LIBC",
    "SPC_TARGET",
    "SPC_TOOLCHAIN",
    "SPC_DEFAULT_LDFLAGS",
    "SPC_EXTRA_PHP_VARS",
    "SPC_CMD_VAR_FRANKENPHP_XCADDY_MODULES",
    "SPC_CMD_VAR_FRANKENPHP_GO_TAGS",
    "SPC_REGISTRIES",
}

# SPC's env.ini adds the Caddy modules of Mercure and Vulcain to every FrankenPHP.
# Both are under the AGPL, which PHP cannot be combined with, and Octane needs
# neither: its Caddyfile names Mercure only when the application configures a hub.
# Caddy keeps the Brotli encoder that Caddyfile asks for, and the `nomercure` tag
# leaves out the Mercure hub FrankenPHP itself would link.
FRANKENPHP_XCADDY_MODULES = "--with github.com/dunglas/caddy-cbrotli"
FRANKENPHP_GO_TAGS = "nomercure"

# On Windows, FrankenPHP is built from its own source with the main package of
# its repository, which also links Vulcain unless told not to. Fadogen reloads
# workers with its own watcher, so the watcher library FrankenPHP's `--watch`
# needs has no use there, and FrankenPHP's own Windows build leaves it out.
FRANKENPHP_WINDOWS_TAGS = "nomercure,novulcain,nowatcher"
FRANKENPHP_LATEST = "https://api.github.com/repos/php/frankenphp/releases/latest"
FRANKENPHP_SOURCE = "https://github.com/php/frankenphp/archive/refs/tags/v{version}.tar.gz"

# PHP 8.6's configure defines HAVE_EPOLL_PWAIT2 when the headers declare
# epoll_pwait2, even after the link test failed. Zig's glibc headers declare it,
# but glibc 2.17 lacks it: it came with 2.35. Presetting the probe makes PHP
# wait with epoll_wait, which it also falls back to at runtime.
LINUX_CONFIGURE_VARIABLES = "ac_cv_have_decl_epoll_pwait2=no"


def php_packager_digest(*, windows=False):
    """The digest of what builds a PHP package; a Windows package's also covers what it leaves out."""
    folder = Path(__file__).parent
    files = {
        "php.py": folder / "php.py",
        "archive.py": folder.parent / "native_packages/archive.py",
        "download.py": folder.parent / "native_packages/download.py",
        "common.py": folder.parent / "native_packages/common.py",
        "relocate.py": folder.parent / "native_packages/relocate.py",
        "entitlements": folder.parent / "entitlements-php.plist",
        **(digest_files() if windows else {}),
    }
    if SPC_REGISTRY.is_file():
        root = SPC_REGISTRY.parent
        files |= {
            f"spc-registry/{path.relative_to(root).as_posix()}": path
            for path in sorted(root.rglob("*"))
            if path.is_file()
        }
    return digest({name: file_digest(path) for name, path in files.items()})


def check_fixes(spc):
    """The fixes SPC has not released, kept only for the release they were written for.

    `spc.fixes.sources` pins the release of each library whose SPC recipe
    resolves an older one, and the registry replaces the build of a recipe.
    Returns the pinned sources by SPC artifact.
    """
    fixes = spc.get("fixes")
    if fixes is None:
        if SPC_REGISTRY.is_file():
            raise ValueError("The SPC registry needs `spc.fixes` in php.json to name its SPC release")
        return {}
    sources = fixes.get("sources", {}) if isinstance(fixes, dict) else None
    if (
        not isinstance(sources, dict)
        or set(fixes) - {"release", "sources"}
        or not all(
            isinstance(row, dict)
            and set(row) == {"version", "url"}
            and isinstance(row["version"], str)
            and version_key(row["version"]) is not None
            and isinstance(row["url"], str)
            and row["url"].startswith("https://")
            for row in sources.values()
        )
    ):
        raise ValueError("php.json describes no valid `spc.fixes`")
    if not sources and not SPC_REGISTRY.is_file():
        raise ValueError("`spc.fixes` in php.json holds no fix: remove it")
    if fixes.get("release") != spc["version"]:
        raise ValueError(
            f"The SPC fixes were written for SPC {fixes.get('release')}, not {spc['version']}: "
            "remove each fix this release ships, then `spc.fixes` and the registry once none is left"
        )
    return sources


def pinned_artifacts(package, downloaded=None):
    """The plan components SPC downloads from their planned URL, by the SPC artifact each replaces.

    A source `spc.fixes` pins replaces SPC's only where the target needs that
    library: given `downloaded`, the sources SPC locked, the fixes it left out
    are left out. php-src and Xdebug stay, as the target always downloads them.
    """
    return {
        item["artifact"]: item
        for item in package["components"]
        if "artifact" in item
        and (downloaded is None or not item.get("fix") or item["artifact"] in downloaded)
    }


def supported_branches(document, configured):
    supported = document.get("8", {}).get("supported_versions")
    if (
        not isinstance(supported, list)
        or not supported
        or not all(isinstance(item, str) and re.fullmatch(r"[0-9]+\.[0-9]+", item) for item in supported)
    ):
        raise ValueError("PHP.net did not return a valid supported-version list")
    selected = [version for version in configured if version in supported]
    if not selected:
        raise ValueError("No configured PHP branch is maintained; review the support policy")
    return selected


def latest_pecl(name):
    with urlopen(request(f"https://pecl.php.net/rest/r/{name}/stable.txt"), timeout=60) as response:
        version = response.read().decode().strip()
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", version):
        raise ValueError(f"Invalid stable PECL release for {name}")
    return version


def release_numbers(version):
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version or ""):
        raise ValueError(f"Invalid PHP version in a PECL release: {version}")
    return tuple(int(part) for part in version.split("."))


def declared_php_range(document):
    """The lowest and highest PHP a PECL package.xml declares, the highest None when unbounded."""
    php = ElementTree.fromstring(document).find(
        "{*}dependencies/{*}required/{*}php",
    )
    if php is None or php.find("{*}min") is None:
        raise ValueError("PECL release declares no minimum PHP version")
    highest = php.find("{*}max")
    return (
        release_numbers(php.find("{*}min").text),
        None if highest is None else release_numbers(highest.text),
    )


def pecl_php_range(name, version):
    url = f"https://pecl.php.net/rest/r/{name}/package.{version}.xml"
    with urlopen(request(url), timeout=60) as response:
        return declared_php_range(response.read())


def supports_branch(php_range, branch):
    """Whether a release declaring this PHP range supports the minor version `branch`."""
    lowest, highest = php_range
    minor = release_numbers(branch)
    return lowest[:2] <= minor and (highest is None or minor <= highest[:2])


def shipped_branches(name, available):
    """The PHP branches a PECL extension ships for, out of those it was checked on.

    Its publisher supports a new PHP branch some time after the branch's release,
    so the extension may be missing on the branches newer than every branch it
    ships for. Missing anywhere else, or everywhere, is a failed plan, never a
    silently reduced package.
    """
    shipped = [branch for branch, present in available.items() if present]
    if available and not shipped:
        raise ValueError(f"{name} is available for no supported PHP branch")
    newest = max(map(release_numbers, shipped), default=())
    gaps = [branch for branch in available if branch not in shipped and release_numbers(branch) < newest]
    if gaps:
        raise ValueError(f"{name} is missing for PHP {', '.join(gaps)}")
    return shipped


def incompatible_releases(config, branch):
    """The extension releases php.json records as failing to compile on `branch`.

    The branch leaves such an extension out while SPC still resolves the
    recorded release, and compiles it again from its next release on. Like a
    missing DLL, a recorded extension may only be missing on the newest branches.
    """
    recorded = config["incompatible"]
    unsupported = sorted(set(recorded) - set(config["supported"]))
    if unsupported:
        raise ValueError(
            f"php.json records incompatible releases for unsupported PHP {', '.join(unsupported)}"
        )
    for name in sorted({name for releases in recorded.values() for name in releases}):
        if name not in config["extensions"]:
            raise ValueError(f"php.json records an incompatible release of {name}, which no build compiles")
        shipped_branches(name, {major: name not in recorded.get(major, {}) for major in config["supported"]})
    releases = recorded.get(branch, {})
    for name, release in releases.items():
        if not isinstance(release, str) or not release.strip():
            raise ValueError(f"php.json records no release for the incompatible {name}")
    return dict(sorted(releases.items()))


# The PECL extensions a Windows package of PHP or FrankenPHP adds as DLLs, by
# the name each package records its release under.
PECL_DLLS = ("xdebug", "redis")


def windows_dlls(windows, branches, releases, *, thread_safe=False):
    """The PECL DLLs of each branch's Windows package, keyed by extension name.

    `releases` holds each extension's stable release and the branches it
    supports. The thread-safe builds are those FrankenPHP loads.
    """
    abi = {major: windows_php_source(windows, major, thread_safe=thread_safe)["abi"] for major in branches}
    flavor = "ts" if thread_safe else "nts"
    urls = {
        "xdebug": "https://xdebug.org/files/php_xdebug-{release}-{major}-{flavor}-{abi}-x86_64.dll",
        "redis": "https://downloads.php.net/~windows/pecl/releases/redis/{release}/php_redis-{release}-{major}-{flavor}-{abi}-x64.zip",
    }
    dlls = {major: {} for major in branches}
    for name, (release, supported) in releases.items():
        url = {
            major: urls[name].format(release=release, major=major, flavor=flavor, abi=abi[major])
            for major in supported
        }
        for major in shipped_branches(
            f"The {flavor.upper()} {name} DLL", {major: published(url[major]) for major in supported}
        ):
            dlls[major][name] = (release, url[major])
    return dlls


def php_targets(config, targets):
    """The targets PHP builds for: the service targets, then php.json's SDK targets.

    An emulated service target serves another architecture's archives, while
    an SDK target compiles PHP for the architecture itself.
    """
    targets = [target for target in targets if not target.get("emulated")]
    sdk = config.get("windows_sdk")
    if sdk:
        targets = [*targets, *({**target, "engine": "sdk"} for target in sdk["targets"])]
    return targets


def php_plan(config, targets, cache):
    branches = supported_branches(
        get_json("https://www.php.net/releases/index.php?json"), config["supported"]
    )
    windows = get_json("https://windows.php.net/downloads/releases/releases.json")
    cache = SourceCache(cache)
    xdebug, redis = latest_pecl("xdebug"), latest_pecl("redis")
    # A new PHP branch ships before the stable Xdebug declares it, and the plan
    # adds Xdebug to that branch once a stable release does.
    xdebug_php = pecl_php_range("xdebug", xdebug)
    xdebug_branches = shipped_branches(
        "Xdebug", {major: supports_branch(xdebug_php, major) for major in branches}
    )
    targets = php_targets(config, targets)
    sdk = config.get("windows_sdk")
    if any(target["os"] == "windows" for target in targets):
        pecl = {"xdebug": (xdebug, xdebug_branches), "redis": (redis, branches)}
        dlls = windows_dlls(windows, branches, pecl)
        thread_safe_dlls = windows_dlls(windows, branches, pecl, thread_safe=True)
        frankenphp_release = stable_release(get_json(FRANKENPHP_LATEST))
        go_releases = get_json("https://go.dev/dl/?mode=json")
        go = go_release(go_releases)
        # An Arm64 build compiles natively on its runner, with Go's own Arm64 toolchain.
        go_arm64 = go_release(go_releases, "arm64")
    spc_version = config["spc"]["version"]
    fixed_sources = [
        {"name": name, "artifact": name, "fix": True, "version": row["version"], **cache.source(row["url"])}
        for name, row in sorted(check_fixes(config["spc"]).items())
    ]
    spc_source = {
        "name": "spc-source",
        "version": spc_version,
        **cache.source(SPC_SOURCE.format(version=spc_version)),
    }
    packages = []
    for major in branches:
        release = get_json(f"https://www.php.net/releases/index.php?json&version={major}")
        version = release["version"]
        if not re.fullmatch(re.escape(major) + r"\.[0-9]+", version):
            raise ValueError("PHP.net returned a release outside the requested branch")
        source = next(row for row in release["source"] if row["filename"] == f"php-{version}.tar.xz")
        if not re.fullmatch(r"[a-f0-9]{64}", source.get("sha256", "")):
            raise ValueError("PHP.net did not provide a source checksum")
        with_xdebug = major in xdebug_branches
        for target in targets:
            package = {
                "service": "php",
                "major": major,
                "version": version,
                "releaseDate": release["date"],
                "os": target["os"],
                "arch": target["arch"],
                "runner": target["runner"],
                "packager": php_packager_digest(windows=target["os"] == "windows"),
            }
            if target.get("engine") == "sdk":
                package.update(
                    windows_sdk_package(
                        windows,
                        major,
                        target,
                        sdk["release"],
                        {"redis": redis, **({"xdebug": xdebug} if with_xdebug else {})},
                        incompatible_releases(config, major),
                        cache,
                    )
                )
            elif target["os"] == "windows":
                php = windows_php_source(windows, major)
                # The package names each DLL it carries, and the catalogue repeats them.
                package.update(engine="vendor", version=php["version"], runner="windows-2025")
                package.update({name: release for name, (release, _) in dlls[major].items()})
                package["releaseDate"] = windows[major][f"nts-{php['abi']}-x64"]["mtime"]
                package["components"] = [
                    php,
                    *(
                        {"name": name, "version": release, **cache.source(url)}
                        for name, (release, url) in dlls[major].items()
                    ),
                ]
            else:
                os_name = "macos" if target["os"] == "darwin" else "linux"
                arch = "aarch64" if target["arch"] == "arm64" else "x86_64"
                tool = config["spc"]["assets"][f"spc-{os_name}-{arch}.tar.gz"]
                shared_extensions = [
                    name for name in config["shared_extensions"] if name != "xdebug" or with_xdebug
                ]
                incompatible = incompatible_releases(config, major)
                package.update(
                    engine="spc",
                    extensions=config["extensions"],
                    shared_extensions=shared_extensions,
                    incompatible=incompatible,
                    licenses=config["licenses"],
                    downgrades=config["downgrades"],
                )
                if with_xdebug:
                    package["xdebug"] = xdebug
                xdebug_url = f"https://xdebug.org/files/xdebug-{xdebug}.tgz"
                # SPC downloads each component naming an artifact from its planned
                # URL. It resolves Xdebug through PIE, which also takes pre-releases,
                # while Windows packages use the stable PECL release.
                package["components"] = [
                    {
                        "name": "php-src",
                        "artifact": "php-src",
                        "version": version,
                        "url": f"https://www.php.net/distributions/{source['filename']}",
                        "sha256": source["sha256"],
                    },
                    *(
                        [
                            {
                                "name": "xdebug",
                                "artifact": "ext-xdebug",
                                "version": xdebug,
                                **cache.source(xdebug_url),
                            }
                        ]
                        if with_xdebug
                        else []
                    ),
                    *fixed_sources,
                    {"name": "spc", "version": spc_version, **tool},
                    spc_source,
                    {
                        "name": "recipe",
                        # The license table decides whether a build may be published.
                        "sha256": digest(
                            {
                                "extensions": config["extensions"],
                                "shared_extensions": shared_extensions,
                                "incompatible": incompatible,
                                "licenses": config["licenses"],
                            }
                        ),
                    },
                ]
            for key in ["name", "artifact"]:
                values = [row[key] for row in package["components"] if key in row]
                if len(set(values)) != len(values):
                    raise ValueError(f"A source pinned in `spc.fixes` takes the {key} of another component")
            packages.append(planned(package))
            if package["engine"] == "spc":
                packages.append(planned(frankenphp_package(package, config["frankenphp"])))
            elif package["engine"] == "vendor":
                frankenphp = windows_frankenphp_package(
                    package,
                    windows,
                    config["frankenphp"],
                    {"frankenphp": frankenphp_release, "go": go, "dlls": thread_safe_dlls[major]},
                    cache,
                )
                packages.append(planned(frankenphp))
            elif package["engine"] == "sdk":
                frankenphp = windows_sdk_frankenphp_package(
                    package, config["frankenphp"], {"frankenphp": frankenphp_release, "go": go_arm64}, cache
                )
                packages.append(planned(frankenphp))
    identities = [package["id"] for package in packages]
    if len(set(identities)) != len(identities):
        raise ValueError("Two PHP packages share an identity: two targets build the same platform")
    return {"packages": packages, "supported": branches, "tools": ["php", "frankenphp"]}


# The MSVC toolset of each compiler windows.php.net names its builds after. The
# Arm64 runner carries Visual Studio 2026, which still installs the toolsets of
# Visual Studio 2019 and 2022 that the dependencies of older branches match.
WINDOWS_TOOLSETS = {"vs16": "14.29", "vs17": "14.44", "vs18": None}


def windows_sdk_package(windows, major, target, sdk_release, pecl, incompatible, cache):
    """The fields of a Windows package built from source with the PHP SDK.

    windows.php.net publishes no build for the target, so the package compiles
    the release its x64 build comes from, with the same compiler and the
    dependency series windows.php.net publishes for the architecture. Each
    PECL extension the x64 package adds as a DLL is compiled in the same tree,
    unless php.json records its release as failing on the branch.
    """
    php = windows_php_source(windows, major)
    abi = php["abi"]
    if abi not in WINDOWS_TOOLSETS:
        raise ValueError(f"No MSVC toolset known for the {abi} builds of PHP {major}")
    if not re.fullmatch(r"php-sdk-[0-9]+\.[0-9]+\.[0-9]+", sdk_release):
        raise ValueError("Invalid PHP SDK release in php.json")
    extensions = {name: release for name, release in pecl.items() if incompatible.get(name) != release}
    sdk_url = f"https://github.com/php/php-sdk-binary-tools/archive/refs/tags/{sdk_release}.zip"
    series = cache.source(windows_deps_series(major, abi, target["arch"]))
    # Each library ZIP is pinned here, so a ZIP replaced under its name changes the fingerprint.
    deps = windows_deps_packages(cache.content(series).read_text(), abi, target["arch"])
    return {
        "engine": "sdk",
        "version": php["version"],
        "runner": target["runner"],
        "abi": abi,
        "toolset": WINDOWS_TOOLSETS[abi],
        "releaseDate": windows[major][f"nts-{abi}-x64"]["mtime"],
        **extensions,
        "components": [
            windows_php_source_archive(windows, major),
            {"name": "php-sdk", "version": sdk_release, **cache.source(sdk_url)},
            {"name": "deps-series", "version": f"{major}-{abi}-{target['arch']}", **series},
            *({"name": f"dep-{name}", "version": name, **cache.source(url)} for name, url in deps.items()),
            *(
                {
                    "name": f"pecl-{name}",
                    "version": release,
                    **cache.source(f"https://pecl.php.net/get/{name}-{release}.tgz"),
                }
                for name, release in sorted(extensions.items())
            ),
        ],
    }


def planned(package):
    package.update(signing_fields(package["os"]))
    package["deps"] = fingerprint(package)
    package["id"] = identity(package)
    package["filename"] = archive_name(package, package["deps"])
    return package


def frankenphp_package(php, frankenphp):
    """The FrankenPHP of a branch and Unix target, from the recipe of its PHP package.

    `frankenphp` names the oldest FrankenPHP release the build accepts, the
    packages it builds in, whose absence FrankenPHP would only note with a tag,
    and the extensions of PHP it leaves out because SPC refuses them in a
    thread safe build.
    """
    if (
        not isinstance(frankenphp.get("minimum"), str)
        or version_key(frankenphp["minimum"]) is None
        or not all(
            isinstance(frankenphp.get(key), list)
            and all(isinstance(name, str) and name for name in frankenphp[key])
            for key in ["packages", "without"]
        )
    ):
        raise ValueError("php.json describes no valid FrankenPHP build")
    without = frankenphp["without"]
    if len(set(without)) != len(without) or not set(without) <= set(php["extensions"]):
        raise ValueError("FrankenPHP leaves out an extension its PHP does not build, or one twice")
    package = {key: value for key, value in php.items() if key not in ["deps", "id", "filename"]}
    components = []
    for component in php["components"]:
        if component["name"] == "recipe":
            component = {
                "name": "recipe",
                "sha256": digest({"php": component["sha256"], "frankenphp": frankenphp}),
            }
        components.append(dict(component))
    return package | {
        "service": "frankenphp",
        "frankenphp_minimum": frankenphp["minimum"],
        "packages": list(frankenphp["packages"]),
        "extensions": [name for name in php["extensions"] if name not in without],
        "without": list(without),
        "components": components,
    }


def windows_frankenphp_package(php, windows, frankenphp, sources, cache):
    """The FrankenPHP of a branch on Windows, linked to the thread-safe build of its PHP.

    windows.php.net builds the thread-safe and the non-thread-safe ZIP of a
    release from the same sources and dependency DLLs, so FrankenPHP serves the
    version and the extensions of the PHP package. `sources` holds the
    FrankenPHP release, the Go toolchain and the thread-safe PECL DLLs of the
    branch, keyed by extension name.
    """
    release = sources["frankenphp"]
    if not isinstance(frankenphp.get("minimum"), str) or version_key(frankenphp["minimum"]) is None:
        raise ValueError("php.json describes no valid FrankenPHP build")
    if version_key(release) is None or version_key(release) < version_key(frankenphp["minimum"]):
        raise ValueError(f"FrankenPHP {release} is older than the floor {frankenphp['minimum']}")
    major = php["major"]
    nts = windows_php_source(windows, major)
    thread_safe = windows_php_source(windows, major, thread_safe=True)
    if (thread_safe["version"], thread_safe["abi"]) != (php["version"], nts["abi"]):
        raise ValueError("The thread-safe Windows build differs from the PHP package")
    # windows.php.net and Xdebug can publish the thread-safe DLL of a PECL
    # release after the other one. FrankenPHP carries the thread-safe DLL of each
    # extension its PHP package carries, and leaves out, in `without`, those
    # whose DLL is not published yet, as publication compares the modules of both.
    dlls = {name: dll for name, dll in sources["dlls"].items() if name in php}
    if any(php[name] != version for name, (version, _) in dlls.items()):
        raise ValueError("A thread-safe PECL DLL is of another release than the PHP package's")
    package = {
        key: value
        for key, value in php.items()
        if key not in ["deps", "id", "filename", "components", *PECL_DLLS]
    }
    return package | {
        "service": "frankenphp",
        "engine": "go",
        "frankenphp": release,
        "without": [name for name in PECL_DLLS if name in php and name not in dlls],
        **{name: version for name, (version, _) in dlls.items()},
        "components": [
            {key: value for key, value in thread_safe.items() if key != "abi"},
            windows_devel_source(windows, major),
            *(
                {"name": name, "version": version, **cache.source(url)}
                for name, (version, url) in dlls.items()
            ),
            {
                "name": "frankenphp",
                "version": release,
                **cache.source(FRANKENPHP_SOURCE.format(version=release)),
            },
            sources["go"],
            {"name": "recipe", "sha256": digest({"tags": FRANKENPHP_WINDOWS_TAGS})},
        ],
    }


def windows_sdk_frankenphp_package(php, frankenphp, sources, cache):
    """The FrankenPHP of a branch on a Windows target its PHP is compiled for.

    The build compiles the thread-safe PHP from the same sources, dependency
    ZIPs and PECL releases as the PHP package, then FrankenPHP against it, so
    both carry the same version and extensions. `sources` holds the FrankenPHP
    release and the Go toolchain of the target's architecture.
    """
    release = sources["frankenphp"]
    if not isinstance(frankenphp.get("minimum"), str) or version_key(frankenphp["minimum"]) is None:
        raise ValueError("php.json describes no valid FrankenPHP build")
    if version_key(release) is None or version_key(release) < version_key(frankenphp["minimum"]):
        raise ValueError(f"FrankenPHP {release} is older than the floor {frankenphp['minimum']}")
    package = {
        key: value for key, value in php.items() if key not in ["deps", "id", "filename", "components"]
    }
    return package | {
        "service": "frankenphp",
        "frankenphp": release,
        "without": [],
        "components": [
            *php["components"],
            {
                "name": "frankenphp",
                "version": release,
                **cache.source(FRANKENPHP_SOURCE.format(version=release)),
            },
            sources["go"],
            {"name": "recipe", "sha256": digest({"tags": FRANKENPHP_WINDOWS_TAGS})},
        ],
    }


def spc_packages(package):
    if package["service"] == "frankenphp":
        sapis = ["frankenphp", *package["packages"]]
    else:
        sapis = ["php-cli", "php-fpm"]
    return [*sapis, *(f"ext-{name}" for name in package["extensions"] + package["shared_extensions"])]


def download_arguments(spc, package):
    return [
        str(spc),
        "download",
        "--for-packages=" + ",".join(spc_packages(package)),
        *(f"--custom-url={artifact}:{item['url']}" for artifact, item in pinned_artifacts(package).items()),
        "--without-suggests",
        # A failed source never falls back to a prebuilt library.
        "--source-only",
        # Declared mirrors are skipped: they can hold an older release than upstream.
        "--no-alt",
        "--retry=2",
    ]


# SPC exits with this code when a download site fails, after curl's own retries.
# ftp.gnu.org refuses connections for minutes at a time, so a failed download
# waits and runs again before the target gives up.
DOWNLOAD_ERROR = 75
DOWNLOAD_WAITS = (60, 180)
# The line SPC's output log carries for the artifact whose download failed.
FAILED_ARTIFACT = re.compile(r"^\s*Failed artifact: (\S+)\s*$", re.MULTILINE)


class SiteDown(subprocess.CalledProcessError):
    """A download whose site still failed after the waits, with the artifact SPC names."""

    def __init__(self, returncode, cmd, artifact):
        super().__init__(returncode, cmd)
        self.artifact = artifact


def spc_download(arguments, workspace, env, *, sleep=time.sleep):
    """Run an SPC download, again after each wait while a download site fails.

    Each attempt logs into its own directory under the workspace's `log`, so
    the artifact SPC names in the output log of the last one is the artifact
    that attempt could not download.
    """
    logs = Path(workspace) / "log" / "downloads"
    for wait in (*DOWNLOAD_WAITS, None):
        logs.mkdir(parents=True, exist_ok=True)
        attempt = tempfile.mkdtemp(prefix="attempt-", dir=logs)
        code = subprocess.run(arguments, cwd=workspace, env=env | {"SPC_LOGS_DIR": attempt}).returncode
        if code == 0:
            return
        if code != DOWNLOAD_ERROR:
            raise subprocess.CalledProcessError(code, arguments)
        if wait is None:
            raise SiteDown(code, arguments, failed_artifact(attempt))
        print(f"A download site failed, SPC downloads again in {wait} seconds", flush=True)
        sleep(wait)


def failed_artifact(logs):
    """The artifact SPC names in the failure it logged under `logs`, if any."""
    log = Path(logs) / "spc.output.log"
    names = FAILED_ARTIFACT.findall(log.read_text(errors="replace")) if log.is_file() else []
    return names[-1] if names else None


def shipped_sources(pinned, *records):
    """The archive the catalogue ships for each source, the first record naming it winning.

    Each record is the `sources` of a published package: every source SPC
    downloaded for it, with its version and the bytes upstream served, mirrored
    under their SHA-256 on binaries.fadogen.app. The `pinned` artifacts come
    from planned URLs and are left out, and so is any source without a version.
    """
    shipped = {}
    for record in records:
        for row in record or []:
            if not isinstance(row, dict):
                raise ValueError("Invalid published PHP source")
            name, version, url = row.get("name"), row.get("version"), row.get("url")
            if name in pinned or name == "spc-source" or version is None:
                continue
            key = SOURCE_KEY.fullmatch(url.removeprefix(MIRROR)) if isinstance(url, str) else None
            if (
                not isinstance(name, str)
                or not isinstance(version, str)
                or key is None
                or key[1] != row.get("sha256")
            ):
                raise ValueError(f"Published PHP source {name} is not a mirrored archive")
            shipped.setdefault(name, {"name": name, "version": version, "sha256": key[1], "url": url})
    return shipped


def replaceable_source(spc, name, workspace, env):
    """Whether SPC downloads `name` as an archive the catalogue can stand in for.

    A Git tree, a download SPC programs itself, or a name this SPC does not
    declare as its own artifact is not.
    """
    info = subprocess.run(
        [str(spc), "dev:info", name, "--json"], cwd=workspace, env=env, capture_output=True, text=True
    )
    if info.returncode != 0:
        return False
    declared = json_document(info.stdout)
    artifact = declared.get("artifact")
    if declared.get("name") != name or declared.get("artifact_name") not in [None, name]:
        return False
    source = artifact.get("source") if isinstance(artifact, dict) else None
    return isinstance(source, dict) and source.get("type") not in [None, "git", "custom"]


def download_sources(arguments, spc, workspace, env, shipped, *, sleep=time.sleep):
    """Download from upstream, taking a source whose site stays down from the catalogue.

    When SPC still fails after its waits, the artifact it names as failed
    comes from the archive the catalogue ships for it through a custom URL,
    if the catalogue ships one and SPC downloads it as an archive, and the
    download runs again, the other sources still from upstream. SPC stops at
    the first source that fails, so a second site down costs another round.
    Returns the shipped rows taken, by name.
    """
    workspace = Path(workspace)
    taken = {}
    while True:
        redirects = [f"--custom-url={name}:{row['url']}" for name, row in sorted(taken.items())]
        try:
            spc_download([*arguments, *redirects], workspace, env, sleep=sleep)
            break
        except SiteDown as error:
            name = error.artifact
            if (
                name is None
                or name in taken
                or name not in shipped
                or not replaceable_source(spc, name, workspace, env)
            ):
                raise
            taken[name] = shipped[name]
            print(f"The site of {name} failed: the download takes it from the catalogue", flush=True)
    record_versions(workspace / "downloads", taken, "the archive the catalogue ships")
    for name, row in sorted(taken.items()):
        print(
            f"::warning::The site of {name} failed: SPC took {name} {row['version']} "
            f"from {row['url']}, the archive the catalogue ships",
            flush=True,
        )
    return taken


def record_versions(downloads, rows, origin):
    """Check each source SPC downloaded from a custom URL and lock the version of its row.

    SPC locks no version for a custom URL. `rows` gives the URL, checksum and
    version of each source by artifact: a source taken from the catalogue
    ships the version upstream's download locked for the same bytes, and a
    pinned source the version its plan names. Returns `rows`.
    """
    if not rows:
        return {}
    downloads = Path(downloads).resolve()
    cache = read_json(downloads / ".cache.json")
    for name, row in rows.items():
        entry = (cache.get(name) or {}).get("source")
        if (
            not isinstance(entry, dict)
            or entry.get("cache_type") != "archive"
            or entry.get("config") != {"url": row["url"]}
            or entry.get("version") is not None
        ):
            raise ValueError(f"SPC did not download {name} from {origin}")
        path = (downloads / str(entry.get("filename"))).resolve()
        if not path.is_relative_to(downloads) or not path.is_file() or file_digest(path) != row["sha256"]:
            raise ValueError(f"Downloaded {name} differs from {origin}")
        entry["version"] = row["version"]
    write_json(downloads / ".cache.json", cache)
    return rows


def release_arguments(spc, names):
    return [
        str(spc),
        "download",
        ",".join(f"ext-{name}" for name in names),
        "--source-only",
        "--no-alt",
        "--retry=2",
    ]


def extension_releases(spc, names, workspace, env):
    """The release SPC resolves for each named extension today.

    SPC downloads their sources alone, apart from the build's, and its lock
    names each release as the build's own download would.
    """
    if not names:
        return {}
    downloads = Path(workspace).resolve() / "releases"
    if downloads.exists():
        shutil.rmtree(downloads)
    spc_download(release_arguments(spc, names), workspace, env | {"DOWNLOAD_PATH": str(downloads)})
    locked = {
        name: entry.get("version") for name, kind, _, entry in download_lock(downloads) if kind == "source"
    }
    releases = {}
    for name in names:
        release = locked.get(f"ext-{name}")
        if not isinstance(release, str):
            raise ValueError(f"SPC locked no release of ext-{name}")
        releases[name] = release
    return releases


def withheld_extensions(incompatible, releases):
    """The extensions a build leaves out, those still at the release recorded as failing."""
    withheld = {}
    for name, release in incompatible.items():
        if releases[name] == release:
            withheld[name] = release
        else:
            print(
                f"ext-{name} {releases[name]} follows the incompatible {release}: the build compiles it",
                flush=True,
            )
    return withheld


def go_download_arguments(spc):
    # The Go toolchain FrankenPHP builds with, which a build without downloads
    # must find already there. SPC publishes it only as a binary, from go.dev,
    # so it cannot join the download of sources.
    return [str(spc), "download", "go-xcaddy", "--binary-only", "--no-alt", "--retry=2"]


def toolchain_download_arguments(spc):
    # Zig's compiler runtime, built and linked on Linux. SPC resolves its archive
    # from the installed Zig, so it downloads after the doctor installs Zig.
    return [str(spc), "download", "llvm-compiler-rt", "--source-only", "--no-alt", "--retry=2"]


def doctor_arguments(spc):
    # System changes are confined to disposable GitHub runners. Local qualification
    # never installs compiler prerequisites implicitly.
    fix = "--auto-fix" if os.environ.get("GITHUB_ACTIONS") == "true" else "--auto-fix=never"
    return [str(spc), "doctor", fix]


def download_lock(downloads):
    downloads = Path(downloads).resolve()
    cache = read_json(downloads / ".cache.json")
    if not isinstance(cache, dict) or not cache:
        raise ValueError("SPC did not produce a download lock")
    entries = []
    for name, record in sorted(cache.items()):
        if not isinstance(record, dict):
            raise ValueError(f"SPC lock entry {name} is malformed")
        if record.get("source") is not None:
            entries.append((name, "source", None, record["source"]))
        binaries = record.get("binary") or {}
        if not isinstance(binaries, dict):
            raise ValueError(f"SPC lock entry {name} is malformed")
        for platform, entry in sorted(binaries.items()):
            entries.append((name, "binary", platform, entry))
    for name, kind, platform, entry in entries:
        if (
            not isinstance(entry, dict)
            or entry.get("lock_type") != kind
            or (kind == "binary" and entry.get("platform") != platform)
        ):
            raise ValueError(f"SPC lock entry {name} is malformed")
    return entries


def source_snapshot(downloads):
    downloads = Path(downloads).resolve()
    sources = []
    for name, kind, _, entry in download_lock(downloads):
        path = (downloads / (entry.get("filename") or entry.get("dirname") or "")).resolve()
        if not path.is_relative_to(downloads) or path == downloads:
            raise ValueError("SPC lock points outside its downloads directory")
        if entry["cache_type"] in ["archive", "file"]:
            if hashlib.sha1(path.read_bytes()).hexdigest() != entry.get("hash"):
                raise ValueError(f"SPC lock does not describe the downloaded {name}")
            checksum = file_digest(path)
        elif entry["cache_type"] == "git":
            if run(
                [
                    "git",
                    "-C",
                    path,
                    "status",
                    "--porcelain",
                    "--untracked-files=all",
                    "--ignore-submodules=none",
                ]
            ).strip():
                raise ValueError("SPC Git source differs from its committed tree")
            commit = run(["git", "-C", path, "rev-parse", "HEAD"]).strip()
            if commit != entry.get("hash"):
                raise ValueError(f"SPC lock does not describe the downloaded {name}")
            checksum = digest({"commit": commit})
        else:
            raise ValueError("SPC download must be an archive, a file or a committed Git tree")
        version = entry.get("version")
        if version is not None and not isinstance(version, str):
            raise ValueError(f"SPC lock entry {name} has an invalid version")
        sources.append({"name": name, "kind": kind, "version": version, "sha256": checksum})
    return sources


def json_document(text):
    """Parse the JSON document a command prints after its log lines."""
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.startswith("{"):
            return json.loads("".join(lines[index:]))
    raise ValueError("Command printed no JSON document")


def declared_artifacts(spc, names, workspace, env):
    declared = {}
    for name in names:
        info = json_document(run([spc, "dev:info", name, "--json"], cwd=workspace, env=env))
        if (
            info.get("name") != name
            or info.get("artifact_name") not in [None, name]
            or not isinstance(info.get("artifact"), dict)
        ):
            raise ValueError(f"SPC declares no artifact named {name}")
        declared[name] = info["artifact"]
    return declared


def custom_download(config):
    return config == "custom" or (isinstance(config, dict) and config.get("type") == "custom")


def check_provenance(package, lock, declared, taken=None):
    """Accept only downloads from the primary location SPC declares for each artifact.

    Each artifact the plan pins comes from its planned URL, and each source in
    `taken` from the archive the catalogue ships for it.
    """
    downloaded = {name for name, kind, _, _ in lock if kind == "source"}
    pinned = {artifact: item["url"] for artifact, item in pinned_artifacts(package, downloaded).items()}
    planned = pinned | {name: row["url"] for name, row in (taken or {}).items()}
    for name, kind, platform, entry in lock:
        config = entry.get("config")
        if name in planned:
            if kind != "source" or entry["cache_type"] != "archive" or config != {"url": planned[name]}:
                raise ValueError(f"SPC did not download {name} from its planned URL")
            continue
        if kind == "binary" and name not in HOST_TOOLS:
            raise ValueError(f"SPC took a prebuilt {name} instead of compiling its source")
        artifact = declared[name]
        expected, mirror = artifact.get(kind), artifact.get(f"{kind}-mirror")
        if kind == "binary":
            # A custom binary, such as the Go toolchain, is declared once for every platform.
            expected = expected.get(platform) if isinstance(expected, dict) else expected
            mirror = mirror.get(platform) if isinstance(mirror, dict) else None
        if expected is None:
            raise ValueError(f"SPC declares no {kind} for {name}")
        if mirror is not None and config == mirror:
            raise ValueError(f"SPC downloaded {name} from a mirror instead of upstream")
        if not custom_download(expected) and config != expected:
            raise ValueError(f"SPC downloaded {name} from a location it does not declare")
    missing = set(pinned) - downloaded
    if missing:
        raise ValueError("SPC did not download " + ", ".join(sorted(missing)))


def resolved_package(package, sources, withheld):
    """The planned package as prepared: its source snapshot and the extensions it leaves out."""
    if not sources or not isinstance(sources, list):
        raise ValueError("Missing PHP source snapshot")
    if not isinstance(withheld, dict) or any(
        package["incompatible"].get(name) != release for name, release in withheld.items()
    ):
        raise ValueError("PHP leaves out an extension release php.json does not record as incompatible")
    keys = set()
    for source in sources:
        key = (source.get("name"), source.get("kind"))
        version = source.get("version")
        if (
            not isinstance(key[0], str)
            or key[1] not in ["source", "binary"]
            or key in keys
            or not (version is None or isinstance(version, str))
            or not re.fullmatch(r"[a-f0-9]{64}", source.get("sha256", ""))
        ):
            raise ValueError("Invalid or duplicate PHP source fingerprint")
        keys.add(key)
    resolved = package | {
        "extensions": [name for name in package["extensions"] if name not in withheld],
        "withheld": withheld,
        "sources": sources,
        "deps": digest({"base": fingerprint(package), "withheld": withheld, "sources": sources}),
    }
    if package["service"] == "frankenphp":
        resolved["frankenphp"] = frankenphp_release(package, sources)
    return resolved


def frankenphp_release(package, sources):
    """The FrankenPHP release SPC downloaded, refused below the floor php.json sets."""
    found = [row["version"] for row in sources if row["name"] == "frankenphp" and row["kind"] == "source"]
    release = found[0].removeprefix("v") if len(found) == 1 and isinstance(found[0], str) else None
    if release is None or version_key(release) is None:
        raise ValueError("SPC locked no FrankenPHP release")
    if version_key(release) < version_key(package["frankenphp_minimum"]):
        raise ValueError(f"FrankenPHP {release} is older than the floor {package['frankenphp_minimum']}")
    return release


def environment(package, *, github_token):
    result = {
        key: value for key, value in os.environ.items() if key not in TOKEN_VARIABLES | TOOLCHAIN_VARIABLES
    }
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if github_token and token:
        result["GITHUB_TOKEN"] = token
    if package["os"] == "linux":
        result["SPC_TARGET"] = LINUX_TARGETS[package["arch"]]
        result["SPC_EXTRA_PHP_VARS"] = LINUX_CONFIGURE_VARIABLES
    if package["service"] == "frankenphp":
        result["SPC_CMD_VAR_FRANKENPHP_XCADDY_MODULES"] = FRANKENPHP_XCADDY_MODULES
        result["SPC_CMD_VAR_FRANKENPHP_GO_TAGS"] = FRANKENPHP_GO_TAGS
    if SPC_REGISTRY.is_file():
        result["SPC_REGISTRIES"] = str(SPC_REGISTRY)
    return result


def version_key(version):
    """An ordering key for a locked version, or None when it holds no number."""
    match = VERSION.fullmatch(version)
    if not match:
        return None
    numbers = [int(part) for part in re.split(r"[._-]", match[1])]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    tag = (match[2] or "").lower()
    tag = {"a": "alpha", "b": "beta"}.get(tag, tag)
    # A release sorts after each of its pre-releases.
    rank = PRERELEASES.index(tag) if tag else len(PRERELEASES)
    return tuple(numbers), rank, int(match[3] or 0)


def check_downgrades(package, lock, sources, published):
    """Refuse an artifact older than the one the target's published package was built from.

    Git artifacts carry no comparable version, whether SPC clones the artifact
    now or cloned it for the published package. A downgrade passes only when
    `downgrades` in php.json names the artifact with that exact version.
    """
    git = {name for name, _, _, entry in lock if entry.get("cache_type") == "git"}
    previous = {
        entry["name"]: entry["version"]
        for entry in published or []
        if isinstance(entry, dict) and isinstance(entry.get("version"), str)
    }
    for source in sources:
        name, version = source["name"], source["version"]
        if source["kind"] != "source" or name in git or version is None or name not in previous:
            continue
        if GIT_SNAPSHOT.fullmatch(previous[name]):
            continue
        if version == previous[name] or package["downgrades"].get(name) == version:
            continue
        old, new = version_key(previous[name]), version_key(version)
        if old is None or new is None:
            raise ValueError(f"Cannot order {name} {version} after the published {previous[name]}")
        if new < old:
            raise ValueError(
                f"{name} {version} is older than the published {previous[name]}: "
                "name it in the downgrades of php.json to accept it"
            )


def prepare(package, workspace, cache, published=None, sibling=None):
    """Download and check the target's inputs, then describe them as a snapshot.

    An extension SPC still resolves at a release php.json records as
    incompatible with the branch is left out of the download and the build.
    `published` lists the sources of the package the target currently serves,
    and `sibling` those of the other compiled service on the same branch and
    target: a source whose site stays down comes from one of their archives.
    """
    if package["packager"] != php_packager_digest():
        raise ValueError("PHP recipe changed after planning")
    workspace = Path(workspace).resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    tool = next(row for row in package["components"] if row["name"] == "spc")
    archive = Downloader(cache).fetch(tool["url"], tool["sha256"])
    with tarfile.open(archive) as tar:
        if tar.getnames() != ["spc"]:
            raise ValueError("SPC release archive has an unexpected layout")
        tar.extractall(workspace, filter="data")
    source = next(row for row in package["components"] if row["name"] == "spc-source")
    extract_bundled_licenses(
        Downloader(cache).fetch(source["url"], source["sha256"]), workspace / "spc-licenses"
    )
    spc = workspace / "spc"
    if not re.search(rf"(?<![\w.]){re.escape(tool['version'])}(?![\w.])", run([spc, "--version"])):
        raise ValueError("SPC version differs from its pinned release")
    # GitHub's API rate limit needs the token, but SPC also sends it to some
    # other hosts, compiler-rt's among them, so only these commands get it.
    authenticated = environment(package, github_token=True)
    anonymous = environment(package, github_token=False)
    # The doctor installs Zig and pkg-config into the workspace from SPC's
    # recipes; they are downloads like any source and enter the snapshot.
    subprocess.run(doctor_arguments(spc), cwd=workspace, env=authenticated, check=True)
    incompatible = package["incompatible"]
    releases = extension_releases(spc, list(incompatible), workspace, authenticated)
    withheld = withheld_extensions(incompatible, releases)
    built = [name for name in package["extensions"] if name not in withheld]
    pinned = pinned_artifacts(package)
    taken = download_sources(
        download_arguments(spc, package | {"extensions": built}),
        spc,
        workspace,
        authenticated,
        shipped_sources(set(pinned), published, sibling),
    )
    if package["service"] == "frankenphp":
        spc_download(go_download_arguments(spc), workspace, anonymous)
    if package["os"] == "linux":
        spc_download(toolchain_download_arguments(spc), workspace, anonymous)
    downloaded = {name for name, kind, _, _ in download_lock(workspace / "downloads") if kind == "source"}
    record_versions(workspace / "downloads", pinned_artifacts(package, downloaded), "its planned URL")
    lock = download_lock(workspace / "downloads")
    names = sorted({name for name, *_ in lock} - set(pinned))
    check_provenance(package, lock, declared_artifacts(spc, names, workspace, anonymous), taken)
    sources = source_snapshot(workspace / "downloads")
    check_downgrades(package, lock, sources, published)
    check_pinned_sources(package, sources)
    return resolved_package(package, sources, withheld)


def extract_bundled_licenses(archive, destination):
    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(parents=True)
    with tarfile.open(archive) as tar:
        for member in tar.getmembers():
            match = BUNDLED_LICENSES.fullmatch(member.name)
            if match and member.isfile():
                (destination / match.group(1)).write_bytes(tar.extractfile(member).read())
    if not any(destination.iterdir()):
        raise ValueError("SPC source carries no bundled license text")


def complete_licenses(spc, workspace, env):
    """Add the license texts SPC bundles and refuse an artifact left without one.

    SPC 3.0.1 resolves a bundled text, declared as `@/name.txt`, to a path inside
    its phar that it then treats as relative, so it skips the text with a warning.
    """
    directory = workspace / "buildroot/license"
    artifacts = read_json(directory / "SUMMARY.json").get("artifacts")
    if not isinstance(artifacts, dict) or not artifacts:
        raise ValueError("SPC dumped no license summary")
    for name in sorted(artifacts):
        if any(directory.glob(f"{glob.escape(name)}_LICENSE*.txt")):
            continue
        metadata = declared_artifacts(spc, [name], workspace, env)[name].get("metadata") or {}
        files = metadata.get("license-files") or []
        files = [files] if isinstance(files, str) else files
        for index, declared in enumerate(files):
            bundled = workspace / "spc-licenses" / declared.removeprefix("@/")
            if not declared.startswith("@/") or not bundled.is_file():
                raise ValueError(f"SPC found no license text {declared} for {name}")
            suffix = "" if len(files) == 1 else f"_{index}"
            shutil.copyfile(bundled, directory / f"{name}_LICENSE{suffix}.txt")
        if not files:
            raise ValueError(f"SPC declares no license text for {name}")


def combinable_with_php(expression):
    """Whether a license expression leaves PHP a term it can be combined with.

    An expression is refused when each of its top level alternatives names a GPL
    or AGPL license outside the GCC runtime exception. A nested alternative is
    read as a whole, which can only refuse more.
    """
    tokens = re.findall(r"[()]|[^\s()]+", expression)
    alternatives, current, depth = [], [], 0
    for token in tokens:
        depth += {"(": 1, ")": -1}.get(token, 0)
        if depth == 0 and token.upper() == "OR":
            alternatives.append(current)
            current = []
        else:
            current.append(token)
    alternatives.append(current)

    def strong(terms):
        for index, term in enumerate(terms):
            clause = terms[index + 1 : index + 3]
            exempt = (
                len(clause) == 2 and clause[0] == "WITH" and clause[1].lower().startswith("gcc-exception-")
            )
            if STRONG_COPYLEFT.fullmatch(term) and not exempt:
                return True
        return False

    return not all(strong(terms) for terms in alternatives)


def check_licenses(package, workspace):
    """Name the license of every source artifact and refuse one PHP cannot ship.

    SPC's summary gives the license it declares. Where it declares none, or
    `Custom`, the license comes from php.json.
    """
    artifacts = read_json(Path(workspace) / "buildroot/license/SUMMARY.json").get("artifacts")
    if not isinstance(artifacts, dict):
        raise ValueError("SPC dumped no license summary")
    licenses = {}
    for source in package["sources"]:
        name = source["name"]
        if source["kind"] != "source":
            continue
        if not isinstance(artifacts.get(name), dict):
            raise ValueError(f"SPC dumped no license for {name}")
        expression = artifacts[name].get("license")
        if expression in [None, "Custom"]:
            expression = package["licenses"].get(name)
        if not isinstance(expression, str) or not expression.strip():
            raise ValueError(f"No license is known for {name}: declare it in php.json")
        if not combinable_with_php(expression):
            raise ValueError(f"{name} is licensed under {expression}, which PHP cannot be combined with")
        licenses[name] = expression
    return licenses


def checked_out_files(tree):
    """The files Git checks out in a tree, those of its submodules included.

    SPC initializes only the submodules a source names. Another submodule stays
    an empty directory that the build cannot read, so it is left out, and one
    holding files Git did not check out is refused.
    """
    names = []
    for entry in run(["git", "-C", tree, "ls-files", "-z", "--stage", "--recurse-submodules"]).split("\0"):
        if not entry:
            continue
        details, name = entry.split("\t", 1)
        if details.split(" ", 1)[0] != "160000":
            names.append(name)
            continue
        path = tree / name
        if path.is_symlink() or (path.exists() and (not path.is_dir() or any(path.iterdir()))):
            raise ValueError(f"Git tree {tree.name} holds files Git did not check out in submodule {name}")
    return sorted(names)


def tree_archive(tree, prefix, destination):
    """Write a reproducible tar.gz of the files Git checks out in a tree.

    Submodule files are included. Entries are sorted, owned by root, dated at
    the epoch and either executable or not, so the same tree yields the same
    bytes with the same zlib.
    """
    tree = Path(tree)
    names = checked_out_files(tree)
    if not names:
        raise ValueError(f"Git tree {tree.name} tracks no file")
    with (
        destination.open("wb") as raw,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=9, mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as tar,
    ):
        for name in names:
            path = tree / name
            status = path.lstat()
            info = tarfile.TarInfo(f"{prefix}/{name}")
            if stat.S_ISLNK(status.st_mode):
                info.type, info.linkname, info.mode = tarfile.SYMTYPE, os.readlink(path), 0o777
                tar.addfile(info)
            elif stat.S_ISREG(status.st_mode):
                info.size, info.mode = status.st_size, 0o755 if status.st_mode & 0o111 else 0o644
                with path.open("rb") as stream:
                    tar.addfile(info, stream)
            else:
                raise ValueError(f"Git tree {tree.name} holds an unsupported file: {name}")
    return destination


def corresponding_sources(package, workspace, cache):
    """Gather the complete input of the build under its content-addressed keys.

    Every source artifact SPC downloaded, a Git tree as a reproducible archive,
    and SPC's own source at its release tag. Prebuilt host tools are not linked
    into PHP and are left out. Each file lands in `corresponding/` at the path of
    its key on binaries.fadogen.app.
    """
    workspace = Path(workspace).resolve()
    downloads, directory = workspace / "downloads", workspace / "corresponding"
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir()
    entries = []

    def add(name, version, path, file):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", file):
            raise ValueError(f"No usable file name for the {name} source: {file}")
        entry = {"name": name, "version": version, "file": file, "sha256": file_digest(path)}
        destination = directory / source_key(entry)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)
        entries.append(entry)

    with tempfile.TemporaryDirectory() as temporary:
        for name, kind, _, entry in download_lock(downloads):
            if kind != "source":
                continue
            version = entry.get("version")
            if entry["cache_type"] == "git":
                root = f"{name}-{entry['hash'][:12]}"
                path = tree_archive(downloads / entry["dirname"], root, Path(temporary) / f"{root}.tar.gz")
            else:
                path = downloads / entry["filename"]
            add(name, version, path, path.name)
    spc = next(row for row in package["components"] if row["name"] == "spc-source")
    add(
        "spc-source",
        spc["version"],
        Downloader(cache).fetch(spc["url"], spc["sha256"]),
        file_name(spc["url"]),
    )
    return entries


def validate_corresponding_sources(entries):
    if not isinstance(entries, list) or not entries:
        raise ValueError("PHP receipt names no corresponding source")
    keys = set()
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"name", "version", "file", "sha256"}
            or not isinstance(entry["name"], str)
            or not (entry["version"] is None or isinstance(entry["version"], str))
            or not isinstance(entry["file"], str)
            or not isinstance(entry["sha256"], str)
            or not SOURCE_KEY.fullmatch(source_key(entry))
            or source_key(entry) in keys
        ):
            raise ValueError(f"Invalid or duplicate PHP corresponding source: {entry}")
        keys.add(source_key(entry))
    if not {"php-src", "spc-source"} <= {entry["name"] for entry in entries}:
        raise ValueError("PHP corresponding sources omit PHP or SPC")


def stage_sources(receipt, workspace, destination, published):
    """Copy the corresponding sources the bucket lacks to where the workflow collects them.

    `published` tells whether the bucket already serves a key.
    """
    validate_corresponding_sources(receipt.get("corresponding_sources"))
    gathered, destination = Path(workspace).resolve() / "corresponding", Path(destination)
    staged = []
    for entry in receipt["corresponding_sources"]:
        key = source_key(entry)
        if published(key):
            continue
        if file_digest(gathered / key) != entry["sha256"]:
            raise ValueError(f"Corresponding source changed after the build: {key}")
        (destination / key).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(gathered / key, destination / key)
        staged.append(key)
    return staged


def recipe_commit():
    """The fadogen-binaries commit whose recipe built the archive."""
    commit = (
        os.environ.get("GITHUB_SHA") or run(["git", "-C", Path(__file__).parent, "rev-parse", "HEAD"]).strip()
    )
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ValueError("Cannot name the commit of the build recipe")
    return commit


def check_pinned_sources(package, sources):
    downloaded = {row["name"]: row["sha256"] for row in sources if row["kind"] == "source"}
    for artifact, item in pinned_artifacts(package, set(downloaded)).items():
        if downloaded.get(artifact) != item["sha256"]:
            raise ValueError(f"Downloaded {item['name']} differs from its planned checksum")


def build_arguments(spc, package):
    if package["service"] == "frankenphp":
        sapis = ["--build-frankenphp", "--enable-zts", "--with-packages=" + ",".join(package["packages"])]
    else:
        sapis = ["--build-cli", "--build-fpm"]
    return [
        str(spc),
        "build:php",
        ",".join(package["extensions"]),
        *sapis,
        *(
            ["--build-shared=" + ",".join(package["shared_extensions"])]
            if package["shared_extensions"]
            else []
        ),
        # Compilation reads only the prepared snapshot.
        "--no-download",
    ]


def license_arguments(spc, package):
    toolchain = ["llvm-compiler-rt"] if package["os"] == "linux" else []
    return [
        str(spc),
        "dump-license",
        "--for-packages=" + ",".join(spc_packages(package) + toolchain),
        "--without-suggests",
    ]


def build_native(package, workspace, output, cache, *, signing_identity="-", keychain=None):
    if package["packager"] != php_packager_digest():
        raise ValueError("PHP packager changed after planning")
    workspace, output = Path(workspace).resolve(), Path(output).resolve()
    if source_snapshot(workspace / "downloads") != package["sources"]:
        raise ValueError("PHP source bytes changed after preparation")
    # Gathered before compilation can touch a Git tree.
    sources = corresponding_sources(package, workspace, cache)
    spc = workspace / "spc"
    env = environment(package, github_token=False)
    subprocess.run(build_arguments(spc, package), cwd=workspace, env=env, check=True)
    subprocess.run(license_arguments(spc, package), cwd=workspace, env=env, check=True)
    complete_licenses(spc, workspace, env)
    check_licenses(package, workspace)
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as temporary:
        root = Path(temporary)
        names = [("frankenphp", "frankenphp")]
        if package["service"] == "php":
            names = [("php", "php-cli"), ("php-fpm", "php-fpm")]
        executables = []
        for old, new in names:
            shutil.copy2(workspace / "buildroot/bin" / old, root / new)
            executables.append(root / new)
        modules = sorted((workspace / "buildroot/modules").glob("*.so"))
        if sorted(path.stem for path in modules) != sorted(package["shared_extensions"]):
            raise ValueError("SPC built a different set of shared PHP extensions")
        extensions = root / "extensions"
        extensions.mkdir()
        for source in modules:
            shutil.copy2(source, extensions / source.name)
        shutil.copytree(workspace / "buildroot/license", root / "license")
        if package["service"] == "frankenphp":
            go_licenses(workspace, root / "frankenphp", root / "license/go")
        if package["os"] == "linux":
            relocate_elf(root, {}, package["arch"])
        write_json(
            root / "PROVENANCE.json",
            package | {"recipe_commit": recipe_commit(), "corresponding_sources": sources},
        )
        if package["os"] == "darwin":
            sign_macho(root, signing_identity, keychain)
            entitlements = Path(__file__).parent.parent / "entitlements-php.plist"
            for binary in executables:
                arguments = [
                    "codesign",
                    "--force",
                    "--sign",
                    signing_identity,
                    "--entitlements",
                    entitlements,
                ]
                arguments += (
                    ["--timestamp=none"]
                    if signing_identity == "-"
                    else ["--timestamp", "--options", "runtime"]
                )
                if keychain:
                    arguments += ["--keychain", keychain]
                run([*arguments, binary])
            for binary in binary_files(root, MACHO):
                run(["codesign", "--verify", "--strict", binary])
        archive = output / package["filename"]
        create_archive(root, archive, ".")
    return finish_archive(package, archive) | {"corresponding_sources": sources}


def go_escaped(text):
    """A module path or version with its upper case letters escaped as Go escapes them."""
    return re.sub(r"[A-Z]", lambda match: "!" + match[0].lower(), text)


def go_module_directory(cache, path, version):
    """Where Go's module cache keeps a module."""
    return cache / f"{go_escaped(path)}@{go_escaped(version)}"


def go_source(path, version):
    """Where the exact source of a module, or of Go itself, can be downloaded."""
    if path == "go":
        return f"https://go.dev/dl/{version}.src.tar.gz"
    return f"https://proxy.golang.org/{go_escaped(path)}/@v/{go_escaped(version)}.zip"


def go_modules(report):
    """The modules `go version -m` names, each as the path and version Go built from.

    A module replaced by a local directory is FrankenPHP's own source, whose
    license SPC already dumps, and is left out.
    """
    modules, current = [], None
    for line in report.splitlines():
        fields = line.strip().split("\t")
        if fields[0] == "dep" and len(fields) >= 3:
            current = (fields[1], fields[2])
            modules.append(current)
        elif fields[0] == "=>" and current is not None:
            modules.remove(current)
            if len(fields) >= 3 and not fields[1].startswith(("/", ".")):
                modules.append((fields[1], fields[2]))
            current = None
        else:
            current = None
    if not modules:
        raise ValueError("Go names no module in the FrankenPHP binary")
    return sorted(set(modules))


def go_licenses(workspace, binary, destination):
    """Copy the license texts of Go and of every module linked into the binary.

    The modules are read from the binary itself, and their texts from the module
    cache xcaddy filled during the build. A module without a license text, or
    under a GNU license, is refused. `SOURCES.txt` names where the exact source
    of each one can be downloaded, which the MPL asks of a binary.
    """
    roots = list(Path(workspace).glob("pkgroot/*/go-xcaddy"))
    if len(roots) != 1:
        raise ValueError("SPC installed no single Go toolchain")
    return go_module_licenses(roots[0], roots[0] / "go/pkg/mod", binary, destination)


def go_executable(goroot):
    """The `go` command of a toolchain. Windows looks a command up in the PATH of the caller."""
    return Path(goroot) / "bin" / ("go.exe" if os.name == "nt" else "go")


def go_module_licenses(goroot, cache, binary, destination):
    """Copy the license texts of Go and of the modules of `binary` from the module `cache`."""
    env = os.environ | {"GOTOOLCHAIN": "local", "GOENV": "off", "GOROOT": str(goroot)}
    report = run([go_executable(goroot), "version", "-m", binary], env=env)
    match = re.match(r"[^\n]*: (go[0-9][0-9A-Za-z.+-]*)\r?\n", report)
    if not match:
        raise ValueError("Go names no toolchain in the FrankenPHP binary")
    entries = [("go", match[1], goroot)]
    entries += [
        (path, version, go_module_directory(cache, path, version)) for path, version in go_modules(report)
    ]
    for path, version, directory in entries:
        files = (
            sorted(
                item
                for item in directory.iterdir()
                if item.is_file() and GO_LICENSE_FILE.fullmatch(item.name)
            )
            if directory.is_dir()
            else []
        )
        if not files:
            raise ValueError(f"Go module {path}@{version} carries no license text")
        target = destination / f"{path}@{version}"
        target.mkdir(parents=True)
        for file in files:
            text = file.read_text(errors="replace")
            if GO_GNU_LICENSE.search(text):
                raise ValueError(
                    f"Go module {path}@{version} is under a GNU license, which FrankenPHP cannot carry"
                )
            shutil.copyfile(file, target / file.name)
    (destination / "SOURCES.txt").write_text(
        "".join(f"{path}@{version} {go_source(path, version)}\n" for path, version, _ in entries)
    )
    return [f"{path}@{version}" for path, version, _ in entries]


def finish_archive(package, archive):
    checksum = file_digest(archive)
    archive = archive.rename(archive.parent / archive_name(package, checksum))
    return package | {"filename": archive.name, "sha256": checksum, "bytes": archive.stat().st_size}


def extract_windows_zip(path, root):
    """Extract a ZIP of windows.php.net or a PECL release below `root`, refused if it escapes it."""
    with zipfile.ZipFile(path) as archive:
        for member in archive.infolist():
            name = PurePosixPath(member.filename)
            if name.is_absolute() or ".." in name.parts or "\\" in member.filename or ":" in member.filename:
                raise ValueError("Windows PHP archive escapes its root")
        archive.extractall(root)
    return root


def single_directory(root):
    """The one directory an archive extracted below `root`."""
    entries = list(Path(root).iterdir())
    if len(entries) != 1 or not entries[0].is_dir():
        raise ValueError(f"{root} holds no single directory")
    return entries[0]


def add_pecl_dlls(extensions, sources):
    """Copy the PECL DLLs a Windows package names into its `ext` directory."""
    if "xdebug" in sources:
        shutil.copyfile(sources["xdebug"], extensions / "php_xdebug.dll")
    if "redis" in sources:
        with zipfile.ZipFile(sources["redis"]) as archive:
            matches = [name for name in archive.namelist() if Path(name).name == "php_redis.dll"]
            if len(matches) != 1:
                raise ValueError("Redis extension archive must contain exactly one DLL")
            (extensions / "php_redis.dll").write_bytes(archive.read(matches[0]))


def write_windows_zip(root, base, archive):
    """Write the files below `root` into `archive`, named from `base`, with fixed dates."""
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zipped:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                info = zipfile.ZipInfo(str(path.relative_to(base)).replace("\\", "/"), (1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                zipped.writestr(info, path.read_bytes())


def build_windows(package, output, cache, workspace=".cache/php-build"):
    if package["packager"] != php_packager_digest(windows=True):
        raise ValueError("PHP packager changed after planning")
    if package["service"] == "frankenphp":
        return build_windows_frankenphp(package, workspace, output, cache)
    if package["engine"] == "sdk":
        return build_windows_sdk(package, workspace, output, cache)
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    downloader = Downloader(cache)
    sources = {item["name"]: downloader.fetch(item["url"], item["sha256"]) for item in package["components"]}
    with tempfile.TemporaryDirectory(dir=output) as temporary:
        root = extract_windows_zip(sources["php"], Path(temporary) / f"php-{package['version']}")
        if not (root / "php.exe").is_file() or not (root / "php-cgi.exe").is_file():
            raise ValueError("Windows PHP archive is missing CLI or CGI")
        (root / "php.exe").rename(root / "php-cli.exe")
        shutil.rmtree(root / "dev", ignore_errors=False)
        add_pecl_dlls(root / "ext", sources)
        prune_tree("php", root)
        runtime = add_runtime("php", root, package["arch"], downloader)
        write_json(
            root / "PROVENANCE.json",
            package | {"recipe_commit": recipe_commit(), "visual_c_runtime": runtime},
        )
        archive = output / package["filename"]
        write_windows_zip(root, root.parent, archive)
        check_zip("php", archive, root.name)
    return finish_archive(package, archive)


# The NEON path of the SIMD shims, bcmath's xsse.h and Zend/zend_simd.h, uses
# GCC syntax MSVC rejects on Arm64; php-src pull request 24314 fixes it on
# PHP-8.5. Leaving _M_ARM64 out of their guards builds the scalar path, as on
# any target without SIMD, until a branch ships the fix.
SIMD_SHIMS = ("ext/bcmath/libbcmath/src/xsse.h", "Zend/zend_simd.h")
SIMD_GUARD = "defined(__aarch64__) || defined(_M_ARM64)"


def patch_simd_shims(source):
    """Build the scalar path of the SIMD shims under MSVC, and return how many guards changed."""
    changed = 0
    for shim in SIMD_SHIMS:
        path = source / shim
        if not path.is_file():
            continue
        text = path.read_bytes().decode()
        changed += text.count(SIMD_GUARD)
        path.write_bytes(text.replace(SIMD_GUARD, "defined(__aarch64__)").encode())
    return changed


def extract_tarball(path, root, name):
    """Extract a PECL release below `root` as the directory `name`, its package.xml left out."""
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        with tarfile.open(path) as archive:
            archive.extractall(temporary, filter="data")
        directories = [entry for entry in Path(temporary).iterdir() if entry.is_dir()]
        if len(directories) != 1:
            raise ValueError(f"The {name} release holds no single source directory")
        return Path(shutil.move(directories[0], root / name))


def unpack_windows_deps(package, sources, deps):
    """Unpack each library ZIP the plan pinned into `deps`, and return their checksums.

    The plan lists every ZIP of the dependency series, so the series fetched
    here must name the same ones.
    """
    listed = windows_deps_packages(sources["deps-series"].read_text(), package["abi"], package["arch"])
    pinned = {item["version"]: item for item in package["components"] if item["name"].startswith("dep-")}
    if set(listed) != set(pinned):
        raise ValueError("The dependency series no longer lists the ZIPs the plan pinned")
    for name in sorted(pinned):
        extract_windows_zip(sources[f"dep-{name}"], deps)
    return {name: pinned[name]["sha256"] for name in sorted(pinned)}


def sdk_snapshot(package, sources, work, *, thread_safe):
    """Compile a PHP release with the PHP SDK, and return what `nmake snap` wrote.

    `nmake snap` writes the ZIP windows.php.net would publish, with the DLLs of
    the dependencies, a second ZIP with the PECL extensions, and the devel
    pack. Returns their paths, keyed `php`, `pecl` and `devel`, the number of
    SIMD guards patched and the checksum of each dependency ZIP.
    """
    sdk = single_directory(extract_windows_zip(sources["php-sdk"], work / "sdk"))
    source = extract_windows_zip(sources["php-src"], work / "src")
    if not (source / "buildconf.bat").is_file():
        raise ValueError("The Windows PHP source archive holds no tree at its root")
    guards = patch_simd_shims(source)
    # The Windows build adds the extensions it finds in ..\pecl beside the tree.
    pecl = work / "pecl"
    pecl.mkdir()
    extensions = [name for name in PECL_DLLS if name in package]
    for name in extensions:
        extract_tarball(sources[f"pecl-{name}"], pecl, name)
    deps = work / "deps"
    deps.mkdir()
    arch = package["arch"]
    dependencies = unpack_windows_deps(package, sources, deps)
    objects = work / "obj"
    objects.mkdir()
    configure = [
        "configure.bat",
        "--enable-snapshot-build",
        "--disable-debug-pack",
        "--without-analyzer",
        # PHP 8.4 and older build COM support into php8.dll unless asked for its DLL.
        "--enable-com-dotnet=shared",
        "--enable-zts" if thread_safe else "--disable-zts",
        # PHP 8.4 and later leave the JIT out on Windows Arm64. PHP 8.3 builds it,
        # and its thread-safe build then calls __readgsqword, which only x64 has.
        *(["--disable-opcache-jit"] if arch == "arm64" else []),
        "--disable-test-ini",
        f"--enable-object-out-dir={objects}",
        f"--with-php-build={deps}",
    ]
    task = work / "task.bat"
    task.write_text(
        "\r\n".join(
            [
                "@echo off",
                f'cd /d "{source}"',
                "cmd /c buildconf.bat --force || exit /b 3",
                f"cmd /c {' '.join(configure)} || exit /b 3",
                "nmake /NOLOGO || exit /b 3",
                "nmake /NOLOGO snap || exit /b 3",
                "exit /b 0",
                "",
            ]
        )
    )
    toolset = ["-s", package["toolset"]] if package["toolset"] else []
    # The compiler writes to the job log, where a failed build shows why.
    subprocess.run(
        [
            "cmd",
            "/c",
            str(sdk / "phpsdk-starter.bat"),
            "-c",
            package["abi"],
            "-a",
            arch,
            *toolset,
            "-t",
            str(task),
        ],
        check=True,
    )
    release = objects / ("Release_TS" if thread_safe else "Release")
    flavor = f"{'' if thread_safe else 'nts-'}Win32-{package['abi']}-{arch}"
    built = {
        "php": release / f"php-{package['version']}-{flavor}.zip",
        "pecl": release / f"pecl-{package['version']}-{flavor}.zip",
        "devel": release / f"php-devel-pack-{package['version']}-{flavor}.zip",
    }
    if (
        not built["php"].is_file()
        or not built["devel"].is_file()
        or (extensions and not built["pecl"].is_file())
    ):
        raise ValueError("nmake snap wrote no PHP, devel or PECL ZIP")
    return built, guards, dependencies


def copy_snapshot_pecl_dlls(package, pecl_zip, extensions):
    """Copy the DLL of each PECL extension the package names from the PECL ZIP of `nmake snap`."""
    names = [name for name in PECL_DLLS if name in package]
    if not names:
        return
    with zipfile.ZipFile(pecl_zip) as archive:
        members = {Path(name).name: name for name in archive.namelist()}
        for name in names:
            dll = f"php_{name}.dll"
            if dll not in members:
                raise ValueError(f"The PECL build holds no {dll}")
            (extensions / dll).write_bytes(archive.read(members[dll]))


def build_windows_sdk(package, workspace, output, cache):
    """Build the non-thread-safe PHP of a Windows target from source with the PHP SDK.

    The package adds the PECL DLLs of the build to its `ext` directory, as the
    x64 package adds the DLLs it downloads.
    """
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    downloader = Downloader(cache)
    sources = {item["name"]: downloader.fetch(item["url"], item["sha256"]) for item in package["components"]}
    work = Path(workspace).resolve() / f"sdk-{package['id']}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    built, guards, dependencies = sdk_snapshot(package, sources, work, thread_safe=False)
    with tempfile.TemporaryDirectory(dir=output) as temporary:
        root = extract_windows_zip(built["php"], Path(temporary) / f"php-{package['version']}")
        if not (root / "php.exe").is_file() or not (root / "php-cgi.exe").is_file():
            raise ValueError("The Windows PHP build is missing CLI or CGI")
        (root / "php.exe").rename(root / "php-cli.exe")
        shutil.rmtree(root / "dev", ignore_errors=True)
        copy_snapshot_pecl_dlls(package, built["pecl"], root / "ext")
        prune_tree("php", root)
        provenance = {
            "recipe_commit": recipe_commit(),
            "simd_guards": guards,
            "dependencies": dependencies,
            "visual_c_runtime": add_runtime("php", root, package["arch"], downloader),
        }
        write_json(root / "PROVENANCE.json", package | provenance)
        archive = output / package["filename"]
        write_windows_zip(root, root.parent, archive)
        check_zip("php", archive, root.name)
    return finish_archive(package, archive)


# The C libraries FrankenPHP links on Windows come from vcpkg, at the baseline
# FrankenPHP's own manifest pins.
VCPKG = "https://github.com/microsoft/vcpkg"
VCPKG_PORT = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")

# Packs built with Visual Studio 2026 carry the objects of PHP's CLI SAPI in
# php8embed.lib as link-time code generation bitcode, which lld cannot read and
# whose index also offers C runtime symbols before the C runtime is searched.
# The embed SAPI FrankenPHP links needs none of them.
EMBED_CLI_OBJECT = re.compile(r".*\\sapi\\cli\\.*\.obj", re.IGNORECASE)


def prune_thread_safe_tree(root):
    """Leave in the thread-safe PHP tree only what FrankenPHP loads, and its texts.

    windows_files.py lists what is left out, frankenphp.exe and the vcpkg
    DLLs included once they are copied in: the build prunes the tree again
    before it writes the archive.
    """
    shutil.rmtree(root / "dev")
    prune_tree("frankenphp", root)
    if not (root / "php8ts.dll").is_file() or not (root / "ext").is_dir():
        raise ValueError("The thread-safe PHP archive holds no php8ts.dll or ext directory")


# The tools the build calls from the LLVM of Visual Studio.
LLVM_TOOLS = ("clang.exe", "lld-link.exe", "llvm-ar.exe")
# x64/bin holds the LLVM that Visual Studio builds for an x64 host, bin the one
# FrankenPHP's own workflow takes from Visual Studio 2022. ARM64/bin holds the
# LLVM of an Arm64 host, whose clang targets Arm64 Windows by default.
LLVM_DIRECTORIES = {
    "x86_64": ("VC/Tools/Llvm/x64/bin", "VC/Tools/Llvm/bin"),
    "arm64": ("VC/Tools/Llvm/ARM64/bin",),
}
VCPKG_TRIPLETS = {"x86_64": "x64-windows", "arm64": "arm64-windows"}


def visual_studio_llvm(arch="x86_64"):
    """The clang and lld of Visual Studio for an `arch` host, those FrankenPHP's own Windows build uses."""
    vswhere = Path(os.environ["ProgramFiles(x86)"]) / "Microsoft Visual Studio/Installer/vswhere.exe"
    installation = run(
        [
            vswhere,
            "-latest",
            "-products",
            "*",
            "-requires",
            "Microsoft.VisualStudio.Component.VC.Llvm.Clang",
            "-property",
            "installationPath",
        ]
    ).strip()
    if not installation:
        raise ValueError("No Visual Studio installation has the clang component")
    for directory in LLVM_DIRECTORIES[arch]:
        llvm = Path(installation) / directory
        if all((llvm / tool).is_file() for tool in LLVM_TOOLS):
            return llvm
    raise ValueError(
        f"Visual Studio at {installation} has no directory with {', '.join(LLVM_TOOLS)}"
        f" among {', '.join(LLVM_DIRECTORIES[arch])}"
    )


def vcpkg_ports(manifest):
    """The baseline and the ports a vcpkg manifest names."""
    baseline = manifest.get("builtin-baseline")
    ports = [row if isinstance(row, str) else row.get("name") for row in manifest.get("dependencies", [])]
    if not isinstance(baseline, str) or not re.fullmatch(r"[0-9a-f]{40}", baseline):
        raise ValueError("FrankenPHP's vcpkg manifest pins no baseline commit")
    if not ports or not all(isinstance(port, str) and VCPKG_PORT.fullmatch(port) for port in ports):
        raise ValueError("FrankenPHP's vcpkg manifest names an invalid port")
    return baseline, ports


def vcpkg_libraries(source, root, triplet="x64-windows"):
    """Install the ports of FrankenPHP's vcpkg manifest, and pkgconf, from vcpkg at its baseline.

    cgo asks pkg-config for the flags of Brotli. The runner's own pkg-config is
    a Perl script that the Perl of Git's shell cannot start, so the build takes
    pkgconf from the same vcpkg, in a tree of its own: the archive copies the
    DLLs of the manifest's ports only. Returns the ports' tree, the ports and
    the pkgconf program.
    """
    baseline, ports = vcpkg_ports(read_json(source / "vcpkg.json"))
    env = {key: value for key, value in os.environ.items() if key not in TOKEN_VARIABLES | {"VCPKG_ROOT"}}
    subprocess.run(["git", "init", "--quiet", root], check=True)
    subprocess.run(["git", "-C", root, "fetch", "--quiet", "--depth=1", VCPKG, baseline], check=True)
    subprocess.run(["git", "-C", root, "checkout", "--quiet", "FETCH_HEAD"], check=True)
    subprocess.run(["cmd", "/c", root / "bootstrap-vcpkg.bat", "-disableMetrics"], check=True, env=env)
    for tree, names in [(root / "installed", ports), (root / "tools", ["pkgconf"])]:
        subprocess.run(
            [
                root / "vcpkg.exe",
                "install",
                f"--vcpkg-root={root}",
                f"--x-install-root={tree}",
                f"--triplet={triplet}",
                "--disable-metrics",
                *names,
            ],
            cwd=root,
            check=True,
            env=env,
        )
    return root / "installed" / triplet, ports, root / "tools" / triplet / "tools/pkgconf/pkgconf.exe"


# The include PHP 8.4 added to zend_call_stack.h, after zend_portability.h.
PORTABILITY_INCLUDE = re.compile(r'^#include "zend_portability\.h"(\r?\n)', re.MULTILINE)


def declare_call_stack_intrinsic(devel):
    """Give zend_call_stack.h of the devel pack the intrin.h include PHP 8.4 added to it.

    PHP 8.3's header calls _AddressOfReturnAddress without the header that
    declares it, which MSVC accepts and clang refuses. Later branches include it
    themselves and are left as they are.
    """
    header = Path(devel) / "include/Zend/zend_call_stack.h"
    text = header.read_bytes().decode()
    if "_AddressOfReturnAddress" not in text or "<intrin.h>" in text:
        return
    match = PORTABILITY_INCLUDE.search(text)
    if match is None:
        raise ValueError("zend_call_stack.h includes no zend_portability.h to add intrin.h after")
    newline = match.group(1)
    include = f"#ifdef _MSC_VER{newline}# include <intrin.h>{newline}#endif{newline}"
    header.write_bytes((text[: match.end()] + include + text[match.end() :]).encode())


# FrankenPHP's own definition of PHP's thread-local cache pointer, on Windows.
MAIN_CACHE_DEFINITION = re.compile(r"^TSRMLS_MAIN_CACHE_DEFINE\(\)", re.MULTILINE)


def archive_symbols(library):
    """The external symbols the members of an archive define, read from its first linker member."""
    data = Path(library).read_bytes()
    if not data.startswith(b"!<arch>\n") or data[8:24].rstrip() != b"/":
        raise ValueError(f"{Path(library).name} is not an archive with a symbol table")
    table = data[68 : 68 + int(data[56:66])]
    count = int.from_bytes(table[:4], "big")
    return {name.decode() for name in table[4 + 4 * count :].split(b"\0")[:count]}


def leave_tls_cache_to_embed(source, library):
    """Drop FrankenPHP's definition of `_tsrm_ls_cache` when the stripped php8embed.lib defines it.

    Before PHP 8.6, php_embed.c defines the thread-local cache pointer itself.
    From 8.6, the CLI objects of php8embed.lib define it, so FrankenPHP, whose
    release strips them and builds only the newest PHP, defines it in
    frankenphp.c. Linking both definitions fails on a duplicate symbol.
    """
    if "_tsrm_ls_cache" not in archive_symbols(library):
        return
    path = Path(source) / "frankenphp.c"
    text, count = MAIN_CACHE_DEFINITION.subn("", path.read_bytes().decode())
    if count > 1:
        raise ValueError("frankenphp.c defines the thread-local cache pointer more than once")
    if count:
        path.write_bytes(text.encode())


# The condition under which PHP 8.3 makes ZEND_FASTCALL __vectorcall, with clang left out.
CLANG_LEFT_OUT_OF_VECTORCALL = "#elif defined(_MSC_VER) && _MSC_VER >= 1800 && !defined(__clang__)"


def declare_vectorcall_for_clang(devel):
    """Give clang the __vectorcall of ZEND_FASTCALL, as zend_portability.h does from PHP 8.4.

    php8ts.dll, built by MSVC, exports each ZEND_FASTCALL function under
    __vectorcall and its decorated name, `zend_hash_destroy@@8` for one. PHP
    8.3's header leaves clang out of that convention, so the code clang
    compiles against it would call them under another one and link to none.
    """
    header = Path(devel) / "include/Zend/zend_portability.h"
    text = header.read_bytes().decode()
    count = text.count(CLANG_LEFT_OUT_OF_VECTORCALL)
    if count > 1:
        raise ValueError("zend_portability.h defines ZEND_FASTCALL for MSVC more than once")
    if count:
        fastcall = CLANG_LEFT_OUT_OF_VECTORCALL.removesuffix(" && !defined(__clang__)")
        header.write_bytes(text.replace(CLANG_LEFT_OUT_OF_VECTORCALL, fastcall).encode())


def strip_cli_objects(llvm, library):
    """Remove the objects of PHP's CLI SAPI from a copy of php8embed.lib."""
    members = run([llvm / "llvm-ar.exe", "t", library]).splitlines()
    cli = [member for member in members if EMBED_CLI_OBJECT.fullmatch(member.strip())]
    if cli:
        run([llvm / "llvm-ar.exe", "d", library, *[member.strip() for member in cli]])


def frankenphp_go_environment(package, toolchain, libraries, devel, link):
    """The environment `go build` compiles FrankenPHP's cgo code in, against the thread-safe PHP."""
    env = {
        key: value for key, value in os.environ.items() if key not in TOKEN_VARIABLES | TOOLCHAIN_VARIABLES
    }
    include = Path(devel) / "include"
    flags = [f"-DFRANKENPHP_VERSION={package['frankenphp']}", f"-I{Path(libraries, 'include').as_posix()}"]
    flags += [f"-I{(include / name).as_posix()}" for name in ["", "main", "TSRM", "Zend", "ext"]]
    goroot = Path(toolchain["goroot"])
    return env | {
        "PATH": os.pathsep.join(
            [str(toolchain["llvm"]), str(Path(libraries, "bin")), str(goroot / "bin"), env.get("PATH", "")]
        ),
        "GOROOT": str(goroot),
        "GOPATH": str(toolchain["gopath"]),
        "GOMODCACHE": str(Path(toolchain["gopath"], "pkg/mod")),
        "GOCACHE": str(Path(toolchain["gopath"], "cache")),
        "GOTOOLCHAIN": "local",
        "GOENV": "off",
        "GOFLAGS": "-mod=readonly",
        "CGO_ENABLED": "1",
        "CC": "clang",
        "CXX": "clang++",
        "PKG_CONFIG": str(toolchain["pkg_config"]),
        "PKG_CONFIG_PATH": str(Path(libraries, "lib/pkgconfig")),
        "CGO_CFLAGS": " ".join(flags),
        "CGO_LDFLAGS": " ".join(
            [
                f"-L{Path(libraries, 'lib').as_posix()}",
                "-lbrotlienc",
                f"-L{Path(link).as_posix()}",
                f"-L{(Path(devel) / 'lib').as_posix()}",
                "-lphp8ts",
                "-lphp8embed",
            ]
        ),
    }


def frankenphp_go_build(package, goroot, binary):
    """The `go build` of FrankenPHP's main package that FrankenPHP's own Windows release runs."""
    caddy = "github.com/caddyserver/caddy/v2"
    return [
        str(go_executable(goroot)),
        "build",
        "-tags",
        FRANKENPHP_WINDOWS_TAGS,
        "-ldflags",
        " ".join(
            [
                "-extldflags=-fuse-ld=lld",
                f"-X '{caddy}.CustomVersion=FrankenPHP v{package['frankenphp']} PHP {package['version']} Caddy'",
                f"-X '{caddy}.CustomBinaryName=frankenphp'",
                f"-X '{caddy}/modules/caddyhttp.ServerHeader=FrankenPHP Caddy'",
            ]
        ),
        "-o",
        str(binary),
        ".",
    ]


def build_windows_frankenphp(package, workspace, output, cache):
    """Build FrankenPHP against the thread-safe PHP of its branch, as FrankenPHP's own Windows release.

    The archive holds frankenphp.exe beside that PHP, its DLLs and `ext`, the
    thread-safe PECL DLLs, the DLLs of the vcpkg ports and the license texts of
    FrankenPHP, of Go and its modules, and of those ports.
    """
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    work = Path(workspace).resolve() / "frankenphp-windows"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    downloader = Downloader(cache)
    sources = {
        item["name"]: downloader.fetch(item["url"], item["sha256"])
        for item in package["components"]
        if "url" in item
    }
    provenance = {}
    pecl_zip = None
    if package["engine"] == "sdk":
        # No thread-safe PHP is published for the target: the build compiles it first.
        (work / "php").mkdir()
        built, guards, dependencies = sdk_snapshot(package, sources, work / "php", thread_safe=True)
        sources |= {"php": built["php"], "php-devel": built["devel"]}
        pecl_zip = built["pecl"]
        provenance = {"simd_guards": guards, "dependencies": dependencies}
    devel = single_directory(extract_windows_zip(sources["php-devel"], work / "devel"))
    declare_call_stack_intrinsic(devel)
    declare_vectorcall_for_clang(devel)
    with tarfile.open(sources["frankenphp"]) as compressed:
        compressed.extractall(work / "source", filter="data")
    source = single_directory(work / "source")
    goroot = single_directory(extract_windows_zip(sources["go"], work / "go"))
    llvm = visual_studio_llvm(package["arch"])
    print(f"FrankenPHP compiles with the LLVM in {llvm}", flush=True)
    libraries, ports, pkg_config = vcpkg_libraries(source, work / "vcpkg", VCPKG_TRIPLETS[package["arch"]])
    with tempfile.TemporaryDirectory(dir=output) as temporary:
        root = extract_windows_zip(sources["php"], Path(temporary) / "frankenphp")
        link = work / "link"
        link.mkdir()
        shutil.copyfile(root / "php8embed.lib", link / "php8embed.lib")
        strip_cli_objects(llvm, link / "php8embed.lib")
        leave_tls_cache_to_embed(source, link / "php8embed.lib")
        prune_thread_safe_tree(root)
        if pecl_zip is None:
            add_pecl_dlls(root / "ext", sources)
        else:
            copy_snapshot_pecl_dlls(package, pecl_zip, root / "ext")
        toolchain = {"goroot": goroot, "gopath": work / "gopath", "llvm": llvm, "pkg_config": pkg_config}
        binary = work / "frankenphp.exe"
        subprocess.run(
            frankenphp_go_build(package, goroot, binary),
            cwd=source / "caddy/frankenphp",
            env=frankenphp_go_environment(package, toolchain, libraries, devel, link),
            check=True,
        )
        shutil.copyfile(binary, root / "frankenphp.exe")
        # FrankenPHP's own release replaces the Brotli DLLs of PHP with those
        # of the encoder it links, from the same Brotli release.
        for library in sorted(Path(libraries, "bin").glob("*.dll")):
            shutil.copyfile(library, root / library.name)
        licenses = root / "license"
        frankenphp_license = licenses / "frankenphp"
        frankenphp_license.mkdir(parents=True)
        shutil.copyfile(source / "LICENSE", frankenphp_license / "LICENSE")
        for port in ports:
            (licenses / port).mkdir()
            shutil.copyfile(Path(libraries, "share", port, "copyright"), licenses / port / "copyright")
        go_module_licenses(goroot, work / "gopath/pkg/mod", root / "frankenphp.exe", licenses / "go")
        prune_tree("frankenphp", root)
        provenance["visual_c_runtime"] = add_runtime("frankenphp", root, package["arch"], downloader)
        write_json(root / "PROVENANCE.json", package | {"recipe_commit": recipe_commit()} | provenance)
        archive = output / package["filename"]
        write_windows_zip(root, root, archive)
        check_zip("frankenphp", archive, "")
    return finish_archive(package, archive)


def validate_php_receipt(base, receipt, *, verified=True):
    """Check a receipt of PHP or FrankenPHP against its plan, resolved as it was prepared."""
    expected = base
    if base["engine"] == "spc":
        expected = resolved_package(base, receipt.get("sources"), receipt.get("withheld"))
        validate_corresponding_sources(receipt.get("corresponding_sources"))
    validate_receipt(expected, receipt, verified=verified)
    return expected
