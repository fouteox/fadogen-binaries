"""Compile a service from its upstream source release where no vendor builds the Windows target.

PostgreSQL supports MSVC on Arm64 from release 19, but EnterpriseDB, the only
Windows distribution, ships x64 alone. The archive keeps the layout of
EnterpriseDB's `pgsql` directory, so the application finds `bin`, `lib` and
`share` where the x64 archive has them.

Redis publishes no Windows build at all: it is compiled for x64 with MSYS2,
which has no Arm64 toolchain. Windows on Arm runs that archive under emulation.
"""

import json
import os
import re
import shutil
import struct
import subprocess
import tarfile
import tempfile
import time
import tomllib
import zipfile
from pathlib import Path, PurePosixPath

from . import msys2
from .common import digest, file_digest, read_json, write_json
from .copyleft import copyleft, unique, vendor_sources
from .download import Downloader
from .homebrew import Unavailable
from .planning import archive_name
from .smoke import free_port, require
from .windows_files import REQUIRED, RUNTIME_LIBRARY, check_zip, digest_files, prune_tree
from .windows_runtime import RUNTIME_VERSION, add_runtime

REPOSITORY = "https://github.com/fouteox/fadogen-binaries"

SOURCE_RELEASES = {
    "mariadb": "https://archive.mariadb.org/mariadb-{version}/source/mariadb-{version}.tar.gz",
    "postgresql": "https://ftp.postgresql.org/pub/source/v{version}/postgresql-{version}.tar.bz2",
    "redis": "https://download.redis.io/releases/redis-{version}.tar.gz",
}

# The libraries PostgreSQL links on Windows come from vcpkg, at a release tag.
# They are the ones EnterpriseDB's x64 build links, less the copyleft ones:
# gettext and libiconv are LGPL, so messages stay in English and libxml2
# converts through its built-in encodings. Kerberos, LDAP beyond the system
# wldap32, and the procedural languages, which need an interpreter the user
# would install, stay out as well.
VCPKG = "https://github.com/microsoft/vcpkg"
VCPKG_RELEASE = {"tag": "2026.10.16", "commit": "5d4a3dc90c0b3773f3bac81bf41297b54328f471"}
VCPKG_PORTS = {
    "postgresql": ["openssl", "icu", "libxml2[core,zlib]", "libxslt[core]", "lz4", "zstd", "zlib"],
}
# vcpkg's own triplet builds each port twice, debug and release: the archive
# ships release DLLs only.
VCPKG_TRIPLETS = {"arm64": "arm64-windows-release"}
TRIPLET_FILE = """set(VCPKG_TARGET_ARCHITECTURE {architecture})
set(VCPKG_CRT_LINKAGE dynamic)
set(VCPKG_LIBRARY_LINKAGE dynamic)
set(VCPKG_BUILD_TYPE release)
"""
# The license of each library the archive ships, reviewed from its port: lz4's
# programs are GPL, its library BSD; zstd is BSD or GPL, at the user's choice.
# vcpkg's own record cannot decide either, and declares none for ICU.
PORT_LICENSES = {
    "icu": "Unicode-3.0",
    "libxml2": "MIT",
    "libxslt": "MIT",
    "lz4": "BSD-2-Clause",
    "openssl": "Apache-2.0",
    "zlib": "Zlib",
    "zstd": "BSD-3-Clause",
}

# Git's shell puts its own Cygwin Perl first on the PATH, which PostgreSQL's
# Windows build does not support. The runner image installs Strawberry Perl.
STRAWBERRY_PERL = Path("C:/Strawberry/perl/bin/perl.exe")

# PostgreSQL's Meson build generates its parsers with flex and bison. The
# Windows port is an x64 build, which the Arm64 runner emulates: it runs at
# build time only and never reaches the archive.
WIN_FLEX_BISON = {
    "url": "https://github.com/lexxmark/winflexbison/releases/download/v2.5.25/win_flex_bison-2.5.25.zip",
    "sha256": "8d324b62be33604b2c45ad1dd34ab93d722534448f55a16ca7292de32b6ac135",
}

MESON_OPTIONS = {
    "postgresql": [
        "--buildtype=release",
        "-Dssl=openssl",
        "-Dicu=enabled",
        "-Dlibxml=enabled",
        "-Dlibxslt=enabled",
        "-Dlz4=enabled",
        "-Dzstd=enabled",
        "-Dzlib=enabled",
        "-Dnls=disabled",
        "-Dgssapi=disabled",
        "-Dlibcurl=disabled",
        "-Dreadline=disabled",
        "-Dplperl=disabled",
        "-Dplpython=disabled",
        "-Dpltcl=disabled",
        "-Duuid=none",
        "-Dtap_tests=disabled",
        "-Ddocs=disabled",
        "-Ddocs_pdf=disabled",
        "-Dbonjour=disabled",
    ],
}

# The regression suites run against the build before it is installed. The
# isolation suite drives concurrent sessions, which exercise the memory
# ordering MSVC's Arm64 support had to fix.
TEST_SUITES = {"postgresql": ["setup", "regress", "isolation"]}


PYPROJECT = Path(__file__).resolve().parents[3] / "pyproject.toml"


def build_tools():
    """The Meson and Ninja the build runs, as pyproject.toml pins them for uv.lock."""
    pins = tomllib.loads(PYPROJECT.read_text())["dependency-groups"]["windows-build"]
    tools = dict(pin.split("==") for pin in pins)
    if set(tools) != {"meson", "ninja"}:
        raise ValueError(f"The windows-build group pins {sorted(tools)}, not meson and ninja")
    return tools


