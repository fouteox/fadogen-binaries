#!/usr/bin/env python3
"""Plan, package and publish service metadata without compiling engines."""

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from native_packages import msys2
from native_packages.build import build, packager_digest
from native_packages.common import file_digest, read_json, write_json
from native_packages.copyleft import HomebrewSources, fetch_bytes, vendor_sources
from native_packages.homebrew import FormulaAPI, Retired, Unavailable
from native_packages.lifecycle import IssueTracker, maintained, report_retired, retired
from native_packages.planning import (
    fingerprint,
    identity,
    make_matrix,
    validate_receipt,
)
from native_packages.signing import available_store, run_signing
from native_packages.signing import plan_fields as signing_fields
from native_packages.smoke import verify
from native_packages.storage import Store, preview_catalogue, publish_archives, read_catalogues
from native_packages.vendor import (
    PINS,
    build_windows,
    pinned_source,
    updated_pins,
    vendor_source,
    verify_windows,
)
from native_packages.vendor import packager_digest as vendor_packager_digest
from native_packages.windows_source import (
    build_windows_source,
    corresponding_sources,
    source_release,
    verify_windows_source,
)
from native_packages.windows_source import components as source_components
from native_packages.windows_source import packager_digest as source_packager_digest
from runtime_packages.sources import SourceCache

CONFIG = Path(__file__).resolve().parent.parent / "config/services.json"


def load_metadata(folder):
    return {
        path.stem.removeprefix("metadata-services-"): read_json(path)
        for path in Path(folder).glob("metadata-services-*.json")
    }


def vendor_licenses(config):
    """Vendor archives carry no SPDX expression: each vendor target declares one per service."""
    for target in config["targets"]:
        if target["engine"] == "homebrew":
            continue
        declared = target.get("licenses", {})
        for service in config["services"]:
            if service not in target.get("exclude", []) and not isinstance(declared.get(service), str):
                raise ValueError(f"No license declared for {service} on {target['os']}-{target['arch']}")


