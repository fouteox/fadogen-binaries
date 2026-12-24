"""What each Windows archive keeps: the one list of files Fadogen leaves out, by service.

Smart App Control loads no executable or DLL that is neither signed nor known
to Microsoft's reputation service, and it checks every DLL a process loads.
Each unsigned image an archive carries is therefore one more file to sign.
An archive keeps what the application runs, what those programs load, and
what a project commonly asks of the server; the rest is left out here, and
nowhere else.

A rule is a glob over the path relative to the package root, with `*` inside
one path segment and `**` across segments, matched without regard to case as
Windows does. The first rule that matches a path decides; a path no rule
matches is kept. A service's rules either keep a short list and leave out the
rest of a folder, where Fadogen runs few of many programs, or name what they
leave out, where the vendor's tree is otherwise needed as it is.

`REQUIRED` names what the application runs, and `unresolved_imports` refuses
an image that imports a DLL neither the archive nor Windows provides: a rule
that leaves out a needed file fails the build, not the user.
"""

import re
import struct
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


@dataclass(frozen=True)
class Rule:
    keep: bool
    pattern: str
    why: str


def keep(pattern, why):
    return Rule(True, pattern, why)


def drop(pattern, why):
    return Rule(False, pattern, why)


# The client authentication plugins of MariaDB's client library. A server
# whose account uses another method than the native password asks the client
# to load one: kept so mariadb.exe reaches any server it is pointed at.
MARIADB_CLIENT_PLUGINS = [
    "auth_gssapi_client",
    "authentication_windows_client",
    "caching_sha2_password",
    "client_ed25519",
    "dialog",
    "mysql_clear_password",
    "parsec",
    "sha256_password",
]