def packager_digest():
    folder = Path(__file__).parent
    files = {name: folder / name for name in ["msys2.py", "windows_source.py"]} | digest_files()
    return digest({name: file_digest(path) for name, path in files.items()})


def source_release(service, version, formula, digest_of):
    """The upstream source archive of `version`, with Homebrew's checksum when it names the same file."""
    if service not in SOURCE_RELEASES:
        raise Unavailable(f"No source release configured for {service}")
    url = SOURCE_RELEASES[service].format(version=version)
    stable = formula.get("urls", {}).get("stable", {})
    if formula["versions"]["stable"] == version and stable.get("url") == url:
        checksum = stable.get("checksum")
    else:
        checksum = digest_of(url)
    if not isinstance(checksum, str) or not re.fullmatch(r"[a-f0-9]{64}", checksum):
        raise Unavailable(f"No SHA-256 for {url}")
    return {"url": url, "sha256": checksum}


def components(service, version, source, arch):
    """What a compiled package is made from, which its fingerprint covers."""
    rows = [{"name": service, "version": version, "sha256": source["sha256"], "role": "source"}]
    if service == "redis":
        return rows + msys2.components(read_json(msys2.PINS))
    if service in VCPKG_PORTS:
        rows += [
            {
                "name": "vcpkg",
                "version": VCPKG_RELEASE["tag"],
                "tag": VCPKG_RELEASE["commit"],
                "role": "libraries",
            },
            {"name": "triplet", "version": VCPKG_TRIPLETS[arch], "role": "target"},
        ]
        # Meson and Ninja build the vcpkg-based services.
        rows += [
            {"name": name, "version": pin, "role": "tool"} for name, pin in sorted(build_tools().items())
        ]
    else:
        rows.append({"name": "architecture", "version": CMAKE_ARCHITECTURES[arch], "role": "target"})
    rows.append(
        {"name": "win_flex_bison", "version": "2.5.25", "sha256": WIN_FLEX_BISON["sha256"], "role": "tool"}
    )
    return rows


def corresponding_sources(service, version, license, formula, digest_of):
    """The sources of the copyleft parts of a compiled archive."""
    sources = vendor_sources(service, version, license, formula, digest_of)
    if service == "redis":
        sources = unique([*sources, msys2.runtime_source(read_json(msys2.PINS))])
    return sources


def _environment():
    """The runner's environment without its tokens or its own vcpkg."""
    hidden = {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "ACTIONS_RUNTIME_TOKEN",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
        "VCPKG_ROOT",
    }
    return {key: value for key, value in os.environ.items() if key not in hidden}


def _call(arguments, **kwargs):
    print("+ " + " ".join(str(argument) for argument in arguments), flush=True)
    subprocess.run([str(argument) for argument in arguments], check=True, **kwargs)


def vcpkg_libraries(root, ports, triplet):
    """Install `ports` for `triplet`, and pkgconf in a tree of its own, from the pinned vcpkg release.

    Returns the ports' tree and the pkgconf program.
    """
    env = _environment()
    # The workflow caches the binary archives vcpkg keeps here, keyed by
    # each port's ABI: an unchanged port is unpacked rather than compiled.
    if env.get("VCPKG_DEFAULT_BINARY_CACHE"):
        Path(env["VCPKG_DEFAULT_BINARY_CACHE"]).mkdir(parents=True, exist_ok=True)
    _call(["git", "init", "--quiet", root])
    _call(["git", "-C", root, "fetch", "--quiet", "--depth=1", VCPKG, VCPKG_RELEASE["commit"]])
    _call(["git", "-C", root, "checkout", "--quiet", "FETCH_HEAD"])
    _call(["cmd", "/c", root / "bootstrap-vcpkg.bat", "-disableMetrics"], env=env)
    triplets = root / "fadogen-triplets"
    triplets.mkdir()
    architecture = triplet.split("-")[0]
    (triplets / f"{triplet}.cmake").write_text(TRIPLET_FILE.format(architecture=architecture))
    for tree, names in [(root / "installed", ports), (root / "tools", ["pkgconf"])]:
        _call(
            [
                root / "vcpkg.exe",
                "install",
                f"--vcpkg-root={root}",
                f"--x-install-root={tree}",
                f"--overlay-triplets={triplets}",
                f"--triplet={triplet}",
                # ICU builds its own tools for the host first: release-only too.
                f"--host-triplet={triplet}",
                "--disable-metrics",
                *names,
            ],
            cwd=root,
            env=env,
        )
    return root / "installed" / triplet, root / "tools" / triplet / "tools/pkgconf/pkgconf.exe"


def port_licenses(tree, reviewed=PORT_LICENSES):
    """The reviewed license of each installed port, refusing a port nobody reviewed.

    The archive ships these libraries without their sources, which only a
    permissive license allows.
    """
    # vcpkg's own helper ports carry CMake scripts the build runs, nothing the archive ships.
    installed = sorted(
        document.parent.name
        for document in (tree / "share").glob("*/vcpkg.spdx.json")
        if not document.parent.name.startswith("vcpkg-")
    )
    if not installed:
        raise ValueError("vcpkg installed no port")
    unreviewed = [port for port in installed if port not in reviewed]
    if unreviewed:
        raise ValueError(f"vcpkg installed ports without a reviewed license: {', '.join(unreviewed)}")
    licenses = {port: reviewed[port] for port in installed}
    for port, license in licenses.items():
        if copyleft(license, port):
            raise ValueError(f"vcpkg port {port} is under a copyleft license: {license}")
    return licenses