def plan(args, *, pins=None, today=None, fetch=fetch_bytes, digest_of=None):
    config = read_json(CONFIG)
    vendor_licenses(config)
    today = today or datetime.now(UTC).date()
    documents = None
    if args.api_directory:
        documents = {path.stem: read_json(path) for path in Path(args.api_directory).glob("*.json")}
    api = FormulaAPI(documents=documents)
    pins = read_json(PINS) if pins is None else pins
    homebrew_sources = HomebrewSources(api, fetch=fetch)
    digest_of = digest_of or (lambda url: SourceCache(args.source_cache).source(url)["sha256"])
    metadata = load_metadata(args.metadata)
    packages, unavailable, lagging, lifecycle = [], [], [], []
    for service, majors in config["services"].items():
        if args.services and service not in args.services:
            continue
        for major in majors:
            if args.majors and major not in args.majors:
                continue
            try:
                formula = api.resolve(service, major, majors)
            except Retired as error:
                # Nothing is rebuilt: the published archives stay served and
                # publication stamps them with the support end recorded here.
                lifecycle.append(retired(error, metadata, today))
                continue
            except Unavailable as error:
                unavailable.append({"service": service, "major": major, "reason": str(error)})
                continue
            lifecycle.append(maintained(service, major, formula))
            for target in config["targets"]:
                if args.os and target["os"] != args.os:
                    continue
                if args.arch and target["arch"] != args.arch:
                    continue
                if service in target.get("exclude", []):
                    continue
                package = {key: target[key] for key in ["os", "arch", "runner", "engine"]}
                origin = target
                compiled = target.get("compiled", {}).get(service, {})
                if major in compiled.get("majors", []):
                    # No vendor builds this major for the target, but its
                    # source supports it: compile it.
                    origin = compiled
                    package.update(engine="source", runner=compiled["runner"])
                if origin.get("emulated"):
                    # Nothing builds the target: it serves an x64 archive, which
                    # Windows on Arm runs under emulation, and the catalogue says so.
                    package["emulated"] = True
                package.update(
                    service=service,
                    major=major,
                    version=formula["versions"]["stable"],
                    formula=formula["name"],
                )
                try:
                    if package["engine"] == "source":
                        source = source_release(service, package["version"], formula, digest_of)
                        package.update(
                            source=source,
                            components=source_components(service, package["version"], source, target["arch"]),
                        )
                        package["corresponding_sources"] = corresponding_sources(
                            service, package["version"], target["licenses"][service], formula, digest_of
                        )
                    elif target["engine"] == "homebrew":
                        package["components"] = api.closure(formula["name"], target["tags"])
                        package["corresponding_sources"] = homebrew_sources.closure(
                            package["components"], target["tags"]
                        )
                    else:
                        # The pin follows Homebrew by a reviewed change, once the vendor
                        # publishes the version.
                        source = pinned_source(service, major, pins)
                        if source["version"] != package["version"]:
                            lagging.append(
                                {
                                    "id": identity(package),
                                    "homebrew": package["version"],
                                    "version": source["version"],
                                    "url": source["url"],
                                }
                            )
                        package.update(
                            version=source.pop("version"),
                            source=source,
                        )
                        package["components"] = [
                            {
                                "name": service,
                                "version": package["version"],
                                "sha256": source["sha256"],
                                "role": "source",
                            }
                        ]
                        package["corresponding_sources"] = vendor_sources(
                            service, package["version"], target["licenses"][service], formula, digest_of
                        )
                except Unavailable as error:
                    unavailable.append({"id": identity(package), "reason": str(error)})
                    continue
                package["packager"] = (
                    packager_digest()
                    if package["engine"] == "homebrew"
                    else source_packager_digest()
                    if package["engine"] == "source"
                    else vendor_packager_digest()
                )
                package.update(signing_fields(target["os"]))
                package["deps"] = fingerprint(package)
                package["id"] = identity(package)
                suffix = "tar.gz" if target["engine"] == "homebrew" else "zip"
                revision = f"-{package['deps'][:16]}" if package["deps"] else ""
                package["filename"] = (
                    f"{service}-{package['version']}{revision}-{target['os']}-{target['arch']}.{suffix}"
                )
                packages.append(package)
    selected = make_matrix(packages, metadata, force=args.force)
    document = {
        "schema": 2,
        "packages": packages,
        "unavailable": unavailable,
        "lagging": lagging,
        "lifecycle": lifecycle,
        "selected": [row["id"] for row in selected],
    }
    write_json(args.output, document)
    matrix = [
        {key: row[key] for key in ["id", "service", "version", "os", "arch", "runner", "engine"]}
        for row in selected
    ]
    if os.environ.get("GITHUB_OUTPUT"):
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
            output.write("matrix=" + json.dumps({"include": matrix}, separators=(",", ":")) + "\n")
            output.write("should-build=" + str(bool(matrix)).lower() + "\n")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
            summary.write(
                f"Planned: {len(packages)}. Selected: {len(selected)}. Unavailable: {len(unavailable)}.\n"
            )
            for entry in unavailable:
                summary.write(f"- Unavailable: {entry}\n")
            for entry in lifecycle:
                if entry["retired"]:
                    summary.write(
                        f"- Retired upstream, archives kept: {entry['service']}@{entry['major']} "
                        f"disabled {entry['disableDate']}\n"
                    )
            for entry in lagging:
                summary.write(
                    f"- Vendor behind Homebrew {entry['homebrew']}: {entry['id']} uses {entry['url']}\n"
                )
    print(
        json.dumps(
            {
                "planned": len(packages),
                "selected": len(selected),
                "unavailable": unavailable,
                "lagging": lagging,
                "retired": [entry for entry in lifecycle if entry["retired"]],
            },
            indent=2,
        )
    )