RULES = {
    "mariadb": [
        keep("bin/mariadbd.exe", "The server Fadogen starts."),
        keep(
            "bin/mysqld.exe",
            "mysql_install_db.exe starts bin\\mysqld.exe to bootstrap the data directory "
            "(sql/mysql_install_db.cc), whatever the server is called.",
        ),
        keep("bin/server.dll", "The server itself: mariadbd.exe and mysqld.exe are stubs that load it."),
        keep("bin/mysql_install_db.exe", "Fadogen initializes the data directory with it on Windows."),
        keep("bin/mariadb.exe", "Fadogen creates a project's database with this client."),
        keep("bin/mariadb-dump.exe", "Backups of a native database, and the archive's smoke test."),
        keep("bin/mariadb-admin.exe", "Readiness probe and clean shutdown, as in the smoke test."),
        drop(
            "bin/*.exe",
            "The other programs: the mysql*.exe copies of the mariadb*.exe tools, the aria_* and "
            "myisam* table tools, mariadb-backup, the upgrade wizard and service, the test clients.",
        ),
        drop("bin/libcurl.dll", "Only the HashiCorp Vault key management plugin loads it."),
        drop("bin/zlib1.dll", "Only libcurl.dll loads it."),
        drop("bin/*.pdb", "Debug symbols."),
        keep("lib/libmariadb.dll", "MariaDB's C client library, for programs that link it."),
        *[
            keep(f"lib/plugin/{name}.dll", "Client authentication plugin: see MARIADB_CLIENT_PLUGINS.")
            for name in MARIADB_CLIENT_PLUGINS
        ],
        drop(
            "lib/plugin/**",
            "Server plugins Fadogen never loads: storage engines (ha_connect, ha_spider, ha_rocksdb, "
            "ha_sphinx, ha_federated...), key management, audit, password policies, and the test and "
            "example plugins of the compiled Arm64 build. The server's built-in engines and "
            "authentication need none.",
        ),
        drop("lib/*.lib", "Import libraries, only to link against MariaDB."),
        drop("lib/*.pdb", "Debug symbols."),
        drop("include/**", "C headers, which the Homebrew packages leave out too."),
        drop("share/*.jar", "The Java bridges of ha_connect, which is left out."),
    ],
    "postgresql": [
        drop("pgAdmin 4/**", "EnterpriseDB's graphical client up to PostgreSQL 18, with its own Python."),
        drop("pgAdmin_license.txt", "Goes with pgAdmin 4."),
        drop("pgAdmin_3rd_party_licenses.txt", "Goes with pgAdmin 4."),
        drop("StackBuilder/**", "EnterpriseDB's graphical installer of add-ons, which Fadogen never runs."),
        drop("StackBuilder_3rd_party_licenses.txt", "Goes with StackBuilder."),
        drop("bin/stackbuilder.exe", "Goes with StackBuilder."),
        drop("bin/wx*.dll", "The wxWidgets libraries only StackBuilder loads."),
        drop(
            "bin/test_cloexec.exe",
            "A test program of PostgreSQL's own build, which the Arm64 compilation installs.",
        ),
        drop("bin/testplug.dll", "A test library of PostgreSQL's own build."),
        drop("bin/libpq_*.exe", "libpq's own test programs."),
        drop("bin/pg_regress*.exe", "PostgreSQL's regression test drivers."),
        drop("bin/isolationtester.exe", "PostgreSQL's isolation test driver."),
        drop("bin/*.lib", "Import libraries, only to link against PostgreSQL."),
        drop(
            "lib/pgxs/**",
            "The build system and test drivers for compiling extensions, which Homebrew's package "
            "keeps for a compiler Windows users do not have.",
        ),
        drop("lib/pkgconfig/**", "Build metadata, only to link against PostgreSQL."),
        drop("lib/*.lib", "Import libraries, only to link against PostgreSQL."),
        drop("lib/*.a", "Static libraries, only to link against PostgreSQL."),
        drop("doc/**", "Documentation sources, which the Homebrew packages leave out."),
        drop("include/**", "C headers, which the Homebrew packages leave out."),
    ],
    "mysql": [
        drop(
            "lib/plugin/debug/**",
            "Debug builds of the plugins, which only mysqld-debug.exe loads; Oracle's ZIP does not "
            "ship that server, so every one of them imports a program the archive lacks.",
        ),
        drop(
            "bin/*-debug.dll",
            "Debug builds of Abseil and Protocol Buffers, for the same server: they import the debug "
            "C++ runtime, which only Visual Studio installs.",
        ),
    ],
    "redis": [
        drop("redis-benchmark.exe", "A load generator Fadogen never runs."),
        drop("redis-check-aof.exe", "An offline repair tool Fadogen never runs."),
        drop("redis-check-rdb.exe", "An offline repair tool Fadogen never runs."),
    ],
    "php": [
        drop("deplister.exe", "Lists the DLLs a program imports, a debugging aid."),
        drop("phpdbg.exe", "PHP's interactive debugger SAPI; Xdebug serves debugging."),
        drop("php8phpdbg.dll", "Goes with phpdbg.exe."),
        drop("php-win.exe", "The console-less CLI; Fadogen runs php-cli.exe and php-cgi.exe."),
        drop("ext/php_dl_test.dll", "An extension of PHP's own test suite."),
        drop("ext/php_zend_test.dll", "An extension of PHP's own test suite."),
        drop(
            "ext/php_pdo_firebird.dll",
            "Firebird's PDO driver, which loads only beside a Firebird client the user installs; "
            "neither the modules field nor the app's php.ini lists it.",
        ),
        drop(
            "ext/php_oci8*.dll",
            "Oracle's driver, which PHP's Windows ZIPs carry since 8.3.38; it loads only beside an "
            "Oracle client the user installs, and neither the modules field nor the app's php.ini lists it.",
        ),
        drop("ext/php_pdo_oci.dll", "Oracle's PDO driver: see php_oci8."),
        drop("ext/php_snmp.dll", "SNMP, which neither the modules field nor the app's php.ini lists."),
        drop(
            "ext/php_com_dotnet.dll",
            "COM and .NET, which neither the modules field nor the app's php.ini lists.",
        ),
    ],
    "frankenphp": [
        keep("frankenphp.exe", "The server Fadogen starts."),
        drop(
            "*.exe",
            "The programs of the thread-safe PHP ZIP. The app puts this directory first on the PATH "
            "of its server, where a php.exe would shadow the native PHP of the version.",
        ),
        drop("*.bat", "Launchers of the programs left out."),
        drop("*.phar", "Launched by the .bat files left out."),
        drop("*.lib", "Import libraries, only to link against PHP."),
        drop("php8apache2_4.dll", "PHP as an Apache module."),
        drop("php8phpdbg.dll", "PHP's interactive debugger SAPI."),
        drop(
            "pthreadVCE3.dll",
            "vcpkg's pthreads port builds three flavours; frankenphp.exe imports pthreadVC3.dll only.",
        ),
        drop("pthreadVSE3.dll", "See pthreadVCE3.dll."),
        drop("ext/php_dl_test.dll", "An extension of PHP's own test suite."),
        drop("ext/php_zend_test.dll", "An extension of PHP's own test suite."),
        drop(
            "ext/php_pdo_firebird.dll",
            "Firebird's PDO driver, which loads only beside a Firebird client the user installs; "
            "neither the modules field nor the app's php.ini lists it.",
        ),
        drop(
            "ext/php_oci8*.dll",
            "Oracle's driver, which PHP's Windows ZIPs carry since 8.3.38; it loads only beside an "
            "Oracle client the user installs, and neither the modules field nor the app's php.ini lists it.",
        ),
        drop("ext/php_pdo_oci.dll", "Oracle's PDO driver: see php_oci8."),
        drop("ext/php_snmp.dll", "SNMP, which neither the modules field nor the app's php.ini lists."),
        drop(
            "ext/php_com_dotnet.dll",
            "COM and .NET, which neither the modules field nor the app's php.ini lists.",
        ),
    ],
}

