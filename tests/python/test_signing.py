"""The Windows signing step: dry run by default, one signature per content, a cache and a lease."""

import hashlib
import json
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / ".github/scripts"
sys.path.insert(0, str(SCRIPTS))
from native_packages import signing
from native_packages.planning import fingerprint
from native_packages.signing import (
    BucketLease,
    DirectoryCache,
    DryRunSigner,
    certificate_table,
    plan_fields,
    run_signing,
    sign_archive,
    sign_receipt,
    signer_from_environment,
    signing_session,
    signs,
)


def image(code=b"code", size=1000):
    """A PE32+ image with sixteen data directories and no certificate table."""
    data = bytearray(size)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 64)
    data[64:68] = b"PE\0\0"
    struct.pack_into("<H", data, 68, 0x8664)
    struct.pack_into("<H", data, 84, 240)
    struct.pack_into("<H", data, 88, 0x20B)
    struct.pack_into("<I", data, 88 + 108, 16)
    data[600 : 600 + len(code)] = code
    return bytes(data)


def signed_copy(data, certificate=b"certificate"):
    """What signtool does: checksum, padding to eight bytes, certificate directory and table."""
    signed = bytearray(data)
    struct.pack_into("<I", signed, 88 + 64, 0x1234)
    signed += b"\0" * (-len(signed) % 8)
    table = struct.pack("<IHH", 8 + len(certificate), 0x200, 2) + certificate
    struct.pack_into("<II", signed, 88 + 112 + 32, len(signed), len(table))
    return bytes(signed + table)


class FakeSigner:
    name = "fake"
    real = True

    def __init__(self, tamper=False):
        self.sessions, self.tamper = [], tamper

    def sign(self, paths):
        self.sessions.append(sorted(path.name for path in paths))
        for path in paths:
            data = path.read_bytes()
            if self.tamper:
                data = data.replace(b"code", b"evil")
            path.write_bytes(signed_copy(data))


class RecordingLock:
    def __init__(self):
        self.entered = 0

    def __enter__(self):
        self.entered += 1

    def __exit__(self, *exception):
        return False


PUBLISHED = signed_copy(image(b"vendor"), b"Oracle")


def archive(directory, members, name="php-8.5.13-" + "0" * 64 + "-windows-x86_64.zip"):
    path = Path(directory) / name
    with zipfile.ZipFile(path, "w") as output:
        output.writestr("php-8.5.13/", b"")
        for member, data in members.items():
            output.writestr(f"php-8.5.13/{member}", data)
    return path


def contents(path):
    with zipfile.ZipFile(path) as source:
        return {info.filename: source.read(info) for info in source.infolist() if not info.is_dir()}


class SignatureTests(unittest.TestCase):
    def test_a_signature_is_recognized_and_undone(self):
        unsigned = image()
        self.assertIsNone(certificate_table(unsigned))
        self.assertIsNotNone(certificate_table(signed_copy(unsigned)))
        self.assertTrue(signs(signed_copy(unsigned), unsigned))
        self.assertFalse(signs(signed_copy(image(b"other")), unsigned))
        self.assertFalse(signs(unsigned, unsigned))
        with self.assertRaisesRegex(ValueError, "PE"):
            certificate_table(b"text")


class SignArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def test_a_dry_run_lists_what_would_be_signed_and_changes_no_byte(self):
        path = archive(
            self.directory,
            {
                "php-cgi.exe": image(b"cgi"),
                "ext/php_curl.dll": image(b"curl"),
                "vendor.dll": PUBLISHED,
                "x.txt": b"t",
            },
        )
        before = path.read_bytes()
        report = sign_archive(path, DryRunSigner(), DirectoryCache(self.directory / "cache"))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(report["would_sign"], ["php-8.5.13/ext/php_curl.dll", "php-8.5.13/php-cgi.exe"])
        self.assertEqual(report["publisher_signed"], ["php-8.5.13/vendor.dll"])
        self.assertEqual(report["signed"], [])

    def test_each_content_is_signed_once_and_publisher_signatures_stay(self):
        shared = image(b"libcrypto")
        path = archive(
            self.directory,
            {
                "php-cgi.exe": image(b"cgi"),
                "libcrypto.dll": shared,
                "ext/copy.dll": shared,
                "vendor.dll": PUBLISHED,
            },
        )
        signer, lock, cache = FakeSigner(), RecordingLock(), DirectoryCache(self.directory / "cache")
        report = sign_archive(path, signer, cache, lock)
        self.assertEqual(len(signer.sessions), 1)
        self.assertEqual(len(signer.sessions[0]), 2)
        self.assertEqual(lock.entered, 1)
        self.assertEqual(len(report["signed"]), 3)
        files = contents(path)
        self.assertEqual(files["php-8.5.13/vendor.dll"], PUBLISHED)
        self.assertEqual(files["php-8.5.13/libcrypto.dll"], files["php-8.5.13/ext/copy.dll"])
        for name in ["php-8.5.13/php-cgi.exe", "php-8.5.13/libcrypto.dll"]:
            self.assertIsNotNone(certificate_table(files[name]))
        self.assertTrue((self.directory / "cache" / hashlib.sha256(shared).hexdigest()).is_file())

    def test_a_content_signed_for_another_archive_comes_from_the_cache(self):
        cache, shared = DirectoryCache(self.directory / "cache"), image(b"icu")
        first = archive(self.directory, {"icuuc.dll": shared}, name="a.zip")
        second = archive(self.directory, {"icuuc.dll": shared, "new.dll": image(b"new")}, name="b.zip")
        signer, lock = FakeSigner(), RecordingLock()
        sign_archive(first, signer, cache, lock)
        report = sign_archive(second, signer, cache, lock)
        self.assertEqual(report["cached"], ["php-8.5.13/icuuc.dll"])
        self.assertEqual(signer.sessions, [["icuuc.dll"], ["new.dll"]])
        self.assertEqual(contents(first)["php-8.5.13/icuuc.dll"], contents(second)["php-8.5.13/icuuc.dll"])
        # Everything cached: no session, no lease.
        third = archive(self.directory, {"icuuc.dll": shared}, name="c.zip")
        sign_archive(third, signer, cache, lock)
        self.assertEqual(len(signer.sessions), 2)
        self.assertEqual(lock.entered, 2)

    def test_a_content_another_job_signed_during_the_wait_is_not_signed_again(self):
        cache, shared = DirectoryCache(self.directory / "cache"), image(b"icu")
        path = archive(self.directory, {"icuuc.dll": shared, "new.dll": image(b"new")})

        class OtherJobFirst(RecordingLock):
            # While this job waits, another one signs and caches icuuc.dll.
            def __enter__(self):
                cache.put(hashlib.sha256(shared).hexdigest(), signed_copy(shared))
                return super().__enter__()

        signer = FakeSigner()
        report = sign_archive(path, signer, cache, OtherJobFirst())
        self.assertEqual(signer.sessions, [["new.dll"]])
        self.assertEqual(report["cached"], ["php-8.5.13/icuuc.dll"])
        self.assertEqual(report["signed"], ["php-8.5.13/new.dll"])

    def test_a_signature_that_changes_the_code_or_a_wrong_cache_entry_is_refused(self):
        path = archive(self.directory, {"php-cgi.exe": image(b"code")})
        with self.assertRaisesRegex(ValueError, "did not sign"):
            sign_archive(path, FakeSigner(tamper=True), None, RecordingLock())
        cache = DirectoryCache(self.directory / "cache")
        cache.put(hashlib.sha256(image(b"code")).hexdigest(), signed_copy(image(b"else")))
        with self.assertRaisesRegex(ValueError, "cached signature"):
            sign_archive(path, FakeSigner(), cache, RecordingLock())


class ReceiptTests(unittest.TestCase):
    def test_the_receipt_takes_the_checksum_and_name_of_the_signed_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            path = archive(directory, {"php-cgi.exe": image()}, name="build.zip")
            checksum = hashlib.sha256(path.read_bytes()).hexdigest()
            name = f"php-8.5.13-{checksum}-windows-x86_64.zip"
            path.rename(directory / name)
            receipt = {
                "id": "php-8-windows-x86_64",
                "os": "windows",
                "filename": name,
                "sha256": checksum,
                "bytes": 1,
            }
            signed, _ = sign_receipt(receipt, directory, FakeSigner(), None, RecordingLock())
            new = hashlib.sha256((directory / signed["filename"]).read_bytes()).hexdigest()
            self.assertEqual(signed["sha256"], new)
            self.assertEqual(signed["filename"], f"php-8.5.13-{new}-windows-x86_64.zip")
            self.assertFalse((directory / name).exists())
            # A dry run keeps the receipt as it is.
            unchanged, _ = sign_receipt(signed, directory, DryRunSigner())
            self.assertEqual(unchanged, signed)

    def test_the_command_signs_windows_receipts_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            receipt = directory / "php-8-darwin-arm64.json"
            receipt.write_text(json.dumps({"os": "darwin", "filename": "missing.tar.gz"}))
            self.assertIsNone(run_signing(receipt, directory, None, {})[1])
            path = archive(directory, {"php-cgi.exe": image()}, name="php.zip")
            checksum = hashlib.sha256(path.read_bytes()).hexdigest()
            receipt = directory / "php-8-windows-x86_64.json"
            receipt.write_text(
                json.dumps(
                    {"id": "php-8-windows-x86_64", "os": "windows", "filename": "php.zip", "sha256": checksum}
                )
            )
            evidence = directory / "evidence" / "signing.json"
            _, report = run_signing(receipt, directory, None, {}, evidence=evidence)
            self.assertEqual(report["would_sign"], ["php-8.5.13/php-cgi.exe"])
            self.assertEqual(json.loads(evidence.read_text())["signer"], "dry-run")


