# Service packaging migration

## Decision and scope

Keep Fadogen's native, independently versioned services and existing Rust installer.
Replace the Unix database/cache source builds with one bottle resolver, one runtime
assembler, two binary-format relocation backends and a common verification and
publication path. Windows remains a vendor repackage; PHP remains a source build
through static-php-cli. This migration changes how the services are manufactured,
not how users obtain them.

Windows vendors publish on their own schedule, and none publishes a checksum worth
more than the archive beside it. `.github/config/windows-vendors.json` therefore
pins the version and the SHA-256 of each archive: the plan serves that version, the
build refuses any other content, and the checksum enters the fingerprint. The
workflow Windows vendor archives reads the versions Homebrew serves every night and
proposes the pins of those the vendor publishes in a pull request, which a
maintainer reviews. Until it merges, the published archive stays and the run summary
of Package Services reports the lag. The workflow needs the repository setting that
lets GitHub Actions create pull requests.

A Windows package is the vendor archive under Fadogen's root directory, minus the
files `native_packages/windows_files.py` leaves out. That module is the one list,
by service, of what every Windows archive keeps: the vendor repackages, the
archives compiled for Windows Arm64, PHP and FrankenPHP all apply it. Smart App
Control loads no executable or DLL that is neither signed nor known to
Microsoft's reputation service, and it checks every DLL a process loads, so each
unsigned image an archive carries is one more file to sign. An archive keeps what
the application runs, the DLLs those programs import, and what a project commonly
asks of the server; each rule says why. In short:

- MariaDB keeps its server (`mariadbd.exe`, `mysqld.exe`, which
  `mysql_install_db.exe` starts, and `server.dll`), `mysql_install_db.exe`, the
  `mariadb`, `mariadb-dump` and `mariadb-admin` clients, `libmariadb.dll` and the
  client authentication plugins. The `mysql*.exe` copies of the other tools, the
  Aria and MyISAM tools, the backup, the upgrade wizard, the server plugins and
  storage engines, the headers and the import libraries are left out.
- PostgreSQL keeps `bin`, `lib` and `share`, without pgAdmin 4, StackBuilder and
  the wxWidgets libraries only StackBuilder loads, the test programs of
  PostgreSQL's own build, the documentation sources, headers, `pgxs` and the
  import and static libraries.
- PHP leaves out `phpdbg`, `php-win.exe`, `deplister.exe`, the two extensions of
  PHP's own test suite, and the Firebird, Oracle, SNMP and COM extensions, which
  neither the `modules` field nor the application's `php.ini` lists; FrankenPHP also every
  program of the thread-safe ZIP but `frankenphp.exe`, and the two pthreads
  flavours it does not import. No extension the `modules` field lists is left out:
  that is a product decision.
- MySQL keeps every file, which Oracle signs, but the debug builds of its plugins
  in `lib/plugin/debug` and of the libraries beside its programs: only
  `mysqld-debug.exe` loads them, and Oracle's ZIP does not ship that server.

Programs compiled with MSVC import the Visual C++ runtime, which Windows does not
provide. `native_packages/windows_runtime.py` puts it beside the programs of every
archive whose images import it, the vendor repackages, the compiled archives, PHP
and FrankenPHP alike, so none depends on a Redistributable the user would install.
The DLLs come from one package Microsoft publishes for Visual Studio, pinned by URL
and SHA-256. A runtime serves the images of its own toolset and of earlier ones:
the check below refuses an image linked by a later toolset, and the pin then moves.

Redis is compiled with MSYS2 instead (`native_packages/msys2.py`), and its archive
carries `msys-2.0.dll`, not the Visual C++ runtime.
`.github/config/msys2.json` pins every package of that toolchain by version and
SHA-256, with the source of the runtime. The build unpacks them into a directory of
its own and uses nothing of the MSYS2 the runner image installs. The pins enter the
fingerprint of the archive. They move when a maintainer runs the command below and
commits the result, for a security fix of the runtime for instance:

```sh
uv run --locked python .github/scripts/package-services.py update-msys2
```

Every archive is checked after it is written: it must hold no file a rule leaves
out, every file `REQUIRED` names, and no image importing a DLL that neither the
archive nor Windows provides, apart from a few optional runtimes, such as
Firebird's client or the Perl, Python and Tcl of PostgreSQL's procedural
languages. A rule that leaves out a needed library fails the build, not the user.
The packager digests of the Windows vendor, source and PHP targets cover both
modules, so changing a rule or the runtime repackages every Windows archive on the
next production run.

