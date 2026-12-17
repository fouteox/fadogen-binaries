"""Authenticode signing of the Windows images an archive carries, behind one interface.

Smart App Control loads no executable or DLL that is neither signed nor known
to Microsoft's reputation service. Before a new Windows archive is checksummed
and published, every EXE and DLL of it that carries no signature is signed;
one its publisher already signed (Microsoft, Oracle, EnterpriseDB) is left as
it is.

A signature and its timestamp change the bytes of a file, so the same content
is never signed twice: each signed file is kept in a cache, found by the
SHA-256 of the unsigned file. A DLL shared by several versions, archives or
architectures (ICU, OpenSSL, Brotli, nghttp2) takes its signature from the
cache after its first signing. An unchanged archive is never rebuilt, so never
signed again.

The signer is chosen by WINDOWS_SIGNING. `dry-run`, the default, changes no
byte and reports what would be signed. A real provider is registered in
PROVIDERS once a certificate is chosen; it reads its secrets from the
environment, which the workflow passes only from a protected GitHub
environment, and never prints them. Real signing sessions never overlap: they
hold a lease in the bucket, which every packaging job of every workflow shares.
"""

import base64
import hashlib
import json
import os
import shutil
import struct
import tempfile
import time
import uuid
import zipfile
from pathlib import Path, PurePosixPath

from .common import read_json, write_json

DRY_RUN = "dry-run"
CACHE_PREFIX = "signatures/"
LOCK_KEY = "signatures/lock.json"


def certificate_table(data):
    """The (offset, size) of a PE image's Authenticode certificate table, or None.

    Raises ValueError for a file that is no PE image.
    """
    if len(data) < 64 or data[:2] != b"MZ":
        raise ValueError("Not a PE image")
    offset = struct.unpack_from("<I", data, 0x3C)[0]
    if len(data) < offset + 24 or data[offset : offset + 4] != b"PE\0\0":
        raise ValueError("Not a PE image")
    optional = offset + 24
    magic = struct.unpack_from("<H", data, optional)[0]
    directories = optional + (112 if magic == 0x20B else 96)
    if len(data) < directories + 40:
        return None
    count = struct.unpack_from("<I", data, directories - 4)[0]
    if count <= 4:
        return None
    position, size = struct.unpack_from("<II", data, directories + 4 * 8)
    return (position, size) if position and size else None


def _normalized(data):
    """The image with its checksum and certificate directory zeroed, and its table cut off."""
    table = certificate_table(data)
    image = bytearray(data[: table[0]] if table else data)
    offset = struct.unpack_from("<I", image, 0x3C)[0]
    optional = offset + 24
    magic = struct.unpack_from("<H", image, optional)[0]
    struct.pack_into("<I", image, optional + 64, 0)
    directories = optional + (112 if magic == 0x20B else 96)
    struct.pack_into("<II", image, directories + 4 * 8, 0, 0)
    return bytes(image)


def signs(signed, unsigned):
    """Whether `signed` is `unsigned` with an Authenticode signature added, and nothing else.

    Signing writes the PE checksum and the certificate directory, pads the
    image to eight bytes, then appends the certificate table.
    """
    if certificate_table(signed) is None or certificate_table(unsigned) is not None:
        return False
    original, stripped = _normalized(unsigned), _normalized(signed)
    padding = stripped[len(original) :]
    return stripped.startswith(original) and len(padding) < 8 and not padding.strip(b"\0")


def needs_signature(name, data):
    """Whether an archive member is a PE image that carries no signature."""
    if not name.lower().endswith((".exe", ".dll")):
        return False
    return certificate_table(data) is None


# Caches of signed files, keyed by the SHA-256 of the unsigned file.


class DirectoryCache:
    """A cache in a local directory, for tests and local runs."""

    def __init__(self, directory):
        self.directory = Path(directory)

    def get(self, checksum):
        path = self.directory / checksum
        return path.read_bytes() if path.is_file() else None

    def put(self, checksum, data):
        self.directory.mkdir(parents=True, exist_ok=True)
        (self.directory / checksum).write_bytes(data)


