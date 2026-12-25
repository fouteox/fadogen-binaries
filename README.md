# Fadogen Binaries

Native runtimes downloaded by [Fadogen](https://github.com/fouteox/fadogen-app).
Database and cache engines are **repackaged from Homebrew bottles**, together with
their runtime dependencies. Users do not install Homebrew. PHP continues to use
static-php-cli. Composer, Garage, sshpass, Typesense, Reverb and vp share one runtime
packager and publisher; PHP reuses its verification and publication workflow.

## Service catalogue

| Service | Major lines | macOS ARM64 | Linux ARM64 / x86_64 | Windows x86_64 |
| --- | --- | --- | --- | --- |
| MariaDB | 10, 11, 12 | Homebrew | Homebrew | MariaDB archive |
| MySQL | 8, 9 | Homebrew | Homebrew | Oracle archive |
| PostgreSQL | 15-19 | Homebrew | Homebrew | EnterpriseDB archive |
| Redis | 8 | Homebrew | Homebrew | Compiled from the Redis release |
| Valkey | 9 | Homebrew | Homebrew | Unavailable |

Windows Arm64 has its own catalogue, `metadata-services-windows-arm64.json`. No
vendor builds these servers for Windows Arm64. A major whose source supports MSVC
on Arm64 is compiled from its upstream source release on the `windows-11-arm`
runner, the majors that the `compiled` key of the Arm64 target lists. Every other
entry serves an x86_64 archive, marked `"emulated": true`, which Windows on Arm
runs under emulation.

| Service | Native on Windows Arm64 | Why the other majors stay emulated |
| --- | --- | --- |
| PostgreSQL | 19, compiled with Meson and MSVC against vcpkg's OpenSSL, ICU, libxml2, libxslt, LZ4, Zstandard and zlib, after its regression and isolation suites pass | MSVC on AArch64, and the memory barriers it needed, entered PostgreSQL in 19 only |
| MariaDB | 10, 11 and 12, compiled with CMake and MSVC, bundling wolfSSL, zlib and PCRE2 as its x64 archive does, after the `main` suite of mysql-test-run passes | |
| MySQL | None | Oracle does not support the platform, and the community patches were never merged |
| Redis | None | Its Windows build needs the runtime of MSYS2, which has no Arm64 port |

Redis publishes no Windows build. It calls `fork` to save its data set, which
Windows does not offer, so it is compiled for x64 on `windows-2025` with the GCC of
[MSYS2](https://www.msys2.org), whose runtime brings Cygwin's `fork`. The suites of
Redis that cover its data types, scripting, persistence and shutdown must pass
before the archive is made. It holds `redis-server.exe`, `redis-cli.exe` and
`msys-2.0.dll`, the runtime they load.

An archive compiled with MSVC keeps the layout of the vendor's x64 archive, holds every
library it loads, all checked to be Arm64 images, and the license text of each
in `licenses/`. Its libraries are all under permissive licenses, and the build
refuses a vcpkg port whose reviewed license is missing or copyleft. Before
publication, the archive is extracted to a path with spaces on `windows-11-arm`,
then initialized, started, queried and dumped as the application does, MariaDB 11 and 12 over TLS.

`.github/config/services.json` is the catalogue. The resolver picks the highest
published formula within each configured major: MySQL 8 can resolve to `mysql@8.4`
even when the unversioned formula has moved to a different major. Missing bottles
are reported as unavailable; they never trigger a source compilation or remove a
previously published platform entry.

Every catalogue entry carries the two lifecycle dates Homebrew announces for the
formula serving the major, `null` when none is announced. `deprecationDate` starts
Homebrew's warning period, sometimes a year before upstream support ends;
`disableDate` is the day Homebrew stops building the formula, so the day the
archive stops receiving updates. Neither is the upstream end of support, which
Homebrew does not publish. When Homebrew stops maintaining a major, because every
formula serving it is disabled or none is left while a newer major is maintained,
the plan records the major as retired instead of failing. Nothing is rebuilt: the
published archives stay served on every platform, frozen at their last version, with
a `disableDate` no later than the run. A production
run opens one GitHub issue per retired major, labelled `end-of-life`, and never opens
it again, even once closed. Removing the major from `services.json` withdraws its
archives on the next run. A major above every maintained formula is still reported
as unavailable, being either unreleased or misconfigured.

The service matrix drops Intel Macs. Fadogen's intended macOS baseline is 27;
packaging currently uses the standard ARM64 macOS 26 runner and selects an older
compatible bottle where available. Linux qualification uses Ubuntu 24.04 on both
architectures. PHP also uses a Windows x64 runner to execute its CLI and CGI, and a
Windows Arm64 runner for its Arm64 build.

## Other runtimes

| Runtime | Source | Qualification |
| --- | --- | --- |
| Composer | Official PHAR and SHA-256 | Version, project validation, offline installation |
| Garage | Homebrew bottles with runtime dependencies | Single-node S3 upload/download, restart, persisted object |
| Typesense | Official macOS/Linux archives, with the GPL-3.0 text of the release tag, the license files of the libraries its `WORKSPACE` links and the license texts of the third-party files its server compiles from its own tree | Health, version, collection indexing, search after restart |
| sshpass | Homebrew macOS ARM64 bottle | Version and controlling-terminal password exchange |
| Reverb | Committed source and Composer lock from [`fouteox/fadogen-reverb`](https://github.com/fouteox/fadogen-reverb) | WebSocket upgrade, subscription, signed event broadcast, restart |
| vp | npm platform packages of [vite-plus](https://github.com/voidzero-dev/vite-plus), checked against npm's SHA-512, with the MIT text of the release tag, on Windows x64 and Arm64 too | Self-setup probe, self-setup into a fresh home, version of the installed command |
| PHP | Pinned stable static-php-cli on Unix; official NTS x64 ZIP on Windows x64; on Windows Arm64, which windows.php.net does not build, the same release compiled with the PHP SDK against the Arm64 dependency series of windows.php.net, with Redis and Xdebug, and every EXE and DLL checked to be Arm64 | CLI and FPM/CGI requests, extensions, SQLite persistence, Intl, Sodium, GD, Xdebug |
| FrankenPHP | static-php-cli's `frankenphp` target on PHP's plan, thread safe, without ext-imap, which SPC refuses there, nor Mercure and Vulcain, under the AGPL, on macOS and Linux. On Windows, Go builds FrankenPHP's source as its own Windows release does, against the official TS x64 ZIP and devel pack of the PHP package's version, with the TS PECL DLLs and the Brotli and pthreads DLLs of vcpkg. On Windows Arm64 the job first compiles that TS PHP from the PHP package's sources. Both carry the license texts of Go and its modules | Release and PHP version, the release Octane reads from `build-info`, the PHP extension probe, a worker keeping its state, the modules of the branch's PHP |

`.github/config/runtimes.json` selects utilities; `.github/config/php.json` selects
maintained PHP branches, extensions and the exact SPC release with upstream
checksums. The utility resolver hashes upstream bytes even when the version stays
unchanged. Homebrew runtime dependency bottles participate in the same fingerprint.
The Composer PHAR used to install Reverb is also pinned in its input plan.

Reverb's Laravel application and dependency updates remain in its own repository.
Dependabot proposes committed lockfile updates there. Binaries packages only the
resolved main commit, runs `composer install` and the production dependency audit,
and refuses a changed lockfile. No generated app key, initialized database, private
environment or build-time configuration cache is published. The checked-in public
local defaults remain available for Fadogen's existing launch contract. Reverb and
Composer use Fadogen's PHP interpreter; they do not embed another PHP installation.

The PHP workflow checks daily rather than every six hours. PHP.net's supported
branches bound the configured catalogue. Each native target resolves the required
sources and its build tools, then hashes those inputs before deciding whether
compilation is necessary. This still starts native runners and downloads
sources on an unchanged check; it avoids repeating compilation, not all runner time.
Optional sources that are not built are excluded. Full PHP versions and their
official source checksums are frozen; no mutable nightly SPC executable is used.
Windows planning pins PHP, Xdebug and Redis bytes. A new PHP branch may ship before
Xdebug or the Redis DLL supports it, and gains them once they do. A DLL missing on
an older branch fails the plan. On macOS and Linux, an extension release that does
not compile on a new branch is recorded under `incompatible` in `php.json`: that
branch leaves the extension out until its next release, which it compiles again.
SPC or extension-policy upgrades are explicit configuration changes.

## Build and verify locally

The scripts use only the Python standard library. Install uv at the version pinned
in `pyproject.toml`, then run `uv sync --locked --managed-python` to install the
Python version pinned in `.python-version` and the tools in `uv.lock`. Run on the target architecture:
macOS needs `otool`, `install_name_tool` and `codesign`; Linux needs `patchelf`,
`readelf` and `ldd`. Functional tests also use the system `openssl`. Homebrew itself
is not invoked or installed by the packager.

```sh
uv run --locked --no-dev python .github/scripts/package-services.py plan \
  --services postgresql --majors 18 --os darwin --arch arm64 \
  --output package-plan.json
uv run --locked --no-dev python .github/scripts/package-services.py build \
  --plan package-plan.json --id postgresql-18-darwin-arm64
uv run --locked --no-dev python .github/scripts/package-services.py verify \
  --plan package-plan.json --id postgresql-18-darwin-arm64
```

`dist/` contains the final archive, its JSON receipt and qualification evidence.
The default macOS signature is ad hoc. Production requires a Developer ID identity
and a temporary keychain; every Mach-O file is signed and verified before packaging.
Never install or test over an existing database's data directory.

The runtime keeps private `Cellar/<formula>/<version>` directories to avoid library
name collisions, with relative `bin`, `lib`, `share` and `opt` links. Fadogen keeps
its existing archive extraction and launch contract. SQL launchers resolve the
package location, private sockets and plugin paths; they preserve caller overrides.
MariaDB's installer has a guarded quoting correction for paths containing spaces.
Build-only headers, static archives, manuals and tests are removed; license files
and extension resources are retained. `PROVENANCE.json` records every input URL,
checksum, formula revision/source and relocation performed.

## Publication

The scheduled job checks for changes daily; it does not rebuild identical inputs.
A frozen JSON plan is shared by packaging, verification and publication. Dependency
bottle checksums and packager changes affect the fingerprint; unrelated Homebrew
tap commits do not. Metadata is never recomputed from a different checkout or
restated without building the corresponding archive.

Each successful job tests the **final compressed archive** after extraction and
movement to a path with spaces, attests those exact bytes and hands them to the
publication job with their receipt. Archive names include the full SHA-256. That job
uploads each archive, rereads the current metadata and merges the entries whose
archive is in the bucket. Supported entries
whose replacement failed keep their published package. Production runs are serialized; storage access
errors fail the job instead of replacing metadata with an empty object.

The publisher reconciles every catalogue with the configured services, majors and
platforms, including runs with no rebuild or an OS filter. After publishing and
rereading the current catalogues, it deletes retired platform catalogues and
recognized service archives that are no longer referenced. The application is not
released; no compatibility catalogue or historical archive retention is maintained.
An unsuccessful publication or a different remote snapshot prevents cleanup.
Unrelated R2 objects and archives belonging to PHP or independent utilities are
outside its scope. `update-metadata` provides a local preview without deleting objects.
GitHub stores small plans, receipts and test evidence for seven days, and the
archives on their way to the publication job for one day, not a permanent
multi-gigabyte cache.

Every package under a GPL, LGPL or AGPL license, and every such library in a
Homebrew closure, has its corresponding source mirrored on binaries.fadogen.app under
`sources/<sha256>/<file>`: the upstream archive, and for Homebrew the formula file
with its patches and resources. Each catalogue entry lists them under `sources`, and
the publisher uploads them before any catalogue refers to them, then deletes those no
catalogue lists anymore. See [corresponding sources](docs/native-packaging.md#corresponding-sources).

Only the publication job of a production run receives the credentials of the bucket.
It runs in the `publish` GitHub environment, where the `R2_*` secrets belong, with
`main` as its only deployment branch. It runs no upstream code: the packaging jobs hand it their verified archives and receipts as
workflow artifacts. Every other job reads the catalogues over HTTPS, as the
application does.

A catalogue is published sealed, under `signed/<name>`: its content, its name and its
date, signed with a key that job alone receives. The credentials of the bucket are
therefore not enough to make the application install another archive. See
[signed catalogues](docs/native-packaging.md#signed-catalogues).

Pull requests run packaging and qualification without signing secrets, R2 access or
attestations. Windows repackages vendor archives whose version and SHA-256 the
repository pins, leaves out the files Fadogen does not use
(`native_packages/windows_files.py`, see [the packaging notes](docs/native-packaging.md)),
ships the Visual C++ runtime they import, and adds ZIP integrity, required
executable, PE x64 and PE import checks. **These are structural checks, not
Windows execution tests.** A missing release, source-only ZIP or incorrect layout
fails instead of being published as a working runtime. The archives compiled here,
Redis among them, are run on Windows before publication.

Before a new Windows archive is verified and published, its unsigned images go
through the signing step, a dry run until a certificate provider is chosen. Each
distinct content is signed once and cached. See
[signing Windows images](docs/native-packaging.md#signing-windows-images) and
[republishing Windows archives](docs/native-packaging.md#republishing-windows-archives).

## Python environment

All Python workflow steps use the shared
`.github/actions/setup-uv` action. Its Astral action revision is pinned, uv reads its
required version from `pyproject.toml`, and Python reads `.python-version`.
`uv sync --locked` rejects a missing or stale lockfile. Commands use `uv run --locked`;
packaging excludes development dependencies, while the test job installs the locked
Ruff release. Only the test job enables the small dependency cache. No global Python
environment is modified. PHP source builds may install compiler prerequisites on
disposable CI runners; local builds do not request SPC's system auto-fixes.
Python or tool upgrades are explicit repository changes,
separate from the daily refresh of Homebrew runtime components.

## Tests

```sh
uv run --locked python -m unittest discover -s tests/python -v
uv run --locked ruff check .github/scripts/package-*.py .github/scripts/native_packages .github/scripts/runtime_packages tests/python
uv run --locked ruff format --check .github/scripts/package-*.py .github/scripts/native_packages .github/scripts/runtime_packages tests/python
```

The offline regression suite covers dependency resolution, immutable inputs,
partial publication, checksums, archive extraction, relocation, SQL launcher
arguments and storage failures. Runtime qualification exercises initialization,
TLS certificate verification (including rejection of an unrelated CA), SQL
backup/restore, extensions, two independent instances and persistence after restart.
PostgreSQL tests Perl on both Unix platforms and Tcl on macOS, matching Homebrew.
Linux PostgreSQL launchers also resolve the bundled Perl module directories.
Redis tests JSON, Bloom, Search and TimeSeries. MariaDB tests Mroonga full-text search with TokenMecab and RocksDB
where provided by the formula. MySQL uses classic SQL and disables its default
shared X Plugin socket unless the caller overrides it.

On macOS, sandbox-exec denies access to Homebrew and installed Fadogen runtimes.
On Linux, all ELF bindings are checked against the package and an explicit system
library allowlist; CI additionally hides Linuxbrew before execution. The same
archive is then qualified again in a stable Fedora container, which does not
install `libcrypt.so.1`, so a library borrowed from the build host fails there.
Linux still bundles GCC's shared C++/atomic runtimes and requires the distribution's glibc and loader: this is not a promise
of compatibility with every Linux distribution or Alpine/musl.

See [the migration assessment](docs/native-packaging.md) for scope and evidence.
