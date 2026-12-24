"""Name, mirror and list the corresponding source of every copyleft package.

A package needs its source mirrored when the SPDX expression of one of its
components names a GPL, LGPL or AGPL license, unless every such license carries
the GCC runtime exception. binaries.fadogen.app serves each source under a
content-addressed key, so the source offer never depends on an upstream mirror
staying online.
"""

import hashlib
import http.client
import re
import shutil
from copy import deepcopy
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlparse
from urllib.request import Request, urlopen

from .common import file_digest, retry_network
from .homebrew import Unavailable
from .planning import identity

MIRROR = "https://binaries.fadogen.app/"
SOURCE_KEY = re.compile(r"sources/([a-f0-9]{64})/([A-Za-z0-9][A-Za-z0-9._-]*)")
CATALOGUE = re.compile(r"metadata-[a-z0-9_-]+\.json")
HOMEBREW_CORE = "https://raw.githubusercontent.com/Homebrew/homebrew-core/"
COPYLEFT = re.compile(r"(?:A|L)?GPL-[0-9][A-Za-z0-9.+-]*", re.IGNORECASE)
FORGE_ARCHIVE = re.compile(r"/[^/]+/([^/]+)/archive/(?:refs/(?:tags|heads)/)?(.+)\.(tar\.gz|zip)")
VENDOR_SOURCES = {
    "mariadb": "https://archive.mariadb.org/mariadb-{version}/source/mariadb-{version}.tar.gz",
    "mysql": "https://cdn.mysql.com/Downloads/MySQL-{series}/mysql-{version}.tar.gz",
    "redis": "https://download.redis.io/releases/redis-{version}.tar.gz",
}
# Every failure a single upstream download can end with.
FETCH_ERRORS = (OSError, ValueError, http.client.HTTPException)


def copyleft(expression, subject):
    """Whether an SPDX expression names a GPL, LGPL or AGPL license outside the GCC exception."""
    if not isinstance(expression, str) or not expression.strip():
        raise Unavailable(f"{subject} declares no license")
    tokens = re.findall(r"[^\s()]+", expression)
    for index, token in enumerate(tokens):
        if not COPYLEFT.fullmatch(token):
            continue
        clause = tokens[index + 1 : index + 3]
        exempt = len(clause) == 2 and clause[0] == "WITH" and clause[1].lower().startswith("gcc-exception-")
        if not exempt:
            return True
    return False


def file_name(url):
    """The upstream file name, restricted to safe key characters.

    A GitHub or Forgejo tag archive is named as the forge names its download,
    after the repository and the version, rather than after the bare tag.
    """
    path = unquote(urlparse(url).path)
    archive = FORGE_ARCHIVE.fullmatch(path)
    if archive:
        repository, ref, extension = archive.groups()
        name = f"{repository}-{re.sub(r'^v(?=[0-9])', '', ref)}.{extension}"
    else:
        name = PurePosixPath(path).name
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", name):
        raise Unavailable(f"No usable file name in {url}")
    return name


def source(name, upstream, checksum):
    """One upstream file of a package's corresponding source, pinned by its SHA-256."""
    if not isinstance(upstream, str) or urlparse(upstream).scheme not in {"https", "http"}:
        raise Unavailable(f"{name} names no downloadable source: {upstream}")
    if not isinstance(checksum, str) or not re.fullmatch(r"[a-f0-9]{64}", checksum):
        raise Unavailable(f"{name} publishes no SHA-256 for {upstream}")
    return {"name": name, "file": file_name(upstream), "upstream": upstream, "sha256": checksum}


def unique(entries):
    rows = {tuple(sorted(entry.items())): entry for entry in entries}
    return sorted(rows.values(), key=lambda row: (row["name"], row["file"], row["sha256"], row["upstream"]))


def source_key(entry):
    return f"sources/{entry['sha256']}/{entry['file']}"


def published(entry):
    """The catalogue form of a mirrored source, with its version when the plan knows it."""
    result = {"name": entry["name"], "url": MIRROR + source_key(entry), "sha256": entry["sha256"]}
    if entry.get("version") is not None:
        result["version"] = entry["version"]
    return result


def request(url):
    return Request(url, headers={"User-Agent": "Fadogen-Binaries"})


