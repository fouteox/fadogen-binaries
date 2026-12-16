"""Plan lightweight application runtimes without starting native builders."""

import re
from pathlib import Path
from urllib.request import urlopen

from native_packages.build import packager_digest as native_packager_digest
from native_packages.common import digest, file_digest
from native_packages.copyleft import HomebrewSources, copyleft, source, unique
from native_packages.homebrew import FormulaAPI, version_key
from native_packages.planning import archive_name, fingerprint, identity
from native_packages.signing import plan_fields as signing_fields

from .bazel import CONFIG as LIBRARY_NOTICES
from .bazel import configuration as library_configuration
from .bazel import for_target, mirrored_sources, plan_notices
from .crates import CONFIG as CRATE_NOTICES
from .crates import mirrored_crates
from .sources import (
    SourceCache,
    composer_release,
    get_json,
    npm_integrity,
    request,
    stable_release,
    vp_package,
    vp_platform_package,
    vp_release,
)
from .tree_notices import plan_tree_notices


def packager_digest():
    return digest(
        {
            "native": native_packager_digest(),
            "runtime": {
                name: file_digest(Path(__file__).parent / name)
                for name in ["bazel.py", "build.py", "crates.py", "tree_notices.py"]
            },
            "crate-notices": file_digest(CRATE_NOTICES),
            "library-notices": file_digest(LIBRARY_NOTICES),
        }
    )


def composer_source(cache):
    release = composer_release(get_json("https://getcomposer.org/versions"))
    url = "https://getcomposer.org" + release["path"]
    with urlopen(request(url + ".sha256sum"), timeout=60) as response:
        checksum = response.read().decode().split()[0]
    return {"name": "composer", "version": release["version"], **cache.source(url, expected=checksum)}


def vp_components(target, version, cache):
    """The vp binary npm publishes for `target`, checked against npm's SHA-512, and the MIT text of its tag.

    The npm package carries no license file: the text comes from the vite-plus
    repository at the release tag, hashed like the archive.
    """
    metadata = get_json(f"https://registry.npmjs.org/{vp_package(target)}/{version}")
    url, integrity = vp_platform_package(metadata, target, version)
    binary = cache.source(url)
    if npm_integrity(cache.content(binary)) != integrity:
        raise ValueError(f"npm integrity mismatch: {url}")
    notice = f"https://raw.githubusercontent.com/voidzero-dev/vite-plus/v{version}/LICENSE"
    return [
        {"name": "vp", "version": version, "integrity": integrity, **binary},
        {"name": "license", **cache.source(notice)},
    ]


def crate_source(tool, settings, cache, *, version=None, formula=None):
    """The source tree a Rust runtime is built from, which its crate notices are read from.

    vp's npm binary is the release build of the vite-plus tag. A Garage bottle is built
    by Homebrew from the formula's own source archive, under the checksum it declares.
    """
    if tool == "vp":
        url = f"https://github.com/voidzero-dev/vite-plus/archive/refs/tags/v{version}.tar.gz"
        return {**settings, **cache.source(url)}
    if tool == "garage":
        stable = formula["urls"]["stable"]
        if not re.fullmatch(r"[a-f0-9]{64}", stable.get("checksum") or ""):
            raise ValueError("The Garage formula declares no SHA-256 for its source")
        return {**settings, **cache.source(stable["url"], expected=stable["checksum"])}
    raise ValueError(f"No crate source configured for {tool}")


def declared_sources(tool, license, cache, *, tag=None):
    """The source a tool outside Homebrew must mirror under the license it declares.

    Typesense is the only copyleft one: its source is the tree of the release
    tag, which GitHub archives and the plan hashes.
    """
    if not copyleft(license, tool):
        return []
    if tool != "typesense":
        raise ValueError(f"No source release configured for {tool} under {license}")
    url = f"https://github.com/typesense/typesense/archive/refs/tags/{tag}.tar.gz"
    return [source(tool, url, cache.source(url)["sha256"])]


