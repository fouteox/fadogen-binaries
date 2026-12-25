"""Publish verified runtime receipts and retire only unreferenced runtime objects."""

import re
import tempfile
from pathlib import Path

from native_packages.common import file_digest, read_json, write_json
from native_packages.copyleft import mirror, source_key, source_keys
from native_packages.planning import identity
from native_packages.signature import PREFIX
from native_packages.storage import is_catalogue

from .catalogues import catalogue_name, matching_modules, merge_catalogues, previous_record
from .php import validate_php_receipt


def references(catalogues):
    result = set()

    def visit(record):
        if not isinstance(record, dict):
            raise ValueError("Invalid runtime catalogue")
        if "latest" in record or "version" in record:
            filename = record.get("filename")
            if not isinstance(filename, str) or Path(filename).name != filename:
                raise ValueError("Invalid runtime archive reference")
            result.add(filename)
            result.update(source_keys(record))
        else:
            for value in record.values():
                visit(value)

    for catalogue in catalogues.values():
        visit(catalogue)
    return result


def current_record(catalogues, package):
    """The published record built from the package's planned inputs, if any."""
    record = previous_record(package, catalogues)
    return record if record.get("deps") == package["deps"] else None


class StagedSources:
    """Upload a source from the files the build jobs staged, or else from upstream."""

    def __init__(self, store, directory):
        self.store, self.directory = store, Path(directory) if directory else None

    def put_source(self, entry):
        if "upstream" in entry:
            self.store.put_source(entry)
            return
        key = source_key(entry)
        path = self.directory / key if self.directory else None
        if path is None or not path.is_file():
            raise RuntimeError(f"No build staged {key}")
        if file_digest(path) != entry["sha256"]:
            raise ValueError(f"Staged source differs from its build: {key}")
        self.store.upload_source(entry, path)


def source_packages(packages, receipts):
    """The plan, each compiled PHP package carrying the sources its build gathered.

    A utility package names its sources in the plan. A compiled PHP package
    learns them from SPC's downloads, so they arrive with its receipt.
    """
    gathered = {identity(receipt): receipt for receipt in receipts if "corresponding_sources" in receipt}
    result = []
    for package in packages:
        receipt = gathered.get(identity(package))
        if receipt is not None and package.get("engine") == "spc":
            package = validate_php_receipt(package, receipt) | {
                "corresponding_sources": receipt["corresponding_sources"]
            }
        result.append(package)
    return result


def reconcile(store, packages, receipts, *, tools, staged=None):
    """Mirror sources, switch catalogues, read them back, then delete what nothing references.

    The utility plan names its sources. Compiled PHP packages bring theirs from
    the build, staged as files under `staged`. A FrankenPHP build that loads
    other modules than its PHP keeps the published record and is reported.
    """
    if not packages or not tools or {package["service"] for package in packages} != set(tools):
        raise ValueError("Cleanup requires a complete, nonempty runtime plan")
    sources = any(
        "corresponding_sources" in package or package.get("engine") == "spc" for package in packages
    )
    names = sorted({catalogue_name(package) for package in packages})
    pattern = "(?:" + "|".join(re.escape(tool) for tool in tools) + ")"
    archives = re.compile(
        pattern + r"-[0-9]+(?:\.[0-9]+)*(?:-[a-f0-9]{64})?"
        r"(?:-(?:darwin|linux|windows|any)-(?:arm64|x86_64|any))?\.(?:tar\.gz|zip)"
    )
    catalogues = re.compile(r"metadata-" + pattern + r"(?:-(?:darwin|linux|windows)-(?:arm64|x86_64))?\.json")
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        store.fetch_catalogues(names, directory)
        before = {name: read_json(directory / name) for name in names}
        receipts, mismatched = matching_modules(before, receipts, packages)
        keys = store.list_keys()
        if sources:
            after, unmirrored = mirror(
                StagedSources(store, staged),
                keys,
                source_packages(packages, receipts),
                receipts,
                lambda accepted: merge_catalogues(before, accepted, packages),
                current_record,
            )
        else:
            after, unmirrored = merge_catalogues(before, receipts, packages), {}
        referenced = references(after)
        if not referenced.issubset(keys):
            raise RuntimeError("Runtime catalogue references missing archives; publication refused")
        for name, catalogue in after.items():
            write_json(directory / name, catalogue)
        store.publish_metadata(directory, pattern="metadata-*.json")
        store.fetch_catalogues(names, directory, require_existing=True)
        if {name: read_json(directory / name) for name in names} != after:
            raise RuntimeError("Runtime catalogues changed after publication; cleanup refused")
        current = {prefix + name for prefix in ("", PREFIX) for name in names}
        retired = sorted(key for key in keys - current if is_catalogue(key, catalogues))
        obsolete = sorted(key for key in keys - referenced if archives.fullmatch(key))
        store.delete_keys(retired)
        store.delete_keys(obsolete)
        # Every catalogue of this plan now exists, including one published for the first time.
        removed = (
            store.remove_unreferenced_sources((keys | set(names)) - set(retired) - set(obsolete))
            if sources
            else []
        )
    return {
        "catalogues": len(names),
        "deleted_catalogues": len(retired),
        "deleted_archives": len(obsolete),
        "deleted_sources": len(removed),
        "unmirrored": unmirrored,
        "mismatched": mismatched,
    }