class BucketCache:
    """The cache under `signatures/` of the bucket binaries.fadogen.app serves.

    The publishers' cleanups delete only the keys they recognize, which
    `signatures/` is not. A signed file is public anyway: it is in the archive.
    """

    def __init__(self, store, *, writable):
        self.store, self.writable = store, writable

    def get(self, checksum):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / checksum
            result = self.store.invoke(
                [
                    "s3api",
                    "get-object",
                    "--bucket",
                    self.store.bucket,
                    "--key",
                    CACHE_PREFIX + checksum,
                    str(path),
                ]
            )
            if result.returncode:
                if "(NoSuchKey)" in result.stderr or "(404)" in result.stderr:
                    return None
                raise RuntimeError(f"Cannot read the signature cache: {result.stderr.strip()}")
            return path.read_bytes()

    def put(self, checksum, data):
        if not self.writable:
            raise RuntimeError("The signature cache is read-only in this run")
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / checksum
            path.write_bytes(data)
            digest = base64.b64encode(hashlib.sha256(data).digest()).decode()
            result = self.store.invoke(
                [
                    "s3api",
                    "put-object",
                    "--bucket",
                    self.store.bucket,
                    "--key",
                    CACHE_PREFIX + checksum,
                    "--body",
                    str(path),
                    "--checksum-algorithm",
                    "SHA256",
                    "--checksum-sha256",
                    digest,
                ]
            )
        if result.returncode:
            raise RuntimeError(f"Cannot write the signature cache: {result.stderr.strip()}")


# Serialization of real signing sessions.


class NoLock:
    def __enter__(self):
        return self

    def __exit__(self, *exception):
        return False