def plan(config, cache, *, tools=None):
    cache, api = SourceCache(cache), FormulaAPI()
    homebrew_sources = HomebrewSources(api)
    tools = list(config["tools"] if tools is None else tools)
    if not tools or not set(tools).issubset(config["tools"]):
        raise ValueError("Unknown or empty runtime selection")
    # Only Homebrew publishes an SPDX expression; every other tool declares its own.
    licenses = config.get("licenses", {})
    for tool in config["tools"]:
        if tool not in {"garage", "sshpass"} and not isinstance(licenses.get(tool), str):
            raise ValueError(f"No license declared for {tool} in the runtime configuration")
    packages, declared, notices, mirrored = [], {}, {}, {}
    for tool in tools:
        crates, crate_sources = None, []
        universal = tool in {"composer", "reverb"}
        targets = [{"os": "any", "arch": "any", "runner": "ubuntu-24.04"}] if universal else config["targets"]
        if tool == "sshpass":
            targets = [target for target in targets if target["os"] == "darwin"]
        if tool == "vp":
            # vp also runs on Windows, which no other tool of this catalogue serves.
            targets = [*targets, *config["windows_targets"]]
            vp_version = vp_release(get_json("https://registry.npmjs.org/vite-plus/latest"), licenses[tool])
        # One source tree serves every target of a Rust runtime.
        if tool in config.get("crates", {}):
            crates = crate_source(
                tool,
                config["crates"][tool],
                cache,
                version=vp_version if tool == "vp" else None,
                formula=api.get(tool) if tool == "garage" else None,
            )
            crate_sources = mirrored_crates(crates, cache)
        for target in targets:
            package = {"service": tool, **target, "packager": packager_digest()}
            if tool in {"garage", "sshpass"}:
                formula = api.get(tool)
                components = api.closure(tool, target["tags"])
                package.update(
                    engine="homebrew",
                    formula=tool,
                    version=formula["versions"]["stable"],
                    components=components,
                    corresponding_sources=unique(
                        [*homebrew_sources.closure(components, target["tags"]), *crate_sources]
                    ),
                )
            elif tool == "composer":
                component = composer_source(cache)
                package.update(
                    engine="phar",
                    version=component["version"],
                    components=[component],
                    corresponding_sources=declared_sources(tool, licenses[tool], cache),
                )
            elif tool == "vp":
                package.update(
                    engine="npm",
                    version=vp_version,
                    components=vp_components(target, vp_version, cache),
                    corresponding_sources=declared_sources(tool, licenses[tool], cache),
                )
            elif tool == "typesense":
                release = get_json("https://api.github.com/repos/typesense/typesense/releases/latest")
                version = stable_release(release)
                arch = "amd64" if target["arch"] == "x86_64" else "arm64"
                url = f"https://dl.typesense.org/releases/{version}/typesense-server-{version}-{target['os']}-{arch}.tar.gz"
                # The official archive carries the server alone. The GPL-3.0 text
                # comes from the source tree at the release tag, hashed like the archive.
                notice = (
                    f"https://raw.githubusercontent.com/typesense/typesense/{release['tag_name']}/LICENSE.txt"
                )
                package.update(
                    engine="vendor",
                    version=version,
                    components=[
                        {"name": tool, **cache.source(url)},
                        {"name": "license", **cache.source(notice)},
                    ],
                )
                # A GitHub archive is downloaded again on every hash, so each release is hashed once,
                # and the libraries its WORKSPACE declares are read from that same archive.
                if release["tag_name"] not in declared:
                    declared[release["tag_name"]] = declared_sources(
                        tool, licenses[tool], cache, tag=release["tag_name"]
                    )
                    [tree] = declared[release["tag_name"]]
                    notices[release["tag_name"]] = (
                        plan_notices(cache.content(tree), library_configuration(), cache, release, get_json),
                        plan_tree_notices(tree, cache.content(tree), library_configuration(), cache),
                    )
                    mirrored[release["tag_name"]] = mirrored_sources(notices[release["tag_name"]][0], cache)
                libraries, files = notices[release["tag_name"]]
                package["notices"] = for_target(libraries, target["os"])
                package["tree_notices"] = files
                linked_sources = mirrored[release["tag_name"]]
                package["corresponding_sources"] = unique(
                    [
                        *declared[release["tag_name"]],
                        *[
                            linked_sources[row["name"]]
                            for row in package["notices"]
                            if row["name"] in linked_sources
                        ],
                    ]
                )
            else:
                repository = config["reverb_repository"]
                commit = get_json(f"https://api.github.com/repos/{repository}/commits/main")["sha"]
                lock = get_json(f"https://raw.githubusercontent.com/{repository}/{commit}/composer.lock")
                reverb = next(row for row in lock["packages"] if row["name"] == "laravel/reverb")
                url = f"https://api.github.com/repos/{repository}/tarball/{commit}"
                component = {"name": tool, "commit": commit, "lock": digest(lock), **cache.source(url)}
                package.update(
                    engine="composer",
                    version=reverb["version"].removeprefix("v"),
                    components=[component, composer_source(cache)],
                    corresponding_sources=declared_sources(tool, licenses[tool], cache),
                )
            version_key(package["version"])
            package["major"] = package["version"].split(".")[0]
            package.update(signing_fields(package["os"]))
            package["deps"] = fingerprint(package)
            if crates is not None:
                package["crates"] = crates
                package["deps"] = digest({"base": package["deps"], "crates": crates})
            package["id"] = identity(package)
            package["filename"] = archive_name(package, package["deps"])
            packages.append(package)
    return packages
