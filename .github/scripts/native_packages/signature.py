"""Seal the catalogues the application installs from, and open none that is not genuine.

A catalogue names the archives an installation runs and their digests, so whoever
can write to the bucket could otherwise replace both. A sealed catalogue holds its
own name and date beside its content: one cannot stand for another, and an older
one is recognized. `ssh-keygen` signs and verifies, in the format of `git`.
"""

import json
import subprocess
import tempfile
import time
from pathlib import Path

# Both the identity of the signer and the only use its signatures are good for.
SCOPE = "catalogue@fadogen.app"
# The public keys, one per line: a second one lets the application learn a new
# key before the publication moves to it.
SIGNERS = Path(__file__).resolve().parents[2] / "config/catalogue-signers"
PREFIX = "signed/"


def _ssh_keygen(arguments, content):
    return subprocess.run(["ssh-keygen", "-Y", *map(str, arguments)], input=content, capture_output=True)


def seal(name, catalogue, key, *, signers=SIGNERS):
    """The sealed document of `catalogue`, signed with the private `key`."""
    if not key or not key.strip():
        raise ValueError("CATALOGUE_SIGNING_KEY is required to publish a catalogue")
    content = json.dumps(
        {"name": name, "issued": int(time.time()), "catalogue": catalogue},
        sort_keys=True,
        separators=(",", ":"),
    )
    with tempfile.TemporaryDirectory() as temporary:
        # ssh-keygen refuses a key others can read, or one without its last newline.
        path = Path(temporary) / "key"
        path.touch(mode=0o600)
        path.write_text(key.strip() + "\n", encoding="utf-8")
        result = _ssh_keygen(["sign", "-f", path, "-n", SCOPE], content.encode())
    if result.returncode:
        raise RuntimeError(f"Cannot sign {name}: {result.stderr.decode(errors='replace').strip()}")
    document = json.dumps({"signed": content, "signature": result.stdout.decode()}) + "\n"
    # A key the application does not know would publish what nothing accepts.
    unseal(name, document, signers=signers)
    return document


def unseal(name, document, *, signers=SIGNERS):
    """The catalogue `document` seals, once proven to be `name` as the publication wrote it."""
    try:
        document = json.loads(document)
        content, signature = document["signed"].encode(), document["signature"].encode()
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise ValueError(f"Not a sealed catalogue: {name}") from error
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "signature"
        path.write_bytes(signature)
        result = _ssh_keygen(["verify", "-f", signers, "-I", SCOPE, "-n", SCOPE, "-s", path], content)
    if result.returncode:
        raise ValueError(f"Signature refused: {name}")
    sealed = json.loads(content)
    if sealed["name"] != name:
        raise ValueError(f"{name} holds the catalogue sealed as {sealed['name']}")
    if not isinstance(sealed["catalogue"], dict):
        raise ValueError(f"Invalid catalogue: {name}")
    return sealed["catalogue"]
