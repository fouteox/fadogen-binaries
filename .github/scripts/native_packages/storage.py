"""Publish service catalogues before removing their unreferenced package archives."""

import base64
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .common import file_digest, read_json, retry_network, write_json
from .copyleft import CATALOGUE, SOURCE_KEY, attach, fetch_verified, mirror, source_key, source_keys
from .planning import identity, merge_results, reconcile_catalogue
from .signature import PREFIX, SIGNERS, seal, unseal

# What the bucket serves, uncached: a job reads it without any credential.
PUBLIC = "https://binaries.fadogen.app"

SERVICE_ARCHIVE = re.compile(
    r"(?:mariadb|mysql|postgresql|redis|valkey)-[0-9]+(?:\.[0-9]+)+"
    r"(?:-(?:[a-f0-9]{16}|[a-f0-9]{64}))?"
    r"-(?:(?:darwin|linux)-(?:arm64|x86_64)\.tar\.gz|windows-(?:arm64|x86_64)\.zip)"
)
SERVICE_CATALOGUE = re.compile(r"metadata-services-(?:darwin|linux|windows)-(?:arm64|x86_64)\.json")


def _open_public(name, method="GET"):
    """The served object `name`, or None when the bucket holds none."""
    request = Request(f"{PUBLIC}/{name}", method=method, headers={"User-Agent": "Fadogen-Binaries"})
    try:
        return retry_network(lambda: urlopen(request, timeout=60))
    except HTTPError as error:
        if error.code != 404:
            raise
        return None


def published(key):
    """Whether the bucket already serves `key`."""
    response = _open_public(key, "HEAD")
    if response is None:
        return False
    response.close()
    return True


def _open_catalogue(name, read, signers):
    """The catalogue `name`, and whether it is sealed, `read` giving an object's text or None.

    One the bucket does not hold is empty. One never published sealed is read
    from its open copy, which its next publication seals.
    """
    document = read(PREFIX + name)
    if document is not None:
        return unseal(name, document, signers=signers), True
    document = read(name)
    catalogue = {} if document is None else json.loads(document)
    if not isinstance(catalogue, dict):
        raise ValueError(f"Invalid catalogue: {name}")
    return catalogue, False


def read_catalogues(names, directory, *, signers=SIGNERS):
    """Write the served catalogues `names` below `directory`, an absent one as empty."""

    def read(key):
        response = _open_public(key)
        if response is None:
            return None
        with response:
            return response.read().decode()

    for name in names:
        catalogue, _ = _open_catalogue(name, read, signers)
        write_json(Path(directory) / name, catalogue)


def publish_archives(store, packages, receipts, directory):
    """Upload the archive of each receipt a build job handed over.

    Returns the receipts whose archive is in the bucket, and the reason each
    other package keeps its published entry.
    """
    planned = {identity(package): package for package in packages}
    uploaded, failed = [], {}
    for receipt in receipts:
        key = identity(receipt)
        try:
            if key not in planned:
                raise ValueError("no such package in the frozen plan")
            store.publish_archive(planned[key], receipt, Path(directory) / Path(receipt["filename"]).name)
        except (OSError, RuntimeError, ValueError) as error:
            failed[key] = str(error)
        else:
            uploaded.append(receipt)
    return uploaded, failed


def archive_references(metadata):
    references = set()
    for target, catalogue in metadata.items():
        for service, versions in catalogue.items():
            for major, version in versions.items():
                if (
                    not isinstance(version, dict)
                    or not isinstance(version.get("filename"), str)
                    or not version["filename"]
                ):
                    raise ValueError(f"Invalid archive reference: {target}/{service}/{major}")
                references.add(version["filename"])
                references |= source_keys(version)
    return references


def current_record(metadata, package):
    """The published entry built from the package's planned inputs, if any."""
    versions = metadata.get(f"{package['os']}-{package['arch']}", {}).get(package["service"], {})
    entry = versions.get(package["major"]) if isinstance(versions, dict) else None
    return entry if isinstance(entry, dict) and entry.get("deps") == package["deps"] else None


def preview_catalogue(metadata, results, plan, config):
    """The catalogue a publication would write, assuming every planned source mirrors."""
    return attach(reconcile_catalogue(metadata, results, plan, config), plan["packages"], current_record)


def is_catalogue(key, pattern):
    """Whether `key` holds a catalogue whose name matches `pattern`, sealed or open."""
    return pattern.fullmatch(key.removeprefix(PREFIX)) is not None