The removed implementation maintained service recipes, transitive dependency
recipes, source patches, upstream recipe synchronization, duplicate bottle/source
builders and tests of those obsolete paths. The remaining maintenance includes
upstream availability, runtime dependency closure, package layout, signing,
platform compatibility and functional qualification. Repackaging does not remove
those responsibilities or make all vendor distributions interchangeable.

## Findings from the previous implementation

- Partial publication already existed. Successful platforms were uploaded despite
  other jobs failing; an all-or-nothing release was not the cause of all retries.
- The metadata job checked out a different revision from the synchronized build
  jobs and recalculated dependency fingerprints. A successful build could therefore
  be labelled with stale inputs and selected again on the following schedule.
- Failed input downloads were sometimes treated as empty metadata, and update
  failures were suppressed. The replacement fails closed on storage errors.
- Formula synchronization tracked versions but could not eliminate maintenance of
  upstream compiler fixes and dependency recipes.

## Compiled Windows Arm64 majors

No vendor builds the servers for Windows Arm64. Where a major's own source
supports MSVC on Arm64, the `compiled` key of the Arm64 target names it, and the
plan gives it the `source` engine on that key's runner instead of the emulated x64
archive. The plan takes the upstream source release of the Homebrew version, with
Homebrew's checksum when it names the same file, and its fingerprint covers that
checksum, the vcpkg release the libraries come from, the parser generator and the
builder itself (`native_packages/windows_source.py`).

The job compiles vcpkg's ports for a release-only triplet, then the service, runs
the service's own regression suites against the build (a test that `mysql-test-run` passes on its retry counts as passed, one whose last attempt fails fails the build), and installs it in the
vendor archive's layout. vcpkg keeps a binary archive per port ABI, which the
workflow caches, so an unchanged library is not compiled again. Verification runs
on the same runner: every EXE and DLL must be an image of the target machine, then
the archive is extracted to a path with spaces and the server is initialized,
started, queried and dumped. A pull request plans these packages too, since they
are compiled rather than repackaged.

## Input and output contracts

A plan records the selected service major, exact version, OS/architecture, formula,
component bottle digests, source references and packager digest. Build jobs reject
code changes after planning. Each output receipt carries the same fingerprint and
the digest of the compressed bytes actually tested. Metadata accepts only receipts
matching that plan and verification digest.

Runtime kegs remain distinct, preserving relative PostgreSQL resource lookup and
avoiding accidental overwrites of similarly named libraries. Mach-O dependencies
become `@loader_path` references. ELF dependencies use `$ORIGIN` paths and the
system interpreter. Linux also bundles GCC's shared runtimes, including libatomic,
without retaining the compiler or its build-tool dependency tree. Unresolved or
ambiguous dependencies are errors.

SQL wrappers compute `basedir`, plugin, socket and PID paths relative to the package
and data directory. MariaDB has two narrowly guarded installer quoting changes.
It also pre-registers `#rocksdb` with `--ignore-db-dir`, the configuration used in the
previous functional qualification. The MySQL recipe being replaced did not enable
MeCab; vendor-only optional modules are not implicitly added to the new contract.
PostgreSQL and pg_ctl on Linux export the private Perl module paths before
initializing the embedded interpreter. No global Homebrew prefix or user
configuration is rewritten.

The metadata schema keeps `latest`, `sha256`, `filename` and `deps`, and adds
`deprecationDate` and `disableDate`, described below. Archive names become content-addressed. The first release rebuilds the configured catalogue
because its packaging fingerprint changes. Subsequent schedules select only changed
inputs, failed/missing entries or explicitly forced service lines.

## Catalogue lifecycle

The application is not released, so publication does not preserve obsolete
catalogues or archives for older clients. The service configuration defines the
supported services, major versions and platform exclusions. A filtered packaging
run does not retire the other configured platforms.

Publication reads the current catalogues from R2, incorporates verified published
receipts and removes entries outside that configuration. A supported entry whose
replacement failed keeps its last published package. The publisher then writes
the current catalogues with HTTP revalidation requested and reads them back before
deleting anything. A publication error or a different remote snapshot stops cleanup.

