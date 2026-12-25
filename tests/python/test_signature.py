"""Only a catalogue the publication signed, under its own name, is ever opened."""

import atexit
import functools
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / ".github/scripts"))
from native_packages import signature
from native_packages.signature import seal, unseal


def new_key(directory, name="key"):
    """A private key, and the file that names it as a signer of catalogues."""
    path = Path(directory) / name
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", path], check=True)
    signers = Path(directory) / f"{name}-signers"
    public = path.with_suffix(".pub").read_text()
    signers.write_text(f'{signature.SCOPE} namespaces="{signature.SCOPE}" {public}')
    return path.read_text(), signers


@functools.cache
def shared_key():
    """One key for the tests that only need publications to be signed."""
    directory = tempfile.TemporaryDirectory()
    atexit.register(directory.cleanup)
    return new_key(directory.name)


class SealTests(unittest.TestCase):
    NAME = "metadata-php-linux-arm64.json"
    CATALOGUE = {"8.5": {"latest": "8.5.1", "note": "é"}}

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.key, self.signers = new_key(self.directory)

    def seal(self, catalogue=None, **options):
        return seal(self.NAME, catalogue or self.CATALOGUE, self.key, signers=self.signers, **options)

    def test_a_sealed_catalogue_opens_as_it_was(self):
        self.assertEqual(unseal(self.NAME, self.seal(), signers=self.signers), self.CATALOGUE)

    def test_a_key_pasted_without_its_last_newline_signs(self):
        self.key = self.key.strip()
        self.assertEqual(unseal(self.NAME, self.seal(), signers=self.signers), self.CATALOGUE)

    def test_a_changed_content_is_refused(self):
        document = json.loads(self.seal())
        document["signed"] = document["signed"].replace("8.5.1", "8.5.2")
        with self.assertRaisesRegex(ValueError, "Signature refused"):
            unseal(self.NAME, json.dumps(document), signers=self.signers)

    def test_a_catalogue_does_not_stand_for_another(self):
        with self.assertRaisesRegex(ValueError, "sealed as metadata-php-linux-arm64.json"):
            unseal("metadata-php-linux-x86_64.json", self.seal(), signers=self.signers)

    def test_the_signature_of_another_key_is_refused(self):
        _, others = new_key(self.directory, "other")
        with self.assertRaisesRegex(ValueError, "Signature refused"):
            unseal(self.NAME, self.seal(), signers=others)

    def test_a_signature_made_for_another_use_is_refused(self):
        document = json.loads(self.seal())
        path = self.directory / "key"
        document["signature"] = subprocess.run(
            ["ssh-keygen", "-Y", "sign", "-f", path, "-n", "git"],
            input=document["signed"].encode(),
            capture_output=True,
            check=True,
        ).stdout.decode()
        with self.assertRaisesRegex(ValueError, "Signature refused"):
            unseal(self.NAME, json.dumps(document), signers=self.signers)

    def test_a_document_that_seals_nothing_is_refused(self):
        for document in ("", "[]", "{}", '{"signed": 1, "signature": 2}', json.dumps(self.CATALOGUE)):
            with self.subTest(document=document), self.assertRaisesRegex(ValueError, "Not a sealed"):
                unseal(self.NAME, document, signers=self.signers)

    def test_a_catalogue_that_is_no_object_is_neither_signed_nor_opened(self):
        with self.assertRaisesRegex(ValueError, "Invalid catalogue"):
            self.seal(["8.5"])

    def test_a_key_the_application_does_not_know_publishes_nothing(self):
        self.key, _ = new_key(self.directory, "other")
        with self.assertRaisesRegex(ValueError, "Signature refused"):
            self.seal()

    def test_no_key_is_an_error_that_names_the_secret(self):
        self.key = ""
        with self.assertRaisesRegex(ValueError, "CATALOGUE_SIGNING_KEY"):
            self.seal()


class SignersTests(unittest.TestCase):
    def test_every_signer_is_an_ed25519_key_for_catalogues_only(self):
        lines = signature.SIGNERS.read_text().splitlines()
        self.assertTrue(lines)
        for line in lines:
            identity, scope, kind, _ = line.split(" ", 3)
            self.assertEqual(identity, signature.SCOPE)
            self.assertEqual(scope, f'namespaces="{signature.SCOPE}"')
            self.assertEqual(kind, "ssh-ed25519")


if __name__ == "__main__":
    unittest.main()