class ModeTests(unittest.TestCase):
    def test_the_dry_run_is_the_default_and_an_unknown_provider_is_refused(self):
        self.assertIsInstance(signer_from_environment({}), DryRunSigner)
        self.assertIsInstance(signer_from_environment({"WINDOWS_SIGNING": ""}), DryRunSigner)
        with self.assertRaisesRegex(ValueError, "azure"):
            signer_from_environment({"WINDOWS_SIGNING": "azure"})

    def test_real_signing_needs_the_bucket_for_its_cache_and_lease(self):
        signing.PROVIDERS["fake"] = lambda environ: FakeSigner()
        self.addCleanup(signing.PROVIDERS.pop, "fake")
        with self.assertRaisesRegex(ValueError, "bucket"):
            signing_session(None, {"WINDOWS_SIGNING": "fake"})
        signer, cache, lock = signing_session(None, {})
        self.assertEqual((signer.name, cache, lock), ("dry-run", None, None))

    def test_only_a_real_signer_rebuilds_the_windows_packages(self):
        package = {"service": "php", "major": "8.5", "version": "8.5.13", "os": "windows", "components": []}
        self.assertEqual(plan_fields("windows", {}), {})
        self.assertEqual(plan_fields("darwin", {"WINDOWS_SIGNING": "azure"}), {})
        self.assertEqual(fingerprint(package | plan_fields("windows", {})), fingerprint(package))
        self.assertNotEqual(
            fingerprint(package | plan_fields("windows", {"WINDOWS_SIGNING": "azure"})), fingerprint(package)
        )


class FakeBucket:
    """The conditional writes of R2 that the lease relies on."""

    bucket = "binaries"

    def __init__(self):
        self.objects, self.version = {}, 0

    def invoke(self, arguments):
        key = arguments[arguments.index("--key") + 1]
        operation = arguments[1]
        current = self.objects.get(key)
        if operation == "get-object":
            if current is None:
                return subprocess.CompletedProcess(arguments, 254, "", "(NoSuchKey)")
            Path(arguments[-1]).write_bytes(current[1])
            return subprocess.CompletedProcess(arguments, 0, json.dumps({"ETag": current[0]}), "")
        if operation == "delete-object":
            if "--if-match" in arguments and (current is None or current[0] != arguments[-1]):
                return subprocess.CompletedProcess(arguments, 254, "", "(PreconditionFailed)")
            self.objects.pop(key, None)
            return subprocess.CompletedProcess(arguments, 0, "", "")
        if "--if-none-match" in arguments and current is not None:
            return subprocess.CompletedProcess(arguments, 254, "", "(PreconditionFailed)")
        if "--if-match" in arguments and (current is None or current[0] != arguments[-1]):
            return subprocess.CompletedProcess(arguments, 254, "", "(PreconditionFailed)")
        self.version += 1
        body = Path(arguments[arguments.index("--body") + 1]).read_bytes()
        self.objects[key] = (f'"{self.version}"', body)
        return subprocess.CompletedProcess(arguments, 0, "", "")


class LeaseTests(unittest.TestCase):
    def test_sessions_never_overlap(self):
        bucket, now = FakeBucket(), [0.0]

        def sleep(seconds):
            now[0] += seconds

        first = BucketLease(bucket, owner="first", clock=lambda: now[0], sleep=sleep, wait=60)
        second = BucketLease(bucket, owner="second", clock=lambda: now[0], sleep=sleep, wait=60)
        with first:
            with self.assertRaises(TimeoutError):
                second.__enter__()
        self.assertNotIn(signing.LOCK_KEY, bucket.objects)
        with second:
            self.assertEqual(json.loads(bucket.objects[signing.LOCK_KEY][1])["owner"], "second")

    def test_the_lease_of_a_job_that_died_is_taken_over(self):
        bucket, now = FakeBucket(), [0.0]
        BucketLease(bucket, owner="dead", clock=lambda: now[0], lease=100).__enter__()
        now[0] = 500
        with BucketLease(bucket, owner="next", clock=lambda: now[0], sleep=lambda _: None, wait=10):
            self.assertEqual(json.loads(bucket.objects[signing.LOCK_KEY][1])["owner"], "next")
        self.assertNotIn(signing.LOCK_KEY, bucket.objects)


if __name__ == "__main__":
    unittest.main()