After successful reconciliation, retired platform catalogues are removed, followed
by recognized service archives no longer referenced by the current catalogues, then
by mirrored sources that no catalogue lists anymore.
PHP archives, independent utility packages and unrelated bucket objects are outside
this cleanup. Reconciliation also runs when no package needs rebuilding. There is
no separate compatibility catalogue or archive-retention period.

## Signed catalogues

A catalogue names the archives an installation runs and their digests. Each is
published as `signed/<name>`, a JSON document of two strings:

- `signed` is the text the signature covers: a JSON object with the `name` of the
  catalogue, the time it was `issued` in seconds since the epoch, and the `catalogue`.
- `signature` is what `ssh-keygen -Y sign` gives for that text, in the namespace
  `catalogue@fadogen.app`.

A reader verifies the signature against `.github/config/catalogue-signers`, then
the name, so one catalogue cannot stand for another, and refuses one issued before
the last it accepted. To check a catalogue by hand:

```sh
curl -fsS https://binaries.fadogen.app/signed/metadata-composer.json > sealed.json
jq -j .signed sealed.json > content.json
jq -j .signature sealed.json > content.sig
ssh-keygen -Y verify -f .github/config/catalogue-signers -I catalogue@fadogen.app \
  -n catalogue@fadogen.app -s content.sig < content.json
```

Every job reads the sealed catalogues and verifies them, the publication included:
it never signs again a content someone else wrote to the bucket. The open
`metadata-*.json` copies serve the readers that do not verify yet. No job reads
one, but to tell whether it still says what the sealed catalogue does.

The private key is the `CATALOGUE_SIGNING_KEY` secret of the `publish` environment.
To replace it, first add the new public key to `catalogue-signers` and to the
application, then change the secret once that version of the application is in use,
and remove the old key last.

## Deprecated and disabled majors

Homebrew retires a formula in three steps: it deprecates it, then disables it, then
deletes it. Its documentation defines the deprecation date as the start of a warning
period, from which the formula should no longer be used, and the date is not
necessarily the upstream end of support: `postgresql@14` was deprecated on
2025-11-12, one year before PostgreSQL 14's last release, as its formula states. The
disable date is when Homebrew stops building and installing the formula, so when a
repackaged archive stops receiving updates. Homebrew does not publish the upstream
end of support itself.

The plan records both dates of the formula serving each configured major, and
publication rewrites the major's entry of every platform catalogue, rebuilt or not,
with `deprecationDate` and `disableDate`, `null` when Homebrew announces none.
Fadogen stops offering a deprecated major for new installations and marks the
installed ones, and reports a disabled one as no longer receiving updates.

A major is retired once Homebrew maintains no formula serving it: either every such
formula is disabled, or none remains while a newer major of the service is
maintained. The family of formulae is read from the unversioned formula and from
every configured versioned one, since PostgreSQL has no unversioned formula. A
retired major is not a failure. It plans no package, so its published archives stay
served, frozen at their last version, and keep being referenced by the catalogue. Its
disable date is never later than the run: Homebrew's when it has passed, otherwise
the one already published, otherwise the day the retirement is observed. A formula
Homebrew has since deleted therefore keeps the dates it was published with.

A production run opens one issue per retired major, titled after the formula family
and labelled `end-of-life`. Issues are matched by title across open and closed ones,
so the maintainer is told once. Withdrawing the archives is the explicit removal of
the major from `services.json`, after which the next reconciliation deletes them like
any other unreferenced archive. The application must keep a way to install a retired
major: a project coming back from a container needs the same major to copy its data.

## Corresponding sources

binaries.fadogen.app publishes the corresponding source of every package under a
GPL, LGPL or AGPL license next to the package, so the source offer never depends on
an upstream mirror staying online.

A package needs its sources when the SPDX expression of one of its components names
a GPL, LGPL or AGPL identifier, unless every such identifier carries a
`WITH GCC-exception-*` clause, which lifts the source obligation of the GCC runtime
libraries. Each bottle of a Homebrew closure is tested on its own, so an LGPL
library linked into MariaDB is covered like MariaDB. The test reads the expression
Homebrew publishes, and a component without one fails its package. Vendor archives
carry none: the Windows target of `services.json` declares one per service, and
`runtimes.json` one per utility outside Homebrew. A missing declaration fails the plan.

For a copyleft Homebrew bottle, the plan names:

- the stable source archive, with the checksum the API publishes;
- the formula file at the API's tap commit, checked against `ruby_source_checksum`,
  since it carries Homebrew's build flags;