class Store:
    def __init__(self, bucket, endpoint, *, signing_key=None, signers=SIGNERS):
        if not bucket or not endpoint:
            raise ValueError("R2_BUCKET_NAME and R2_ENDPOINT are required")
        self.bucket, self.endpoint = bucket, endpoint
        self.signing_key, self.signers = signing_key, signers

    def invoke(self, arguments):
        return subprocess.run(
            ["aws", *arguments, "--endpoint-url", self.endpoint], capture_output=True, text=True
        )

    def fetch_metadata(self, targets, directory, *, require_existing=False):
        self.fetch_catalogues(
            [f"metadata-services-{target}.json" for target in targets],
            directory,
            require_existing=require_existing,
        )

    def fetch_catalogues(self, filenames, directory, *, require_existing=False):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        for filename in filenames:
            if not re.fullmatch(r"metadata-[a-z0-9_-]+\.json", filename):
                raise ValueError(f"Invalid catalogue filename: {filename}")
            catalogue, sealed = _open_catalogue(filename, self.read_text, self.signers)
            if require_existing and not sealed:
                raise RuntimeError(f"No sealed catalogue: {filename}")
            destination = directory / filename
            write_json(destination, catalogue)
            # What an unchanged catalogue is told by. One is published again when it
            # was never sealed, or when a failed upload left its two copies apart.
            original = destination.with_suffix(".json.orig")
            if sealed and self._open_copy_matches(filename, catalogue):
                shutil.copyfile(destination, original)
            else:
                original.unlink(missing_ok=True)

    def _open_copy_matches(self, filename, catalogue):
        document = self.read_text(filename)
        try:
            return document is not None and json.loads(document) == catalogue
        except ValueError:
            return False

    def read_text(self, key):
        """The text of the object `key`, or None when the bucket holds none."""
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "object"
            result = self.invoke(["s3api", "get-object", "--bucket", self.bucket, "--key", key, str(path)])
            if result.returncode:
                if "(NoSuchKey)" in result.stderr or "(404)" in result.stderr:
                    return None
                raise RuntimeError(f"Cannot read {key}: {result.stderr.strip()}")
            return path.read_text(encoding="utf-8")

    def publish_archive(self, package, receipt, archive):
        merge_results({}, [receipt], [package])
        if file_digest(archive) != receipt["sha256"]:
            raise ValueError("Archive changed after verification")
        checksum = base64.b64encode(bytes.fromhex(receipt["sha256"])).decode()
        result = self.invoke(
            [
                "s3api",
                "put-object",
                "--bucket",
                self.bucket,
                "--key",
                receipt["filename"],
                "--body",
                str(archive),
                "--checksum-algorithm",
                "SHA256",
                "--checksum-sha256",
                checksum,
            ]
        )
        if result.returncode:
            raise RuntimeError(f"Archive upload failed: {result.stderr.strip()}")

    def download(self, url, checksum, directory):
        return fetch_verified(url, checksum, directory)

    def put_source(self, entry):
        """Upload one verified upstream source under its content-addressed key."""
        with tempfile.TemporaryDirectory() as temporary:
            self.upload_source(entry, self.download(entry["upstream"], entry["sha256"], temporary))

    def upload_source(self, entry, path):
        """Upload a source file already checked against its digest, which R2 checks again."""
        key = source_key(entry)
        checksum = base64.b64encode(bytes.fromhex(entry["sha256"])).decode()
        result = self.invoke(
            [
                "s3api",
                "put-object",
                "--bucket",
                self.bucket,
                "--key",
                key,
                "--body",
                str(path),
                "--checksum-algorithm",
                "SHA256",
                "--checksum-sha256",
                checksum,
            ]
        )
        if result.returncode:
            raise RuntimeError(f"Source upload failed: {key}: {result.stderr.strip()}")

    def remove_unreferenced_sources(self, keys):
        """Delete the mirrored sources that no catalogue of the bucket lists anymore.

        Sources are shared by every pipeline, so references are read from every
        catalogue in `keys`, a listing taken after this run published its own.
        A catalogue deleted since then lists nothing and reads as empty.
        """
        catalogues = sorted({key.removeprefix(PREFIX) for key in keys if is_catalogue(key, CATALOGUE)})
        with tempfile.TemporaryDirectory() as temporary:
            self.fetch_catalogues(catalogues, temporary)
            referenced = set()
            for name in catalogues:
                referenced |= source_keys(read_json(Path(temporary) / name))
        obsolete = sorted(key for key in keys - referenced if SOURCE_KEY.fullmatch(key))
        self.delete_keys(obsolete)
        return obsolete

    def publish_metadata(self, directory, *, pattern="metadata-services-*.json"):
        for path in sorted(Path(directory).glob(pattern)):
            original = path.with_suffix(".json.orig")
            if original.exists() and read_json(original) == read_json(path):
                continue
            sealed = path.with_suffix(".json.sealed")
            sealed.write_text(
                seal(path.name, read_json(path), self.signing_key, signers=self.signers), encoding="utf-8"
            )
            for key, body in ((path.name, path), (PREFIX + path.name, sealed)):
                result = self.invoke(
                    [
                        "s3api",
                        "put-object",
                        "--bucket",
                        self.bucket,
                        "--key",
                        key,
                        "--body",
                        str(body),
                        "--content-type",
                        "application/json",
                        "--cache-control",
                        "no-cache",
                    ]
                )
                if result.returncode:
                    raise RuntimeError(f"Metadata upload failed: {result.stderr.strip()}")

    def reconcile_metadata(self, config, plan, results):
        """Reconcile the complete remote catalogue, then delete only unreferenced service objects.

        Sources are mirrored before any catalogue refers to them. A package whose
        sources cannot be mirrored keeps its published entry and is reported.
        """
        targets = [f"{target['os']}-{target['arch']}" for target in config["targets"]]
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.fetch_metadata(targets, directory)
            before = {target: read_json(directory / f"metadata-services-{target}.json") for target in targets}
            after, unmirrored = mirror(
                self,
                self.list_keys(),
                plan["packages"],
                results,
                lambda accepted: reconcile_catalogue(before, accepted, plan, config),
                current_record,
            )
            references = archive_references(after)
            for target, metadata in after.items():
                write_json(directory / f"metadata-services-{target}.json", metadata)
            self.publish_metadata(directory)

            keys = self.list_keys()
            self.fetch_metadata(targets, directory, require_existing=True)
            observed = {
                target: read_json(directory / f"metadata-services-{target}.json") for target in targets
            }
            if observed != after:
                raise RuntimeError("Remote service catalogues changed after publication; cleanup refused")
            names = {f"metadata-services-{target}.json" for target in targets}
            current_catalogues = names | {PREFIX + name for name in names}
            if not current_catalogues.issubset(keys):
                raise RuntimeError("Current service catalogues are missing from the object listing")
            if not references.issubset(keys):
                raise RuntimeError("Published service catalogues reference missing archives; cleanup refused")

            retired_catalogues = sorted(
                key for key in keys - current_catalogues if is_catalogue(key, SERVICE_CATALOGUE)
            )
            obsolete_archives = sorted(key for key in keys - references if SERVICE_ARCHIVE.fullmatch(key))
            # Remove retired references first. A partial catalogue deletion must
            # fail before any archive or source can be removed.
            self.delete_keys(retired_catalogues)
            self.delete_keys(obsolete_archives)
            obsolete_sources = self.remove_unreferenced_sources(
                keys - set(retired_catalogues) - set(obsolete_archives)
            )
        return {
            "catalogues": len(targets),
            "deleted_catalogues": len(retired_catalogues),
            "deleted_archives": len(obsolete_archives),
            "deleted_sources": len(obsolete_sources),
            "unmirrored": unmirrored,
        }

    def list_keys(self):
        keys, tokens = set(), set()
        token = None
        while True:
            arguments = [
                "s3api",
                "list-objects-v2",
                "--bucket",
                self.bucket,
                "--no-paginate",
                "--output",
                "json",
            ]
            if token:
                arguments.extend(["--continuation-token", token])
            result = self.invoke(arguments)
            if result.returncode:
                raise RuntimeError(f"Object listing failed: {result.stderr.strip()}")
            response = json.loads(result.stdout)
            if not isinstance(response, dict) or not isinstance(response.get("IsTruncated"), bool):
                raise ValueError("Invalid object listing response")
            contents = response.get("Contents", [])
            if not isinstance(contents, list):
                raise ValueError("Invalid object listing contents")
            for item in contents:
                if not isinstance(item, dict) or not isinstance(item.get("Key"), str):
                    raise ValueError("Invalid object key in listing")
                keys.add(item["Key"])
            if not response["IsTruncated"]:
                return keys
            token = response.get("NextContinuationToken")
            if not isinstance(token, str) or not token or token in tokens:
                raise ValueError("Missing or repeated object listing continuation token")
            tokens.add(token)

    def delete_keys(self, keys):
        for offset in range(0, len(keys), 1000):
            with tempfile.TemporaryDirectory() as temporary:
                request = Path(temporary) / "delete.json"
                write_json(
                    request,
                    {"Objects": [{"Key": key} for key in keys[offset : offset + 1000]]},
                )
                result = self.invoke(
                    [
                        "s3api",
                        "delete-objects",
                        "--bucket",
                        self.bucket,
                        "--delete",
                        f"file://{request}",
                        "--output",
                        "json",
                    ]
                )
            if result.returncode:
                raise RuntimeError(f"Object deletion failed: {result.stderr.strip()}")
            response = json.loads(result.stdout)
            if not isinstance(response, dict):
                raise ValueError("Invalid object deletion response")
            if response.get("Errors"):
                raise RuntimeError(f"Object deletion failed: {json.dumps(response['Errors'])}")