def update_vendors(args, *, documents=None, **options):
    """Move the pins of the Windows vendor archives to the versions Homebrew serves."""
    config = read_json(CONFIG)
    api = FormulaAPI(documents=documents)
    versions = {}
    for target in config["targets"]:
        if target["engine"] != "vendor":
            continue
        for service, majors in config["services"].items():
            compiled = target.get("compiled", {}).get(service, {}).get("majors", [])
            for major in majors:
                if service in target.get("exclude", []) or major in compiled:
                    continue
                try:
                    versions[service, major] = api.resolve(service, major, majors)["versions"]["stable"]
                except (Retired, Unavailable) as error:
                    # The plan reports both.
                    versions[service, major] = None
                    print(f"{service}@{major} keeps its pin: {error}", file=sys.stderr)
    before = read_json(args.pins)
    options.setdefault("digest_of", lambda url: SourceCache(args.source_cache).source(url)["sha256"])
    after = updated_pins(before, versions, **options)
    write_json(args.pins, after)
    for service, majors in after.items():
        for major, pin in majors.items():
            previous = before.get(service, {}).get(major)
            if pin != previous:
                print(
                    f"- {service}@{major}: {previous['version'] if previous else 'new'} to {pin['version']}, "
                    f"{vendor_source(service, pin['version'])[0]}, SHA-256 `{pin['sha256']}`"
                )


def update_msys2(args):
    """Move the pins of the MSYS2 toolchain to the packages MSYS2 serves."""
    write_json(args.pins, msys2.updated_pins(fetch_bytes))


def selected_package(args):
    packages = read_json(args.plan)["packages"]
    matching = [package for package in packages if package["id"] == args.id]
    if len(matching) != 1:
        raise ValueError(f"Package not found in plan: {args.id}")
    return matching[0]


def package_command(args):
    package = selected_package(args)
    if package["engine"] == "homebrew":
        result = build(
            package, args.output, args.cache, signing_identity=args.signing_identity, keychain=args.keychain
        )
    elif package["engine"] == "source":
        result = build_windows_source(package, args.output, args.cache)
    else:
        result = build_windows(package, args.output, args.cache)
    write_json(Path(args.output) / (args.id + ".json"), result)
    print(json.dumps({key: result[key] for key in ["id", "filename", "sha256", "bytes"]}, indent=2))


def verify_command(args):
    package = selected_package(args)
    receipt_path = Path(args.output) / (args.id + ".json")
    receipt = read_json(receipt_path)
    validate_receipt(package, receipt, verified=False)
    archive = Path(args.output) / receipt["filename"]
    if file_digest(archive) != receipt["sha256"]:
        raise ValueError("Archive changed before verification")
    if package["engine"] == "homebrew":
        report = verify(receipt, archive, Path(args.output) / (args.id + "-evidence"))
    elif package["engine"] == "source":
        report = verify_windows_source(package, archive, Path(args.output) / (args.id + "-evidence"))
        write_json(Path(args.output) / (args.id + "-evidence") / "result.json", report)
    else:
        report = verify_windows(package, archive)
        write_json(Path(args.output) / (args.id + "-evidence") / "result.json", report)
    receipt["verified_sha256"] = report["archive_sha256"]
    receipt["qualification"] = report
    if os.environ.get("GITHUB_OUTPUT"):
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
            output.write("archive=" + str(archive) + "\n")
    write_json(receipt_path, receipt)
    print(json.dumps(report, indent=2))


def sign_command(args):
    """Sign the images of a new Windows archive before its checksum is verified and published."""
    selected_package(args)
    output = Path(args.output)
    run_signing(
        output / (args.id + ".json"),
        output,
        available_store(),
        evidence=output / (args.id + "-evidence") / "signing.json",
    )


def update_metadata(args):
    """Write a local preview; publication always reads a fresh remote catalogue."""
    before = load_metadata(args.metadata)
    after = preview_catalogue(before, read_receipts(args.receipts), read_json(args.plan), read_json(CONFIG))
    for target in before.keys() - after.keys():
        (Path(args.metadata) / f"metadata-services-{target}.json").unlink()
    for target, metadata in after.items():
        if metadata != before.get(target):
            write_json(Path(args.metadata) / f"metadata-services-{target}.json", metadata)


def read_receipts(directory):
    directory = Path(directory)
    if not directory.is_dir():
        raise ValueError(f"Receipt directory does not exist: {directory}")
    return [read_json(path) for path in sorted(directory.glob("*.json"))]


def publish_metadata(args):
    plan, bucket = read_json(args.plan), store()
    receipts, failed = publish_archives(bucket, plan["packages"], read_receipts(args.receipts), args.receipts)
    report = bucket.reconcile_metadata(read_json(CONFIG), plan, receipts) | {"failed": failed}
    print(json.dumps(report, indent=2))
    if report["unmirrored"]:
        # Everything else is published: the packages listed keep their entries.
        raise RuntimeError(f"Sources not mirrored: {', '.join(sorted(report['unmirrored']))}")
    if failed:
        raise RuntimeError(f"Archives not published: {', '.join(sorted(failed))}")