# What the application runs from each archive, and what the smoke tests run.
REQUIRED = {
    "mariadb": [
        f"bin/{name}"
        for name in [
            "mariadbd.exe",
            "mysqld.exe",
            "server.dll",
            "mariadb.exe",
            "mysql_install_db.exe",
            "mariadb-dump.exe",
            "mariadb-admin.exe",
        ]
    ],
    "mysql": ["bin/mysqld.exe", "bin/mysql.exe"],
    "postgresql": [
        f"bin/{name}.exe"
        for name in ["postgres", "initdb", "psql", "pg_ctl", "pg_dump", "pg_restore", "pg_isready"]
    ],
    "redis": ["redis-server.exe", "redis-cli.exe"],
    "php": ["php-cli.exe", "php-cgi.exe"],
    "frankenphp": ["frankenphp.exe", "php8ts.dll", "pthreadVC3.dll"],
}

# DLLs an image may import without the archive carrying them. Windows itself
# provides these, as the API sets do. ICU ships in System32 since Windows 10
# 1903 as icuuc.dll and icuin.dll, which MariaDB's build imports.
SYSTEM_LIBRARIES = {
    "advapi32.dll",
    "bcrypt.dll",
    "bcryptprimitives.dll",
    "combase.dll",
    "comctl32.dll",
    "comdlg32.dll",
    "crypt32.dll",
    "dbghelp.dll",
    "dnsapi.dll",
    "dwmapi.dll",
    "gdi32.dll",
    "gdiplus.dll",
    "hid.dll",
    "icuin.dll",
    "icuuc.dll",
    "imagehlp.dll",
    "imm32.dll",
    "iphlpapi.dll",
    "kernel32.dll",
    "mscoree.dll",
    "msimg32.dll",
    "mswsock.dll",
    "netapi32.dll",
    "normaliz.dll",
    "ntdll.dll",
    "odbc32.dll",
    "ole32.dll",
    "oleacc.dll",
    "oleaut32.dll",
    "pdh.dll",
    "psapi.dll",
    "rpcrt4.dll",
    "secur32.dll",
    "setupapi.dll",
    "shell32.dll",
    "shlwapi.dll",
    "ucrtbase.dll",
    "user32.dll",
    "userenv.dll",
    "uxtheme.dll",
    "version.dll",
    "winmm.dll",
    "winspool.drv",
    "wldap32.dll",
    "ws2_32.dll",
    "wsock32.dll",
}
# The Visual C++ runtime, which windows_runtime.py adds to an archive.
RUNTIME_LIBRARY = re.compile(r"(?:vcruntime140|msvcp140|concrt140|vccorlib140)\w*\.dll")
# The machine field of a PE image, by architecture.
WINDOWS_MACHINES = {"x86_64": 0x8664, "arm64": 0xAA64}
# Libraries a user installs for an optional module, which is loaded only when
# used: Firebird's client for pdo_firebird, should it come back, and the Perl, Python and Tcl of
# PostgreSQL's procedural languages.
OPTIONAL_LIBRARIES = {
    "php": re.compile(r"fbclient\.dll"),
    "frankenphp": re.compile(r"fbclient\.dll"),
    "postgresql": re.compile(r"(?:perl5\d+|python3\d*|tcl\d+t?)\.dll"),
}