def imported_libraries(path):
    """The DLL names a PE image imports, read from its import directory."""
    data = path.read_bytes()
    offset = struct.unpack_from("<I", data, 0x3C)[0]
    sections = struct.unpack_from("<H", data, offset + 6)[0]
    optional_size = struct.unpack_from("<H", data, offset + 20)[0]
    optional = offset + 24
    magic = struct.unpack_from("<H", data, optional)[0]
    directories = optional + (112 if magic == 0x20B else 96)
    import_rva = struct.unpack_from("<I", data, directories + 8)[0]
    table = optional + optional_size
    mapping = [struct.unpack_from("<8xIIII", data, table + 40 * index) for index in range(sections)]

    def file_offset(rva):
        for virtual_size, address, raw_size, raw in mapping:
            if address <= rva < address + max(virtual_size, raw_size):
                return raw + rva - address
        raise ValueError(f"{path.name}: RVA 0x{rva:x} lies in no section")

    names = []
    if not import_rva:
        return names
    entry = file_offset(import_rva)
    while True:
        lookup, _, _, name, thunk = struct.unpack_from("<IIIII", data, entry)
        if not (lookup or name or thunk):
            return names
        start = file_offset(name)
        names.append(data[start : data.index(b"\0", start)].decode("ascii"))
        entry += 20


def verify_imports(root, evidence, system=None, programs="bin"):
    """Refuse an image importing a DLL that neither the archive nor Windows itself provides.

    A runner has the Visual C++ Redistributable installed, a user's machine may
    not: a runtime DLL must come from the archive even when System32 has one.
    Extension DLLs in `lib` load in the server's process, whose own directory
    is `programs`.
    """
    system = Path(system or Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32")
    images = [path for path in sorted(root.rglob("*")) if path.suffix.lower() in {".exe", ".dll"}]
    shipped = {path.name.lower() for path in (root / programs).iterdir()}
    missing = {}
    for image in images:
        for name in imported_libraries(image):
            lower = name.lower()
            if lower in shipped or lower.startswith(("api-ms-", "ext-ms-")):
                continue
            if not RUNTIME_LIBRARY.fullmatch(lower) and (system / name).is_file():
                continue
            missing.setdefault(image.relative_to(root).as_posix(), []).append(name)
    write_json(evidence / "imports.json", {"images": len(images), "unresolved": missing})
    require(not missing, f"Images import DLLs the archive does not ship: {missing}")


def extract_source(archive, destination, root, marker="meson.build"):
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive) as source:
        source.extractall(destination, filter="data")
    tree = destination / root
    if not (tree / marker).is_file():
        raise ValueError(f"The source release has no {root}/{marker}")
    return tree


def extract_zip(archive, destination):
    with zipfile.ZipFile(archive) as source:
        for name in source.namelist():
            path = PurePosixPath(name)
            if path.is_absolute() or ".." in path.parts:
                raise ValueError(f"Unsafe archive member: {name}")
        source.extractall(destination)
    return destination