def fetch_bytes(url):
    """A small upstream file, such as a formula, read whole."""

    def download():
        with urlopen(request(url), timeout=60) as response:
            return response.read()

    return retry_network(download)


def fetch_verified(url, checksum, directory):
    """Stream an upstream file to disk, kept only when it hashes to the planned digest."""
    if urlparse(url).scheme not in {"https", "http"}:
        raise ValueError(f"Not a downloadable source: {url}")
    destination = Path(directory) / "source"

    def download():
        with urlopen(request(url), timeout=120) as response, destination.open("wb") as output:
            shutil.copyfileobj(response, output, length=1024 * 1024)
        return destination

    retry_network(download)
    if file_digest(destination) != checksum:
        destination.unlink()
        raise ValueError(f"Source checksum mismatch: {url}")
    return destination


def resources(text, formula):
    """The url and sha256 of every resource a formula file declares, refusing any it cannot read.

    The Homebrew API omits resources, although a resource built into a bottle
    is part of its source. Each `resource "name" do` block must hold exactly one
    literal url and one sha256 at its own level.
    """
    lines = text.split("\n__END__\n", 1)[0].splitlines()
    found, index = [], 0
    while index < len(lines):
        line = lines[index].rstrip()
        index += 1
        if not re.match(r"\s*resource\s", line):
            continue
        declaration = re.fullmatch(r'( *)resource "([A-Za-z0-9@+._-]+)" do', line)
        if not declaration:
            raise Unavailable(f"Unreadable resource declaration in {formula}: {line.strip()}")
        indent, name = declaration.groups()
        body = []
        while index < len(lines) and lines[index].rstrip() != indent + "end":
            body.append(lines[index].rstrip())
            index += 1
        if index == len(lines):
            raise Unavailable(f"Unterminated resource {name} in {formula}")
        index += 1
        inner = indent + "  "
        fields = {"url": [], "sha256": []}
        for row in body:
            for field, values in fields.items():
                if row.startswith(f"{inner}{field} "):
                    value = re.fullmatch(re.escape(inner) + field + r' "([^"#{}\\]+)"', row)
                    if not value:
                        raise Unavailable(f"Unreadable {field} of resource {name} in {formula}")
                    values.append(value[1])
        if len(fields["url"]) != 1 or len(fields["sha256"]) != 1:
            raise Unavailable(f"Resource {name} in {formula} has no single url and sha256")
        found.append((name, fields["url"][0], fields["sha256"][0]))
    return found


class HomebrewSources:
    """The corresponding source of each copyleft bottle in a Homebrew closure.

    For a bottle: its stable source archive, the formula file that carries
    Homebrew's build flags, the patches the formula applies on the bottle's
    platform and the resources it declares, each with its published digest.
    """

    def __init__(self, api, *, fetch=fetch_bytes):
        self.api, self.fetch = api, fetch
        self.formulae = {}

    def formula(self, document):
        """The formula file at the API's tap commit, checked against the API's checksum."""
        name = document["name"]
        commit, path = document.get("tap_git_head"), document.get("ruby_source_path")
        checksum = (document.get("ruby_source_checksum") or {}).get("sha256")
        if not re.fullmatch(r"[a-f0-9]{40}", commit or "") or not re.fullmatch(
            r"Formula/[A-Za-z0-9/@+._-]+\.rb", path or ""
        ):
            raise Unavailable(f"{name} names no formula file at a tap commit")
        entry = source(name, f"{HOMEBREW_CORE}{commit}/{path}", checksum)
        if entry["upstream"] not in self.formulae:
            body = self.fetch(entry["upstream"])
            if hashlib.sha256(body).hexdigest() != checksum:
                raise Unavailable(f"{name} formula file differs from its published checksum")
            self.formulae[entry["upstream"]] = body.decode()
        return entry, self.formulae[entry["upstream"]]

    def patches(self, document, tag):
        name, commit = document["name"], document["tap_git_head"]
        variation = document.get("variations", {}).get(tag, {})
        patches = variation.get("patches", document.get("patches", []))
        local = variation.get("local_patch_checksums", document.get("local_patch_checksums", {}))
        entries = []
        for patch in patches:
            if "url" in patch:
                entries.append(source(name, patch["url"], patch.get("sha256")))
            elif "file" in patch:
                path = patch["file"]
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9/@+._-]*", path) or ".." in path.split("/"):
                    raise Unavailable(f"{name} applies an unsafe tap patch path: {path}")
                entries.append(source(name, f"{HOMEBREW_CORE}{commit}/{path}", local.get(path)))
            # A patch with neither is embedded in the formula file itself.
        return entries

    def component(self, component, tags):
        name = component["name"]
        if not copyleft(component.get("license"), name):
            return []
        document = self.api.get(name)
        stable = document.get("urls", {}).get("stable", {})
        archive = source(name, stable.get("url"), stable.get("checksum"))
        formula, text = self.formula(document)
        tag = tags[0] if component["tag"] == "all" else component["tag"]
        entries = [archive, formula, *self.patches(document, tag)]
        entries += [source(name, url, checksum) for _, url, checksum in resources(text, name)]
        return entries

    def closure(self, components, tags):
        return unique(entry for component in components for entry in self.component(component, tags))