- the patches the formula applies on the bottle's platform, an external one with its
  checksum and one from the tap with `local_patch_checksums`;
- the resources the formula declares, read from the formula file because the API
  omits them. A resource without a literal url and sha256 fails the package.

Any of them without a checksum fails the package, reported as unavailable, rather
than mirroring unverified bytes. Windows MariaDB and MySQL name the vendor's source
release of the archive's version. Windows Redis names the release it is compiled
from, unmodified, and the source package of the MSYS2 runtime it ships, which is
under the LGPL. A source URL Homebrew
publishes for the same version keeps Homebrew's checksum; any other is hashed at plan
time. Libraries a vendor bundles inside its archive, such as those of EnterpriseDB's
PostgreSQL build, are not examined.

Two runtimes link copyleft libraries that their own source does not hold. Typesense
links the libraries its Bazel `WORKSPACE` declares, which its library notice reviews,
see [runtime packaging](runtime-packaging.md). Each linked library whose reviewed
license is copyleft adds its source on the platforms that link it: the archive the
`WORKSPACE` checksums, or the GitHub archive of the pinned commit, hashed at plan
time. Garage links crates from crates.io beside its own. `runtimes.json` names the
copyleft ones under `mirrored`, and the plan adds each crate archive at the version
and checksum its Cargo.lock pins. The build fails when cargo-about reports a crate
from crates.io under a copyleft license that list does not name.

Sources stay out of the package fingerprint, so naming them rebuilds nothing.
Publication lists them on every catalogue entry built from the plan's inputs, rebuilt
or not, as `sources`, a list of `{ "name", "url", "sha256" }`: `name` is the
component the file belongs to and `url` is
`https://binaries.fadogen.app/sources/<sha256>/<file>`. A PHP entry also gives each
source's `version` when SPC locked one. An entry built from other
inputs, after a failed rebuild or for a retired major, keeps the sources it was
published with.

Publication uploads each source the bucket lacks before writing any catalogue,
after checking its bytes against the planned digest, and R2 checks them again on
upload. A key already present is never uploaded again, so MariaDB stores its source
once for every platform. When a source cannot be mirrored, every package needing it
keeps its published entry and its new archive stays unreferenced; the rest is
published, then the job fails with the keys it could not mirror.

Sources are shared by the service and utility catalogues. Once a publication has
read its catalogues back and removed its own obsolete objects, it reads every
catalogue of the bucket and deletes the `sources/` keys that none lists. The service,
utility and PHP publication jobs share one concurrency group, so no cleanup reads a
catalogue that another publication is replacing.

## Signing Windows images

Smart App Control loads no executable or DLL that is neither signed by an authority
Microsoft recognizes nor known to its cloud reputation, and it checks every DLL a
process loads. Catalogue
files (`.cat`) are no way out: installing one needs administrator rights and is
meant for managed machines. `native_packages/signing.py` signs the images of every
new Windows archive, whoever builds it: the vendor repackages and the compiled
Arm64 majors in Package Services, PHP, FrankenPHP and vp in Package Runtimes.

- **Where.** The `sign` command runs in the packaging job, after the build and
  before the verification whose digest is published, because a signature and its
  timestamp change the bytes, so the archive's SHA-256 and its name. Only a job
  whose package was selected reaches it: an archive whose fingerprint has not
  changed is never rebuilt, so never signed again.