def store():
    return Store(
        os.environ.get("R2_BUCKET_NAME"),
        os.environ.get("R2_ENDPOINT"),
        signing_key=os.environ.get("CATALOGUE_SIGNING_KEY"),
    )


def tracker(repository):
    return IssueTracker(repository)


def report_retired_command(args):
    opened = report_retired(read_json(args.plan)["lifecycle"], tracker(args.repository))
    print(json.dumps({"opened": opened}, indent=2))


def fetch_metadata(args):
    targets = read_json(CONFIG)["targets"]
    names = [f"metadata-services-{target['os']}-{target['arch']}.json" for target in targets]
    read_catalogues(names, args.metadata)


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="command", required=True)
    planning = commands.add_parser("plan")
    planning.add_argument("--output", default="package-plan.json")
    planning.add_argument("--metadata", default=".")
    planning.add_argument("--api-directory")
    planning.add_argument("--services", nargs="*")
    planning.add_argument("--majors", nargs="*")
    planning.add_argument("--os", choices=["darwin", "linux", "windows"])
    planning.add_argument("--arch", choices=["arm64", "x86_64"])
    planning.add_argument("--force", nargs="*", default=[])
    planning.add_argument(
        "--source-cache", default=".cache/sources", help="Where vendor source releases are hashed"
    )
    planning.set_defaults(handler=plan)
    vendors = commands.add_parser(
        "update-vendors", help="Pin the version and checksum of each new Windows vendor archive"
    )
    vendors.add_argument("--pins", default=str(PINS))
    vendors.add_argument("--source-cache", default=".cache/sources")
    vendors.set_defaults(handler=update_vendors)
    toolchain = commands.add_parser(
        "update-msys2", help="Pin the MSYS2 toolchain that compiles Redis, and the source of its runtime"
    )
    toolchain.add_argument("--pins", default=str(msys2.PINS))
    toolchain.set_defaults(handler=update_msys2)
    packaging = commands.add_parser("build")
    packaging.add_argument("--plan", required=True)
    packaging.add_argument("--id", required=True)
    packaging.add_argument("--output", default="dist")
    packaging.add_argument("--cache", default=".cache/bottles")
    packaging.add_argument("--signing-identity", default="-")
    packaging.add_argument("--keychain")
    packaging.set_defaults(handler=package_command)
    signing = commands.add_parser("sign")
    signing.add_argument("--plan", required=True)
    signing.add_argument("--id", required=True)
    signing.add_argument("--output", default="dist")
    signing.set_defaults(handler=sign_command)

    verification = commands.add_parser("verify")
    verification.add_argument("--plan", required=True)
    verification.add_argument("--id", required=True)
    verification.add_argument("--output", default="dist")
    verification.set_defaults(handler=verify_command)
    metadata = commands.add_parser(
        "update-metadata",
        help="Preview the reconciled catalogue locally without publishing or deleting remote objects",
    )
    metadata.add_argument("--plan", required=True)
    metadata.add_argument("--receipts", required=True)
    metadata.add_argument("--metadata", default=".")
    metadata.set_defaults(handler=update_metadata)
    fetch = commands.add_parser("fetch-metadata")
    fetch.add_argument("--metadata", default="metadata")
    fetch.set_defaults(handler=fetch_metadata)
    publish = commands.add_parser(
        "publish-metadata", help="Upload the archives of a run beside their receipts, then its catalogues"
    )
    publish.add_argument("--plan", required=True)
    publish.add_argument("--receipts", required=True)
    publish.set_defaults(handler=publish_metadata)
    report = commands.add_parser(
        "report-retired", help="Open one GitHub issue per major that Homebrew no longer maintains"
    )
    report.add_argument("--plan", required=True)
    report.add_argument("--repository", required=True)
    report.set_defaults(handler=report_retired_command)
    return result


if __name__ == "__main__":
    arguments = parser().parse_args()
    try:
        arguments.handler(arguments)
    except (ValueError, RuntimeError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        raise SystemExit(1) from error