class BucketLease:
    """A lease on `signatures/lock.json`, taken with a conditional write.

    Only one writer can create the key (If-None-Match), so only one signing
    session runs at a time across jobs and workflows. A lease older than
    `lease` seconds belongs to a job that died: it is taken over with a write
    conditional on its ETag, which only one waiting job can win.
    """

    def __init__(
        self, store, *, owner=None, lease=1800, wait=5400, pause=15, clock=time.time, sleep=time.sleep
    ):
        self.store, self.lease, self.wait, self.pause = store, lease, wait, pause
        self.owner = owner or os.environ.get("GITHUB_RUN_ID", "local") + "-" + uuid.uuid4().hex
        self.clock, self.sleep = clock, sleep

    def _put(self, condition):
        with tempfile.TemporaryDirectory() as temporary:
            body = Path(temporary) / "lock.json"
            body.write_text(json.dumps({"owner": self.owner, "expires": self.clock() + self.lease}))
            return self.store.invoke(
                ["s3api", "put-object", "--bucket", self.store.bucket, "--key", LOCK_KEY, "--body", str(body)]
                + condition
            )

    def _current(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "lock.json"
            result = self.store.invoke(
                ["s3api", "get-object", "--bucket", self.store.bucket, "--key", LOCK_KEY, str(path)]
            )
            if result.returncode:
                return None, None
            return json.loads(result.stdout or "{}").get("ETag"), json.loads(path.read_text())

    def __enter__(self):
        deadline = self.clock() + self.wait
        while True:
            if self._put(["--if-none-match", "*"]).returncode == 0:
                return self
            etag, holder = self._current()
            if etag and holder and holder.get("expires", 0) < self.clock():
                if self._put(["--if-match", etag]).returncode == 0:
                    return self
            if self.clock() > deadline:
                raise TimeoutError("Another signing session holds the lease for too long")
            self.sleep(self.pause)

    def __exit__(self, *exception):
        etag, holder = self._current()
        if holder and holder.get("owner") == self.owner:
            self.store.invoke(
                [
                    "s3api",
                    "delete-object",
                    "--bucket",
                    self.store.bucket,
                    "--key",
                    LOCK_KEY,
                    "--if-match",
                    etag,
                ]
            )
        return False


# Signers.


class DryRunSigner:
    """Signs nothing: the archive keeps its bytes and the report lists what would be signed."""

    name = DRY_RUN
    real = False

    def sign(self, paths):
        raise AssertionError("A dry run signs nothing")


# Real providers, by the name WINDOWS_SIGNING gives them. Each is a class with
# a `name`, `real = True`, a constructor reading its secrets from the
# environment it is given, and `sign(paths)`, which signs and timestamps the
# files in place in one session. Azure Artifact Signing, SSL.com eSigner and
# Certum SimplySign are the candidates; none is implemented until one is chosen.
PROVIDERS = {}


def signer_from_environment(environ=os.environ):
    mode = environ.get("WINDOWS_SIGNING") or DRY_RUN
    if mode == DRY_RUN:
        return DryRunSigner()
    provider = PROVIDERS.get(mode)
    if provider is None:
        raise ValueError(f"No Windows signing provider is implemented under the name {mode!r}")
    return provider(environ)


def plan_fields(target_os, environ=os.environ):
    """The field a Windows package's fingerprint takes from its signer.

    A dry run adds none, so it rebuilds nothing. Switching to a real signer
    changes the fingerprint of every Windows package: the next production run
    rebuilds and signs each of them once, and never again until the signer
    changes.
    """
    mode = environ.get("WINDOWS_SIGNING") or DRY_RUN
    return {"signing": mode} if target_os == "windows" and mode != DRY_RUN else {}


# The step itself.


def sign_archive(archive, signer, cache=None, lock=None):
    """Sign every unsigned image of the ZIP `archive`, in place, and return a report.

    Each distinct content is signed once: from the cache when it holds it,
    otherwise in one session of `signer`, under `lock`, after which the cache
    keeps it. A dry run reads the cache when it has one, and changes nothing:
    `cached` then lists what the cache would provide, `would_sign` the rest.
    """
    archive = Path(archive)
    report = {"signer": signer.name, "publisher_signed": [], "cached": [], "signed": [], "would_sign": []}
    unsigned = {}
    with zipfile.ZipFile(archive) as source:
        for info in source.infolist():
            if info.is_dir() or not info.filename.lower().endswith((".exe", ".dll")):
                continue
            data = source.read(info)
            if needs_signature(info.filename, data):
                unsigned.setdefault(hashlib.sha256(data).hexdigest(), (data, []))[1].append(info.filename)
            else:
                report["publisher_signed"].append(info.filename)
    replacements, pending = {}, {}
    for checksum, (data, names) in sorted(unsigned.items()):
        cached = cache.get(checksum) if cache else None
        if cached is not None and not signs(cached, data):
            raise ValueError(f"The cached signature of {checksum} does not sign that content")
        if cached is not None:
            replacements[checksum] = cached
            report["cached"].extend(names)
        else:
            pending[checksum] = (data, names)
            report["signed" if signer.real else "would_sign"].extend(names)
    if not signer.real:
        return _sorted(report)
    if pending:
        with lock or NoLock(), tempfile.TemporaryDirectory() as temporary:
            # Another job may have signed a content while this one waited for the lease.
            for checksum in list(pending):
                cached = cache.get(checksum) if cache else None
                if cached is None:
                    continue
                data, names = pending.pop(checksum)
                if not signs(cached, data):
                    raise ValueError(f"The cached signature of {checksum} does not sign that content")
                replacements[checksum] = cached
                report["cached"].extend(names)
                report["signed"] = [name for name in report["signed"] if name not in names]
            paths = {}
            for checksum, (data, names) in pending.items():
                # One file per content, under the name of its first member.
                path = Path(temporary) / checksum / PurePosixPath(names[0]).name
                path.parent.mkdir()
                path.write_bytes(data)
                paths[checksum] = path
            if paths:
                signer.sign(list(paths.values()))
            for checksum, path in paths.items():
                signed = path.read_bytes()
                if not signs(signed, pending[checksum][0]):
                    raise ValueError(f"{signer.name} did not sign {pending[checksum][1][0]} as expected")
                if cache:
                    cache.put(checksum, signed)
                replacements[checksum] = signed
    if replacements:
        rewritten = archive.with_name(archive.name + ".signing")
        with zipfile.ZipFile(archive) as source, zipfile.ZipFile(rewritten, "w") as output:
            for info in source.infolist():
                data = source.read(info)
                if not info.is_dir():
                    data = replacements.get(hashlib.sha256(data).hexdigest(), data)
                output.writestr(info, data)
        rewritten.replace(archive)
    return _sorted(report)


def _sorted(report):
    return {key: sorted(value) if isinstance(value, list) else value for key, value in report.items()}


def sign_receipt(receipt, directory, signer, cache=None, lock=None):
    """Sign a built Windows archive and return its receipt with the new checksum and name.

    The archive name carries the SHA-256 of its bytes, which signing changes.
    """
    directory = Path(directory)
    archive = directory / receipt["filename"]
    if hashlib.sha256(archive.read_bytes()).hexdigest() != receipt["sha256"]:
        raise ValueError("The archive changed between its build and its signing")
    report = sign_archive(archive, signer, cache, lock)
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    if checksum == receipt["sha256"]:
        return receipt, report
    if receipt["sha256"] not in receipt["filename"]:
        raise ValueError(f"The archive name does not carry its checksum: {receipt['filename']}")
    name = receipt["filename"].replace(receipt["sha256"], checksum)
    shutil.move(archive, directory / name)
    return receipt | {
        "filename": name,
        "sha256": checksum,
        "bytes": (directory / name).stat().st_size,
    }, report


def signing_session(store, environ=os.environ):
    """The signer, cache and lock of a packaging job.

    `store` is None without bucket credentials, as on a pull request: a dry
    run then reads no cache, and a real signer is refused.
    """
    signer = signer_from_environment(environ)
    if store is None:
        if signer.real:
            raise ValueError("Real signing needs the signature cache and its lease in the bucket")
        return signer, None, None
    cache = BucketCache(store, writable=signer.real)
    return signer, cache, BucketLease(store) if signer.real else None


def summary(report):
    """One line for the job log; names of files, never secrets."""
    counts = {key: len(value) for key, value in report.items() if isinstance(value, list)}
    return f"Windows signing ({report['signer']}): " + ", ".join(
        f"{key} {count}" for key, count in counts.items()
    )


def run_signing(receipt_path, directory, store, environ=os.environ, *, evidence=None):
    """The `sign` command of both packagers: sign a Windows receipt's archive, rewrite the receipt."""
    receipt_path, directory = Path(receipt_path), Path(directory)
    receipt = read_json(receipt_path)
    if receipt.get("os") != "windows":
        return receipt, None
    signer, cache, lock = signing_session(store, environ)
    receipt, report = sign_receipt(receipt, directory, signer, cache, lock)
    write_json(receipt_path, receipt)
    if evidence:
        Path(evidence).parent.mkdir(parents=True, exist_ok=True)
        write_json(evidence, report)
    print(summary(report), flush=True)
    for name in report["would_sign"]:
        print(f"  would sign {name}")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as output:
            output.write(f"- {receipt['id']}: {summary(report)}\n")
    return receipt, report


def available_store(environ=os.environ):
    """The bucket of the run, when it has credentials."""
    from .storage import Store

    if not (environ.get("R2_BUCKET_NAME") and environ.get("R2_ENDPOINT") and shutil.which("aws")):
        return None
    return Store(environ["R2_BUCKET_NAME"], environ["R2_ENDPOINT"])