def _pattern(glob):
    parts = []
    for index, segment in enumerate(glob.lower().split("/")):
        last = index == len(glob.split("/")) - 1
        if segment == "**":
            parts.append(".*" if last else "(?:[^/]+/)*")
            continue
        regex = "".join(
            "[^/]*" if char == "*" else "[^/]" if char == "?" else re.escape(char) for char in segment
        )
        parts.append(regex if last else regex + "/")
    return re.compile("".join(parts))


_COMPILED = {service: [(rule, _pattern(rule.pattern)) for rule in rules] for service, rules in RULES.items()}


def rule_for(service, relative):
    """The rule that decides `relative`, a path below the package root, or None when none does."""
    path = PurePosixPath(relative).as_posix().lower()
    for rule, pattern in _COMPILED.get(service, []):
        if pattern.fullmatch(path):
            return rule
    return None


def kept(service, relative):
    rule = rule_for(service, relative)
    return rule is None or rule.keep


def prune_tree(service, root):
    """Delete the files below `root` the service's rules leave out; return their relative paths."""
    root = Path(root)
    removed = []
    for path in sorted(root.rglob("*")):
        if path.is_file() and not kept(service, path.relative_to(root).as_posix()):
            path.unlink()
            removed.append(path.relative_to(root).as_posix())
    # Folders a rule emptied, such as pgAdmin 4, go too.
    for path in sorted((path for path in root.rglob("*") if path.is_dir()), reverse=True):
        if not any(path.iterdir()):
            path.rmdir()
    return removed


def _pe_header(data):
    """The offset of the PE signature of an image."""
    if len(data) < 64 or data[:2] != b"MZ":
        raise ValueError("Not a PE image")
    offset = struct.unpack_from("<I", data, 0x3C)[0]
    if len(data) < offset + 24 or data[offset : offset + 4] != b"PE\0\0":
        raise ValueError("Not a PE image")
    return offset


def pe_machine(data):
    """The machine a PE image is built for."""
    return struct.unpack_from("<H", data, _pe_header(data) + 4)[0]


def linker_version(data):
    """The version of the linker that wrote a PE image, which is the toolset's for MSVC."""
    offset = _pe_header(data)
    if len(data) < offset + 28:
        return (0, 0)
    return tuple(data[offset + 26 : offset + 28])