def vendor_sources(service, version, license, formula, digest_of):
    """The upstream source release a Windows archive is built from.

    A URL Homebrew publishes for the same version keeps Homebrew's checksum;
    `digest_of` hashes any other at plan time.
    """
    if not copyleft(license, service):
        return []
    if service not in VENDOR_SOURCES:
        raise ValueError(f"No source release configured for the {service} archive")
    series = ".".join(version.split(".")[:2])
    url = VENDOR_SOURCES[service].format(version=version, series=series)
    stable = formula.get("urls", {}).get("stable", {})
    if formula["versions"]["stable"] == version and stable.get("url") == url:
        checksum = stable.get("checksum")
    else:
        checksum = digest_of(url)
    return [source(service, url, checksum)]


def source_keys(document):
    """Every mirrored source a catalogue lists, wherever its records sit."""
    keys = set()

    def visit(value):
        if isinstance(value, dict):
            for field, item in value.items():
                if field == "sources":
                    keys.update(listed(item))
                else:
                    visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(document)
    return keys


def listed(sources):
    if not isinstance(sources, list):
        raise ValueError("Invalid source list in a catalogue")
    keys = set()
    for entry in sources:
        url = entry.get("url") if isinstance(entry, dict) else None
        match = SOURCE_KEY.fullmatch(url.removeprefix(MIRROR)) if isinstance(url, str) else None
        if (
            not match
            or not url.startswith(MIRROR)
            or match[1] != entry.get("sha256")
            or not isinstance(entry.get("name"), str)
            or not isinstance(entry.get("version", ""), str)
        ):
            raise ValueError(f"Invalid source reference in a catalogue: {entry}")
        keys.add(match[0])
    return keys


def attach(catalogues, packages, current, *, excluded=frozenset()):
    """List the planned sources on every record built from the plan's inputs.

    A record whose inputs differ from the plan, a failed rebuild or a retired
    major, keeps the sources it was published with.
    """
    result = deepcopy(catalogues)
    for package in packages:
        if "corresponding_sources" not in package or identity(package) in excluded:
            continue
        record = current(result, package)
        if record is not None:
            record["sources"] = [published(entry) for entry in package["corresponding_sources"]]
    return result


def mirror(store, keys, packages, results, merge, current):
    """Merge receipts into catalogues whose records list sources the bucket already holds.

    `merge(results)` returns the catalogues to publish, `current(catalogues,
    package)` the record built from the package's inputs or None. A source
    missing from `keys` is uploaded before any catalogue refers to it. When it
    cannot be, every package needing it keeps its published record: its receipt
    is dropped, and the failure is returned for the caller to report.
    """
    catalogues = merge(results)
    needed = {}
    for package in packages:
        if "corresponding_sources" in package and current(catalogues, package) is not None:
            for entry in package["corresponding_sources"]:
                needed.setdefault(source_key(entry), (entry, set()))[1].add(identity(package))
    failures = {}
    for key, (entry, _) in sorted(needed.items()):
        if key in keys:
            continue
        try:
            store.put_source(entry)
        except (*FETCH_ERRORS, RuntimeError) as error:
            failures[key] = str(error)
        else:
            keys.add(key)
    rejected = {package for key in failures for package in needed[key][1]}
    if rejected:
        catalogues = merge([result for result in results if identity(result) not in rejected])
    return attach(catalogues, packages, current, excluded=rejected), failures