- **What.** Every EXE and DLL without an Authenticode certificate table is signed.
  An image its publisher signed (Microsoft's runtime, Oracle, EnterpriseDB) is
  left as it is. Each distinct content is signed once per archive.
- **Cache.** Each signed file is kept under `signatures/<SHA-256 of the unsigned
  file>` in the bucket binaries.fadogen.app serves, which no cleanup touches. A
  library shared by versions, archives or architectures (ICU, OpenSSL, Brotli,
  nghttp2, the emulated x64 archives of Windows on Arm) takes its signature from
  there. A cached file is used only if, its signature removed, it is byte for byte
  the unsigned file; a signer's output is checked the same way before it is
  cached.
- **Signer.** The repository variable `WINDOWS_SIGNING` names it. Unset or
  `dry-run`, the default, nothing changes: the job log, the run summary and
  `<id>-evidence/signing.json` list what would be signed. A real provider (Azure Artifact Signing, SSL.com eSigner or Certum
  SimplySign, once one is chosen) is a class registered in `PROVIDERS`, with one
  `sign(paths)` method that signs and timestamps a batch in place. It reads its
  secrets from the environment, which the workflow passes only from a protected
  GitHub environment, and prints no secret. It also needs the credentials of the
  bucket for its cache and lease, which no job that runs upstream code holds: the
  step then moves to a job of its own, between the build and the publication. Pull
  requests always run the dry run.
  A name with no provider behind it fails the job instead of publishing unsigned
  archives.
- **One session at a time.** A real signing session holds a lease,
  `signatures/lock.json`, created with a conditional write that only one job can
  win, across jobs and workflows. The lease of a job that died is taken over after
  thirty minutes, with a write conditional on its ETag.
- **Turning it on.** A real signer enters the fingerprint of every Windows package
  (`signing` beside `packager`), so setting `WINDOWS_SIGNING` rebuilds and signs
  each Windows archive once, on the next production run, and never again until
  the signer changes. The dry run adds nothing to the fingerprint.

## Republishing Windows archives

The plan rebuilds a published package when its version (`latest`) or its
fingerprint (`deps`) differs from the catalogue, or when it is forced: Package
Services takes `force_rebuild` (`mariadb@12 redis`), Package PHP and Package
Runtimes take `force`, which rebuilds every package of the workflow. The
fingerprint covers the frozen inputs and the packager digest. For Windows, that
digest covers `windows_files.py` and `windows_runtime.py`, with `vendor.py` for the
vendor archives, `windows_source.py` for the compiled ones, and `php.py` for the
Windows packages of PHP and FrankenPHP.

So a change to what an archive keeps needs no forced run. Its merge on `main`
starts Package Services and Package PHP, whose path filters cover the scripts.
Every Windows package plans a new fingerprint and is rebuilt, verified, published,
then referenced by the catalogue, and the archives it replaces are deleted after
reconciliation. The macOS and Linux packages keep their fingerprints and are not
rebuilt. The compiled Arm64 majors compile again, two and a half hours each at
most, and the vendor repackages take minutes. A forced run is only for an archive
whose fingerprint did not change.

The application keeps each installation's version and archive SHA-256:

- **Databases and Redis.** A changed SHA-256 for the same version is offered as an
  update (`has_update`: `minor != latest || archive_sha256 != sha256`). On the
  user's action, the app stops the service, downloads and checks the new archive,
  replaces the install directory, keeps the data directory, records the new digest
  and restarts the service. It does not initialize again. A failed digest check
  leaves the installation as it was.
- **PHP.** The same holds through `installed_php_versions.archive_sha256`. A row
  installed before that column existed is offered the published archive once.
- **FrankenPHP.** The app compares its `.archive-sha256` marker with the catalogue
  when PHP is updated, and reinstalls on a difference.
- **vp.** No digest is recorded, and only a newer version is offered. A republished
  vp of the same version therefore reaches no existing installation: a signed vp
  reaches users with its next release.

## Qualification status

Local experiments and GitHub's PR jobs are separate evidence. Successful earlier
prototype tests do not certify the production implementation in this PR. The
committed runtime verifier repeats the required checks on each newly generated
archive. Results, commands, server logs and backup/restore evidence are retained
as workflow artifacts, with the tested archive checksum.

The PR does not execute production signing or R2 publication. Those paths require
the main-branch secrets. Windows execution and a full graphical Fadogen installation
are outside the checks implemented here; the Windows gate explicitly reports
`structural-only`. No live application data or installed runtime is used by tests.

## Sources

- [Homebrew bottles](https://docs.brew.sh/Bottles): prebuilt packages and relocation.
- [Homebrew JSON API](https://docs.brew.sh/Querying-Brew): formula and bottle metadata.
- [Homebrew source](https://github.com/Homebrew/brew): reference relocation behaviour;
  this packager uses private runtime paths instead of installing a Homebrew prefix.
- [GitHub-hosted runners](https://docs.github.com/en/actions/reference/runners/github-hosted-runners):
  ARM64/macOS/Linux labels and public standard-runner availability.
- [R2 S3 API](https://developers.cloudflare.com/r2/api/s3/api/) and
  [consistency model](https://developers.cloudflare.com/r2/reference/consistency/):
  publication, listing, deletion and the distinction between direct bucket reads
  and cached custom-domain responses.

The platform/version catalogue is resolved live by the plan job. Missing bottles
remain visible failures, not an invitation to silently revive source compilation.