def write_zip(root, base, archive):
    """Write the files below `root` into `archive`, named from `base`, with fixed dates."""
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zipped:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                info = zipfile.ZipInfo(path.relative_to(base).as_posix(), (1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                zipped.writestr(info, path.read_bytes())


def parser_outputs(targets, build):
    """The files the flex and bison custom targets of a Meson build introspection generate."""
    outputs = []
    for target in targets:
        if target["type"] != "custom":
            continue
        command = " ".join(
            " ".join(source.get("compiler", [])) for source in target.get("target_sources", [])
        )
        if "pgflex" in command or "bison" in command:
            outputs.append(Path(target["filename"][0]).relative_to(build).as_posix())
    if not outputs:
        raise ValueError("The Meson build declares no flex or bison target")
    return outputs


def generate_parsers(build, env):
    """Generate the scanners and parsers one at a time.

    win_flex names its temporary file after a counter of its own process, in
    the shared temporary directory: two scanners generated at once collide on
    it and one fails.
    """
    introspection = subprocess.run(
        ["meson", "introspect", "--targets", str(build)], capture_output=True, text=True, check=True, env=env
    )
    _call(
        ["ninja", "-C", build, "-j", "1", *parser_outputs(json.loads(introspection.stdout), build)], env=env
    )


def build_postgresql(package, work, cache):
    """Compile, test and install PostgreSQL into `work/pgsql`, which the function returns."""
    if not STRAWBERRY_PERL.is_file():
        raise ValueError(f"PostgreSQL's build needs Strawberry Perl at {STRAWBERRY_PERL}")
    downloader = Downloader(cache)
    version = package["version"]
    tarball = downloader.fetch(package["source"]["url"], package["source"]["sha256"])
    source = extract_source(tarball, work / "source", f"postgresql-{version}")
    tools = extract_zip(
        downloader.fetch(WIN_FLEX_BISON["url"], WIN_FLEX_BISON["sha256"]), work / "winflexbison"
    )
    libraries, pkgconf = vcpkg_libraries(
        work / "vcpkg", VCPKG_PORTS["postgresql"], VCPKG_TRIPLETS[package["arch"]]
    )
    licenses = port_licenses(libraries)
    # A prefix that names pgsql keeps Meson from adding a postgresql
    # subdirectory to lib and share: the layout of EnterpriseDB's archive.
    prefix = work / "pgsql"
    build = work / "build"
    env = _environment() | {"PKG_CONFIG": str(pkgconf)}
    env["PATH"] = os.pathsep.join([str(libraries / "bin"), env.get("PATH", "")])
    _call(
        [
            "meson",
            "setup",
            build,
            source,
            "--vsenv",
            f"--prefix={prefix}",
            f"--pkg-config-path={libraries / 'lib' / 'pkgconfig'}",
            f"-Dextra_include_dirs={libraries / 'include'}",
            f"-Dextra_lib_dirs={libraries / 'lib'}",
            f"-DFLEX={tools / 'win_flex.exe'}",
            f"-DBISON={tools / 'win_bison.exe'}",
            f"-DPERL={STRAWBERRY_PERL}",
            *MESON_OPTIONS["postgresql"],
        ],
        env=env,
    )
    generate_parsers(build, env)
    _call(["meson", "compile", "-C", build], env=env)
    suites = [argument for suite in TEST_SUITES["postgresql"] for argument in ("--suite", suite)]
    _call(["meson", "test", "-C", build, "--print-errorlogs", "--num-processes", "4", *suites], env=env)
    _call(["meson", "install", "-C", build, "--no-rebuild", "--quiet"], env=env)
    # Headers and import libraries serve only a build against the server,
    # which the x64 archive leaves out as well.
    shutil.rmtree(prefix / "include")
    for library in (prefix / "lib").glob("*.lib"):
        library.unlink()
    for library in sorted((libraries / "bin").glob("*.dll")):
        shutil.copy2(library, prefix / "bin" / library.name)
    notices = prefix / "licenses"
    notices.mkdir()
    shutil.copy2(source / "COPYRIGHT", notices / "postgresql.txt")
    for port in licenses:
        copyright_file = libraries / "share" / port / "copyright"
        if not copyright_file.is_file():
            raise ValueError(f"vcpkg installed no copyright file for {port}")
        shutil.copy2(copyright_file, notices / f"{port}.txt")
    return prefix, licenses


# MariaDB bundles what it links on Windows: wolfSSL, zlib and PCRE2, which its
# CMake downloads at a pinned checksum, are static, as in MariaDB's x64 archive.
# CMake's `package` target writes that archive's ZIP. RocksDB stays out: its
# Arm64 build on MSVC is not supported upstream.
CMAKE_ARCHITECTURES = {"arm64": "ARM64"}
MARIADB_OPTIONS = [
    "-DPLUGIN_ROCKSDB=NO",
    "-DWITH_UNIT_TESTS=OFF",
]
MARIADB_CONFIGURATION = "RelWithDebInfo"
# The main suite of mysql-test-run, run against the build tree.
MARIADB_SUITES = ["main"]


MTR_RESULT = re.compile(
    r"^(\S+(?: '[^']*')?)\s+(?:w\d+\s+)?\[ (pass|fail|retry-pass|retry-fail|skipped|disabled) \]"
)


def mysql_test_failures(output):
    """The tests whose last attempt failed, from mysql-test-run's report.

    mysql-test-run retries a failing test and exits non-zero when any attempt
    failed, even one its retry passed. A test fails here only when its last
    attempt did. A report without its summary line is a failure of the run itself.
    """
    if not re.search(r"^Completed: ", output, re.MULTILINE):
        raise ValueError("mysql-test-run ended without its summary")
    last = {}
    for line in output.splitlines():
        match = MTR_RESULT.match(line)
        if match:
            last[match[1]] = match[2]
    if not any(result in {"pass", "retry-pass"} for result in last.values()):
        raise ValueError("mysql-test-run passed no test")
    return sorted(name for name, result in last.items() if result in {"fail", "retry-fail"})


def run_mysql_tests(arguments, **kwargs):
    print("+ " + " ".join(str(argument) for argument in arguments), flush=True)
    lines = []
    with subprocess.Popen(
        [str(argument) for argument in arguments],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        **kwargs,
    ) as process:
        for line in process.stdout:
            print(line, end="", flush=True)
            lines.append(line)
    failures = mysql_test_failures("".join(lines))
    if failures:
        raise ValueError(f"mysql-test-run failed: {', '.join(failures)}")
    if process.returncode:
        retried = sorted(
            {match[1] for line in lines if (match := MTR_RESULT.match(line)) and match[2] == "retry-pass"}
        )
        print(f"mysql-test-run exited {process.returncode}; passed on retry: {', '.join(retried) or 'none'}")


def build_mariadb(package, work, cache):
    """Compile, test and package MariaDB, then unpack its ZIP into `work/pgsql`'s counterpart."""
    if not STRAWBERRY_PERL.is_file():
        raise ValueError(f"MariaDB's tests need Strawberry Perl at {STRAWBERRY_PERL}")
    downloader = Downloader(cache)
    version = package["version"]
    tarball = downloader.fetch(package["source"]["url"], package["source"]["sha256"])
    source = extract_source(tarball, work / "source", f"mariadb-{version}", marker="CMakeLists.txt")
    tools = extract_zip(
        downloader.fetch(WIN_FLEX_BISON["url"], WIN_FLEX_BISON["sha256"]), work / "winflexbison"
    )
    build = work / "build"
    env = _environment()
    _call(
        [
            "cmake",
            "-S",
            source,
            "-B",
            build,
            "-A",
            CMAKE_ARCHITECTURES[package["arch"]],
            f"-DBISON_EXECUTABLE={tools / 'win_bison.exe'}",
            *MARIADB_OPTIONS,
        ],
        env=env,
    )
    configuration = ["--config", MARIADB_CONFIGURATION]
    _call(["cmake", "--build", build, *configuration, "--parallel", "4"], env=env)
    tests = build / "mysql-test"
    try:
        run_mysql_tests(
            [
                STRAWBERRY_PERL,
                tests / "mysql-test-run.pl",
                f"--suite={','.join(MARIADB_SUITES)}",
                "--parallel=4",
                "--force",
                "--retry=2",
                "--max-test-fail=0",
                # mysql-test-run writes the path into my.cnf, where a backslash
                # escapes the next character: `\s` of `_temp\src` becomes a space.
                f"--vardir={(work / 'var').as_posix()}",
            ],
            cwd=tests,
            env=env,
        )
    finally:
        report = work / "var" / "log"
        if report.is_dir():
            shutil.copytree(report, work / "logs" / "mtr", dirs_exist_ok=True, ignore_dangling_symlinks=True)
        # Each worker keeps the output of the programs a test runs in its own log folder.
        for output in (work / "var").glob("*/log/*.log"):
            destination = work / "logs" / "mtr" / f"worker-{output.parent.parent.name}"
            destination.mkdir(parents=True, exist_ok=True)
            shutil.copy2(output, destination / output.name)
    _call(["cmake", "--build", build, *configuration, "--target", "package"], env=env)
    [archive] = sorted(build.glob(f"mariadb-{version}-win*.zip"))
    unpacked = extract_zip(archive, work / "package")
    [root] = [path for path in unpacked.iterdir() if path.is_dir()]
    # MariaDB's own x64 archive holds neither its test suite nor the debug
    # symbols of the build, which more than double the archive.
    for folder in ["mariadb-test", "mysql-test", "sql-bench"]:
        shutil.rmtree(root / folder, ignore_errors=True)
    for symbols in root.rglob("*.pdb"):
        symbols.unlink()
    notices = root / "licenses"
    notices.mkdir(exist_ok=True)
    shutil.copy2(source / "COPYING", notices / "mariadb.txt")
    return root, {}


# Cygwin's headers declare what Redis uses behind _GNU_SOURCE alone, and define
# the ctype functions as macros that index an array, which hiredis, compiled
# with -Werror, would refuse for a char. GCC's support library is linked into
# the programs, whose only DLL is then the runtime.
REDIS_ENVIRONMENT = {"CFLAGS": "-Wno-error=char-subscripts"}
REDIS_OPTIONS = ["MALLOC=libc", "REDIS_CFLAGS=-D_GNU_SOURCE", "REDIS_LDFLAGS=-static-libgcc"]
# The test suite drives the server with the client and the load generator.
# Redis's default target also builds modules for its tests, which Cygwin
# cannot link: a DLL has to resolve every symbol, and theirs come from the server.
REDIS_PROGRAMS = ["redis-server", "redis-cli", "redis-benchmark", "redis-check-aof", "redis-check-rdb"]
REDIS_SHIPPED = ["redis-server.exe", "redis-cli.exe"]
# The data types a project stores, scripting, and what Cygwin's fork, files
# and signals carry: snapshots, the append-only file, expiry and shutdown.
REDIS_SUITES = [
    "unit/type/string",
    "unit/type/incr",
    "unit/type/list",
    "unit/type/set",
    "unit/type/zset",
    "unit/type/hash",
    "unit/type/stream",
    "unit/expire",
    "unit/keyspace",
    "unit/scan",
    "unit/multi",
    "unit/pubsub",
    "unit/scripting",
    "unit/functions",
    "unit/aofrw",
    "unit/shutdown",
    "integration/rdb",
    "integration/aof",
    "integration/aof-multi-part",
]
# The license of each library Redis bundles and links into its programs.
REDIS_NOTICES = {
    "redis.txt": "LICENSE.txt",
    "redis-contributions.txt": "REDISCONTRIBUTIONS.txt",
    "croaring.txt": "deps/croaring/LICENSE",
    "fpconv.txt": "deps/fpconv/LICENSE.txt",
    "hdr_histogram.txt": "deps/hdr_histogram/LICENSE.txt",
    "hiredis.txt": "deps/hiredis/COPYING",
    "lua.txt": "deps/lua/COPYRIGHT",
    "tre.txt": "deps/tre/LICENSE",
    "xxhash.txt": "deps/xxhash/LICENSE",
}


# Two tests of idempotent XADD let a mapping of 2 seconds expire during 3. The
# server looks for expired ones every ten turns of its timer, 100 ms each and a
# little more: the mapping can still be there. The other tests of that expiry
# leave it 1.5 seconds.
REDIS_EXPIRY_TESTS = "tests/unit/type/stream.tcl"
REDIS_EXPIRY_WAIT = ("        after 3000\n", "        after 3500\n")


def widen_expiry_wait(source):
    """Leave the server the time to expire what two tests of its suite wait for."""
    tests = source / REDIS_EXPIRY_TESTS
    # Bytes: the suite holds strings that are no UTF-8, and keeps its line endings.
    content = tests.read_bytes()
    before, after = (wait.encode() for wait in REDIS_EXPIRY_WAIT)
    if content.count(before) != 2:
        raise ValueError(f"{REDIS_EXPIRY_TESTS} changed: check whether its two waits of 3 seconds remain")
    tests.write_bytes(content.replace(before, after))


def build_redis(package, work, cache):
    """Compile and test Redis with the pinned MSYS2 toolchain, then gather what the archive ships."""
    downloader = Downloader(cache)
    version = package["version"]
    tarball = downloader.fetch(package["source"]["url"], package["source"]["sha256"])
    source = extract_source(tarball, work / "source", f"redis-{version}", marker="src/server.c")
    toolchain = msys2.Toolchain(work / "msys2", downloader)
    toolchain.run(
        ["make", "-C", "src", "-j4", *REDIS_OPTIONS, *REDIS_PROGRAMS], REDIS_ENVIRONMENT, cwd=source
    )
    # The tests stop a server and read its state with `ps -o`, which MSYS2's own
    # ps lacks. procps-ng, installed under another name for that reason, has it.
    programs = toolchain.root / "usr/bin"
    shutil.copy2(programs / "procps.exe", programs / "ps.exe")
    widen_expiry_wait(source)
    suites = [argument for suite in REDIS_SUITES for argument in ("--single", suite)]
    try:
        # One suite at a time: several of them measure how long the server takes,
        # 150 ms of slack at the least, and a suite that rewrites or loads a
        # file beside them takes more than that from the runner.
        toolchain.run(["sh", "runtest", "--clients", "1", "--timeout", "600", *suites], {}, cwd=source)
    finally:
        # A failed test leaves its servers' folders, each with its log.
        for output in (source / "tests/tmp").glob("*/std*"):
            destination = work / "logs" / output.parent.name
            destination.mkdir(parents=True, exist_ok=True)
            shutil.copy2(output, destination / output.name)
    root = work / "redis"
    root.mkdir()
    for program in REDIS_SHIPPED:
        shutil.copy2(source / "src" / program, root / program)
    toolchain.run(["strip", *REDIS_SHIPPED], {}, cwd=root)
    shutil.copy2(toolchain.root / msys2.RUNTIME_LIBRARY, root / Path(msys2.RUNTIME_LIBRARY).name)
    notices = root / "licenses"
    notices.mkdir()
    for name, path in REDIS_NOTICES.items():
        shutil.copy2(source / path, notices / name)
    # linenoise states its license in its source file alone.
    linenoise = (source / "deps/linenoise/linenoise.c").read_text(encoding="utf-8")
    header = linenoise[
        linenoise.index(" * Copyright") : linenoise.index(" * ---", linenoise.index(" * Copyright"))
    ]
    (notices / "linenoise.txt").write_text(
        re.sub(r"^ \* ?", "", header, flags=re.MULTILINE), encoding="utf-8"
    )
    shutil.copy2(toolchain.root / msys2.RUNTIME_LICENSE, notices / "msys2-runtime.txt")
    return root, {}


BUILDERS = {"mariadb": build_mariadb, "postgresql": build_postgresql, "redis": build_redis}


COMPILERS = {
    "mariadb": "MSVC for Windows Arm64",
    "postgresql": "MSVC for Windows Arm64",
    "redis": "MSYS2's GCC for Windows x64",
}


def build_windows_source(package, output, cache=".cache/sources"):
    if package["packager"] != packager_digest():
        raise ValueError("The packager changed after the plan was produced")
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    # MSVC and Meson keep to short paths: a deep runner workspace overflows
    # MAX_PATH in the regression suite's output.
    work = Path(tempfile.mkdtemp(prefix="src-", dir=os.environ.get("RUNNER_TEMP")))
    try:
        prefix, licenses = BUILDERS[package["service"]](package, work, cache)
        write_json(
            prefix / "PROVENANCE.json",
            {
                "service": package["service"],
                "version": package["version"],
                "source": package["source"],
                "inputs": package["components"],
                **({"libraries": {"vcpkg": VCPKG_RELEASE, "ports": licenses}} if licenses else {}),
                "deps": package["deps"],
                "packager": package["packager"],
                **({"visual_c_runtime": RUNTIME_VERSION} if package["service"] != "redis" else {}),
                "repository": REPOSITORY,
                "modifications": f"None to the source: compiled with {COMPILERS[package['service']]}.",
            },
        )
        root = work / "archive" / f"{package['service']}-{package['version']}"
        root.parent.mkdir()
        prefix.rename(root)
        prune_tree(package["service"], root)
        # CMake's InstallRequiredSystemLibraries gives MariaDB the runtime of
        # the runner, with an x64 DLL among the Arm64 ones: it is replaced too.
        add_runtime(package["service"], root, package["arch"], Downloader(cache))
        staged = output / f"{package['id']}.zip"
        write_zip(root, root.parent, staged)
    except Exception:
        # The workflow keeps the evidence directory: the build's and the test
        # suites' logs name what failed.
        evidence = output / f"{package['id']}-evidence"
        for logs, name in [(work / "build" / "meson-logs", "meson-logs"), (work / "logs", "logs")]:
            if logs.is_dir():
                shutil.copytree(logs, evidence / name, dirs_exist_ok=True)
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)
    checksum = file_digest(staged)
    name = archive_name(package, checksum)
    staged.rename(output / name)
    return {**package, "filename": name, "sha256": checksum, "bytes": (output / name).stat().st_size}


# What the application runs, with the arguments it passes, and what a project
# commonly asks of the server: the libraries of the build each answer once.
POSTGRESQL_CHECKS = [
    ("server", "SELECT current_setting('server_version_num')::int >= 190000"),
    ("ssl", "SELECT current_setting('ssl_library') = 'OpenSSL'"),
    ("icu", "SELECT 'b' COLLATE \"und-x-icu\" > 'a' COLLATE \"und-x-icu\""),
    ("libxml", "SELECT xpath('/a/text()', '<a>x</a>'::xml)::text = '{x}'"),
    (
        "lz4",
        "CREATE TABLE t (v text COMPRESSION lz4); INSERT INTO t SELECT repeat('x', 100000); "
        "SELECT pg_column_compression(v) = 'lz4' FROM t",
    ),
    (
        "extensions",
        "CREATE EXTENSION pgcrypto; CREATE EXTENSION pg_trgm; CREATE EXTENSION hstore; "
        "SELECT length(gen_random_uuid()::text) = 36 AND similarity('abc', 'abd') > 0",
    ),
]


def _checked(arguments, evidence, name, **kwargs):
    """Run a program with its output in files.

    The server pg_ctl starts inherits its handles: a pipe would stay open
    for as long as the server runs, and the read of it would never end.
    """
    output, errors = evidence / f"{name}.out", evidence / f"{name}.err"
    with output.open("w") as stdout, errors.open("w") as stderr:
        result = subprocess.run(
            [str(argument) for argument in arguments],
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            timeout=300,
            **kwargs,
        )
    message = errors.read_text(errors="replace").strip()[-2000:]
    require(result.returncode == 0, f"{name} exited {result.returncode}: {message}")
    return output.read_text(errors="replace")


def smoke_postgresql(package, root, scratch, evidence):
    """Initialize, start, query, dump and stop the server the way the application does."""
    bin_dir = root / "bin"
    data = scratch / "data dir"
    port = free_port()
    env = {
        key: value for key, value in os.environ.items() if key.upper() not in {"PGDATA", "PGPORT", "PGUSER"}
    }
    # No library of the runner may stand in for one the archive lacks.
    env["PATH"] = os.pathsep.join(
        [str(bin_dir), os.environ.get("SystemRoot", r"C:\\Windows") + r"\\System32"]
    )
    initdb = [
        bin_dir / "initdb.exe",
        "-D",
        data,
        "-U",
        "root",
        "--locale=C",
        "--encoding=UTF8",
        "--auth-local=trust",
        "--auth-host=trust",
    ]
    if (root / "share" / "postgresql").is_dir():
        initdb += ["-L", root / "share" / "postgresql"]
    _checked(initdb, evidence, "initdb", env=env)
    log = scratch / "server.log"
    options = f"-p {port} -c listen_addresses=127.0.0.1"
    _checked(
        [bin_dir / "pg_ctl.exe", "start", "-w", "-D", data, "-l", log, "-o", options],
        evidence,
        "start",
        env=env,
    )
    try:
        _checked([bin_dir / "pg_isready.exe", "-h", "127.0.0.1", "-p", port], evidence, "pg_isready", env=env)
        psql = [
            bin_dir / "psql.exe",
            "-h",
            "127.0.0.1",
            "-p",
            port,
            "-U",
            "root",
            "-d",
            "postgres",
            "-X",
            "-v",
            "ON_ERROR_STOP=1",
            "-At",
        ]
        passed = []
        for name, query in POSTGRESQL_CHECKS:
            answer = _checked([*psql, "-c", query], evidence, f"query-{name}", env=env).split()
            require(answer and answer[-1] == "t", f"PostgreSQL check {name} answered {answer}")
            passed.append(name)
        dump = scratch / "dump.sql"
        _checked(
            [bin_dir / "pg_dump.exe", "-h", "127.0.0.1", "-p", port, "-U", "root", "-f", dump, "postgres"],
            evidence,
            "pg_dump",
            env=env,
        )
        require("CREATE TABLE public.t" in dump.read_text(encoding="utf-8"), "pg_dump wrote no table")
    finally:
        subprocess.run(
            [str(bin_dir / "pg_ctl.exe"), "stop", "-w", "-m", "fast", "-D", str(data)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=120,
            check=False,
        )
        if log.is_file():
            shutil.copy2(log, evidence / "server.log")
    return ["initdb", "pg_ctl-start", "pg_isready", *(f"query-{name}" for name in passed), "pg_dump"]


MARIADB_CHECKS = [
    ("server", "SELECT VERSION() LIKE '%-MariaDB'"),
    (
        "tls",
        "SELECT VARIABLE_VALUE LIKE 'TLSv1.%' FROM information_schema.SESSION_STATUS "
        "WHERE VARIABLE_NAME = 'Ssl_version'",
    ),
    (
        "innodb",
        "CREATE DATABASE fadogen; CREATE TABLE fadogen.t (id INT PRIMARY KEY, v JSON) ENGINE=InnoDB; "
        "INSERT INTO fadogen.t VALUES (1, '{\"a\": 1}'); SELECT JSON_VALUE(v, '$.a') = 1 FROM fadogen.t",
    ),
    ("regexp", "SELECT 'fadogen' REGEXP '^fa.o'"),
]


def smoke_mariadb(package, root, scratch, evidence):
    """Initialize, start over TLS, query, dump and stop the server the way the application does."""
    bin_dir = root / "bin"
    data = scratch / "data dir"
    port = free_port()
    env = {
        key: value for key, value in os.environ.items() if not key.upper().startswith(("MYSQL", "MARIADB"))
    }
    env["PATH"] = os.pathsep.join(
        [str(bin_dir), os.environ.get("SystemRoot", r"C:\\Windows") + r"\\System32"]
    )
    _checked([bin_dir / "mysql_install_db.exe", f"--datadir={data}"], evidence, "install_db", env=env)
    log = evidence / "server.log"
    with log.open("w") as output:
        server = subprocess.Popen(
            [
                str(bin_dir / "mariadbd.exe"),
                f"--datadir={data}",
                f"--port={port}",
                "--bind-address=127.0.0.1",
                "--console",
            ],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            env=env,
        )
    # MariaDB serves TLS with a certificate of its own from 11.4; 10.11 has
    # none unless one is configured, which the application does not do.
    tls = int(package["major"]) >= 11
    client = [
        bin_dir / "mariadb.exe",
        "-uroot",
        "-h127.0.0.1",
        f"-P{port}",
        *(["--ssl"] if tls else []),
        "-N",
        "-B",
    ]
    try:
        for _ in range(60):
            if server.poll() is not None:
                break
            probe = subprocess.run(
                [str(argument) for argument in [*client, "-e", "SELECT 1"]],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=30,
                env=env,
            )
            if probe.returncode == 0:
                break
            time.sleep(1)
        require(
            server.poll() is None,
            f"mariadbd exited {server.returncode}: {log.read_text(errors='replace')[-2000:]}",
        )
        passed = []
        for name, query in MARIADB_CHECKS:
            if name == "tls" and not tls:
                continue
            answer = _checked([*client, "-e", query], evidence, f"query-{name}", env=env).split()
            require(answer and answer[-1] == "1", f"MariaDB check {name} answered {answer}")
            passed.append(name)
        dump = _checked(
            [bin_dir / "mariadb-dump.exe", "-uroot", "-h127.0.0.1", f"-P{port}", "fadogen"],
            evidence,
            "mariadb-dump",
            env=env,
        )
        require("CREATE TABLE `t`" in dump, "mariadb-dump wrote no table")
        _checked(
            [bin_dir / "mariadb-admin.exe", "-uroot", "-h127.0.0.1", f"-P{port}", "shutdown"],
            evidence,
            "shutdown",
            env=env,
        )
        server.wait(timeout=120)
    finally:
        if server.poll() is None:
            server.kill()
            server.wait(timeout=60)
    return ["install_db", "mariadbd-start", *(f"query-{name}" for name in passed), "mariadb-dump", "shutdown"]


REDIS_CHECKS = [
    ("server", ["PING"], "PONG"),
    ("write", ["SET", "fadogen", "native"], "OK"),
    ("lua", ["EVAL", "return redis.call('GET', KEYS[1])", "1", "fadogen"], "native"),
    ("fork", ["BGSAVE"], "Background saving started"),
]


def smoke_redis(package, root, scratch, evidence):
    """Start, query, save in the background, stop and restart the server the way the application does."""
    # The runtime translates the path: a user's folder may hold a space or an accent.
    data = scratch / "donn\u00e9es dir"
    data.mkdir()
    port = free_port()
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("REDIS")}
    # No library of the runner may stand in for one the archive lacks.
    env["PATH"] = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    client = [root / "redis-cli.exe", "-h", "127.0.0.1", "-p", port]

    def ask(name, *command):
        return _checked([*client, *command], evidence, name, env=env).strip()

    def serve(name):
        log = evidence / f"{name}.log"
        with log.open("w") as output:
            server = subprocess.Popen(
                [
                    str(root / "redis-server.exe"),
                    "--port",
                    str(port),
                    "--dir",
                    str(data),
                    "--bind",
                    "127.0.0.1",
                ],
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                env=env,
            )
        for _ in range(60):
            if server.poll() is not None or "Ready to accept connections" in log.read_text(errors="replace"):
                break
            time.sleep(0.5)
        require(
            server.poll() is None,
            f"redis-server exited {server.returncode}: {log.read_text(errors='replace')[-2000:]}",
        )
        return server

    servers = [serve("server")]
    try:
        for name, command, expected in REDIS_CHECKS:
            answer = ask(f"query-{name}", *command)
            require(answer == expected, f"Redis check {name} answered {answer}")
        for _ in range(60):
            state = ask("persistence", "INFO", "persistence")
            if "rdb_bgsave_in_progress:0" in state:
                break
            time.sleep(0.5)
        require("rdb_last_bgsave_status:ok" in state, f"The background save failed: {state}")
        require((data / "dump.rdb").is_file(), "The background save wrote no snapshot")
        ask("shutdown", "SHUTDOWN", "NOSAVE")
        servers[0].wait(timeout=60)
        servers.append(serve("restarted"))
        answer = ask("reload", "GET", "fadogen")
        require(answer == "native", f"The restarted server answered {answer}")
        ask("last-shutdown", "SHUTDOWN", "NOSAVE")
        servers[1].wait(timeout=60)
    finally:
        for server in servers:
            if server.poll() is None:
                server.kill()
                server.wait(timeout=60)
    return ["redis-start", *(f"query-{name}" for name, _, _ in REDIS_CHECKS), "snapshot-reload", "shutdown"]


SMOKES = {"mariadb": smoke_mariadb, "postgresql": smoke_postgresql, "redis": smoke_redis}


def verify_windows_source(package, archive, evidence):
    """Check every image is built for the expected machine, then run the server from the final archive."""
    from runtime_packages.smoke import verify_windows_machines

    evidence = Path(evidence)
    evidence.mkdir(parents=True, exist_ok=True)
    # An emulated target serves the x64 build.
    machine = "x86_64" if package.get("emulated") else package["arch"]
    prefix = PurePosixPath(f"{package['service']}-{package['version']}")
    with zipfile.ZipFile(archive) as source:
        for name in source.namelist():
            path = PurePosixPath(name)
            if not path.is_relative_to(prefix) or ".." in path.parts or "\\" in name:
                raise ValueError(f"Unsafe Windows archive member: {name}")
        require(source.testzip() is None, "Corrupt Windows archive")
        missing = [
            name for name in REQUIRED[package["service"]] if str(prefix / name) not in source.namelist()
        ]
        require(not missing, f"The archive lacks {', '.join(missing)}")
    checks = check_zip(package["service"], archive, prefix)
    # A path with spaces, outside the build tree, like an installation's.
    scratch = Path(tempfile.mkdtemp(prefix="Fadogen smoke ", dir=os.environ.get("RUNNER_TEMP")))
    try:
        with zipfile.ZipFile(archive) as source:
            source.extractall(scratch / "install")
        root = scratch / "install" / prefix
        verify_windows_machines(root, machine, evidence)
        verify_imports(root, evidence, programs=PurePosixPath(REQUIRED[package["service"]][0]).parent)
        tests = SMOKES[package["service"]](package, root, scratch, evidence)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return {
        "archive_sha256": file_digest(archive),
        "pass": True,
        "tests": ["zip-integrity", *checks, f"PE-{machine}-images", "PE-imports-shipped", *tests],
        "level": "functional",
    }