def imported_libraries(data):
    """The DLL names a PE image imports, from its import and delay-import directories.

    An image too short to hold an import directory imports nothing.
    """
    offset = _pe_header(data)
    sections = struct.unpack_from("<H", data, offset + 6)[0]
    optional_size = struct.unpack_from("<H", data, offset + 20)[0]
    optional = offset + 24
    if optional_size < 2:
        return []
    magic = struct.unpack_from("<H", data, optional)[0]
    directories = optional + (112 if magic == 0x20B else 96)
    base = struct.unpack_from("<Q", data, optional + 24)[0] if magic == 0x20B else 0
    if magic != 0x20B and optional_size >= 32:
        base = struct.unpack_from("<I", data, optional + 28)[0]
    count = struct.unpack_from("<I", data, directories - 4)[0] if optional_size >= 96 else 0
    table = optional + optional_size
    mapping = [struct.unpack_from("<8xIIII", data, table + 40 * index) for index in range(sections)]

    def file_offset(rva):
        for virtual_size, address, raw_size, raw in mapping:
            if address <= rva < address + max(virtual_size, raw_size):
                return raw + rva - address
        raise ValueError(f"RVA 0x{rva:x} lies in no section")

    def name_at(rva):
        start = file_offset(rva)
        return data[start : data.index(b"\0", start)].decode("ascii")

    names = []
    # Directory 1 is the import table, 13 the delay-import table.
    for index, size, name_field in [(1, 20, 3), (13, 32, 1)]:
        if count <= index:
            continue
        rva = struct.unpack_from("<I", data, directories + 8 * index)[0]
        if not rva:
            continue
        entry = file_offset(rva)
        while True:
            fields = struct.unpack_from(f"<{size // 4}I", data, entry)
            if not any(fields):
                break
            name = fields[name_field]
            # A delay-import descriptor of an old linker holds addresses, not RVAs.
            if index == 13 and not fields[0] & 1 and name >= base:
                name -= base
            names.append(name_at(name))
            entry += size
    return names


def unresolved_imports(service, images, shipped):
    """The imports of `images` that neither `shipped` nor Windows provides.

    `images` maps a relative path to the bytes of an EXE or DLL, `shipped` is
    every file name the archive carries. Returns {path: [DLL names]}.
    """
    shipped = {name.lower() for name in shipped}
    optional = OPTIONAL_LIBRARIES.get(service)
    missing = {}
    for path, data in sorted(images.items()):
        try:
            names = imported_libraries(data)
        except (ValueError, struct.error) as error:
            raise ValueError(f"{path}: {error}") from error
        for name in names:
            lower = name.lower()
            if (
                lower in shipped
                or lower in SYSTEM_LIBRARIES
                or lower.startswith(("api-ms-", "ext-ms-"))
                or (optional and optional.fullmatch(lower))
            ):
                continue
            missing.setdefault(path, []).append(name)
    return missing


def newer_than_runtime(images):
    """The images whose toolset is newer than the Visual C++ runtime among them.

    Microsoft supports a runtime at least as recent as the toolset of every
    image that loads it, and no older one.
    """
    runtime = next(
        (data for path, data in images.items() if PurePosixPath(path).name.lower() == "vcruntime140.dll"),
        None,
    )
    if runtime is None:
        return []
    return sorted(
        path
        for path, data in images.items()
        if linker_version(data) > linker_version(runtime)
        and any(RUNTIME_LIBRARY.fullmatch(name.lower()) for name in imported_libraries(data))
    )


def check_zip(service, archive, prefix):
    """Refuse an archive that keeps a file the rules leave out, lacks a required file,
    or holds an image whose imports nothing resolves. Returns the names of the checks."""
    prefix = PurePosixPath(prefix)
    with zipfile.ZipFile(archive) as source:
        members = [
            (info, PurePosixPath(info.filename).relative_to(prefix).as_posix())
            for info in source.infolist()
            if not info.is_dir()
        ]
        relative = {path for _, path in members}
        left_out = sorted(path for path in relative if not kept(service, path))
        if left_out:
            raise ValueError(f"Files the rules leave out were packaged: {', '.join(left_out[:10])}")
        missing = [path for path in REQUIRED.get(service, []) if path not in relative]
        if missing:
            raise ValueError(f"The archive lacks {', '.join(missing)}")
        images = {
            path: source.read(info) for info, path in members if path.lower().endswith((".exe", ".dll"))
        }
    unresolved = unresolved_imports(service, images, {PurePosixPath(path).name for path in relative})
    if unresolved:
        raise ValueError(f"Images import DLLs the archive does not ship: {unresolved}")
    newer = newer_than_runtime(images)
    if newer:
        raise ValueError(
            f"Images need a newer Visual C++ runtime than the archive carries: {', '.join(newer)}"
        )
    return ["left-out-files-absent", "required-files-present", "PE-imports-resolved"]


def digest_files():
    """The files whose content decides what a Windows archive holds, for the packager digests."""
    folder = Path(__file__).parent
    return {name: folder / name for name in ["windows_files.py", "windows_runtime.py"]}
