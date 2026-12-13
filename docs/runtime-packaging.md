# Runtime workflow migration

The remaining workflows had version-only update detection, duplicated publication
logic, and storage reads that treated any error as an empty catalogue. Several
scheduled workflows had been disabled after repository inactivity. Reactivating
them unchanged would not address those failure modes.

The shared runtime publisher now uses the same final-archive receipts and storage
transport as the service publisher. Failed targets retain their published entry;
successful targets advance independently. An unsuccessful read, upload or readback
prevents cleanup. Obsolete archives are removed only after all active references
are checked. Utility and PHP archives and catalogues use disjoint object
namespaces; services retain their own namespace. Mirrored sources are the one
namespace utilities, PHP and services share, so their publication jobs share one
concurrency group, described with the
[corresponding sources](native-packaging.md#corresponding-sources).

## Choices

- Garage and macOS sshpass reuse Homebrew bottles and their runtime dependencies.
- Composer uses its official PHAR and SHA-256. Typesense uses its official HTTPS
  archives. Typesense does not expose an independent SHA-256 release manifest;
  the resolver hashes its HTTPS response and the builder checks those frozen bytes.
  The archive carries the server alone, so the plan adds `LICENSE.txt` from the
  source tree at the release tag, hashed the same way, and the builder ships it as
  `LICENSE` at the package root. A plan without it is refused. Its corresponding
  source is the GitHub archive of the release tag, hashed at plan time and mirrored
  on binaries.fadogen.app. Composer and Reverb declare MIT in `runtimes.json`.
- Typesense links the libraries that the Bazel `WORKSPACE` of its release tag
  declares, and publishes none of their notices. The plan reads that `WORKSPACE`
  from the hashed tag archive, and `typesense-notices.json` classifies each of its
  repositories as linked into the server or used by the build alone, after the
  `BUILD` files of the tag. A repository the file does not name, or one it names
  that the `WORKSPACE` no longer declares, fails the plan. The plan also walks the
  build from the `typesense-server` target through the tag's `BUILD` and the
  `BUILD` the `WORKSPACE` gives each repository, a `build_file` of the tree or a
  `build_file_content`, following what each target links in every branch of a
  `select`, aliases and allocators included. A rule or macro it does not know, a
  list changed after its assignment or a label bound through `//external` fails
  the plan rather than going unread. A repository it reaches must be classified
  as linked: one listed as build-only, or one the `WORKSPACE` does not declare,
  fails the plan. A repository built from a `BUILD` file of its own ends the
  walk, so what it links in turn rests on the review. Each linked repository
  records the pin it was
  reviewed at, its SPDX license and its license files: a moved pin fails the plan
  until the new revision is reviewed. A Git repository gives its files from raw
  GitHub URLs at the pinned commit. A tag or branch pin names the commit it was
  reviewed at, the head of the branch on the release date for a branch, and the
  Typesense `release` it was resolved for. Planning another release resolves the
  pin again through the GitHub API: a tag must still name that commit, and a
  branch must name it as its newest commit both at the date of the release's
  commit and at its publication, the build having run between the two. Any other
  commit, or a branch the repository no longer has, fails the plan until the pin
  is reviewed for the new release. An archive gives the license files from its own
  bytes, checked against the `WORKSPACE` checksum, trying each mirror in turn as
  Bazel does. A library
  that keeps its license in the comment opening a source file names that file
  with `comment`. The builder writes `THIRD_PARTY.md` beside `LICENSE`, the
  repositories of the target's platform only, and qualification checks it lists
  libraries. A linked library under a copyleft license also adds its source to the
  mirrored corresponding sources. The notices are those each repository ships: a
  component it vendors without listing in its own license files is not covered.
- The Typesense server also compiles third-party code kept in its own tree. The
  plan reads the tag's `BUILD` from the same archive and follows the
  `typesense-server` target through its local targets, every branch of a
  `select` included, to the files it compiles. The `tree` section of
  `typesense-notices.json` lists each third-party component with its files, its
  SPDX license and where its text lives: comments of the file, by position, a
  license file of the upstream project at a commit, or a notice it writes, such
  as the attribution of Stack Exchange answers under CC BY-SA. A component with no
  known license records the gap instead. Files whose comments cite another
  project without copying from it are listed as Typesense's own, with the reason.
  Every listed file pins its credits, the comment lines naming a copyright, a
  license, an author, a URL or another origin: a compiled file with credits the
  section does not list, changed credits or a listed file the server no longer
  compiles fails the plan until reviewed. `THIRD_PARTY.md` reproduces each
  distinct text after the libraries.
- vp, the vite-plus command, comes from the platform package npm publishes for
  each target, `@voidzero-dev/vite-plus-cli-<platform>`, at the version npm tags
  `latest` for `vite-plus`. The plan refuses a version that is not X.Y.Z, a
  license other than the MIT `runtimes.json` declares, and a tarball URL other
  than the registry's own, then checks the downloaded bytes against the SHA-512
  integrity npm records. The archive keeps what the official installers keep:
  the binary, `vp-install-lock.yaml`, from which its first start installs the
  vite-plus package with pinned integrities, and on Windows `vp-shim.exe`, the
  trampoline its shims copy. The npm package has no license file, so the plan
  adds `LICENSE` from the repository at the release tag. vp is the one utility
  published for Windows x64, from `windows_targets`. Qualification runs the
  installers' hand-over, the binary setting itself up in a fresh home, then the
  version of the command it installed.
- vp and Garage are Rust binaries, and the MIT, Apache and BSD licenses of the
  crates they link ask for their notices to travel with every copy. Neither binary
  embeds `cargo auditable` data, so the build reads the crate set from the source
  tree the binary is built from: the vite-plus release tag, and the source archive
  of the Garage formula under the checksum Homebrew declares, both hashed at plan
  time. cargo-about resolves it for the package of the binary, its default
  features and the target triple of the archive, normal dependencies only, since
  build and dev dependencies are never linked. Every crate it reports must be one
  that Cargo.lock pins with the same version and source, or the build fails. The
  vite-plus workspace also lists its Node binding, which needs Rolldown and
  oxc-node trees its release checks out separately and the command never links:
  the members are narrowed to `crates/*` before resolution, under the nightly the
  tag pins, which the `bindeps` of its vite-task dependency need. The licenses
  accepted are those of `crate-notices.toml`; Garage adds its own AGPL in
  `runtimes.json`. A crate outside them fails the build. The archive carries the
  result as `THIRD_PARTY.md` beside the license of the tool, and qualification
  checks it lists crates.
- Reverb retains its Laravel application, dependency lock and tests in
  `fouteox/fadogen-reverb`. Binaries installs the exact committed lock and audits
  production dependencies before assembling the package. It never publishes a
  dependency update that it just created in an unmerged source checkout.
- PHP retains static-php-cli because the required native CLI/FPM extension set
  is not replaced by a generic PHP archive. The stable SPC release and its asset
  digests are pinned. PHP's full version and source checksum are planned before
  execution; the download snapshot determines recompilation. Xdebug's stable PECL
  release is planned the same way, as on Windows: SPC's own PIE resolution also
  takes pre-releases. A branch gets Xdebug once that release's `package.xml`
  declares it: a new PHP branch ships without Xdebug rather than waiting for a
  development tool, and gains it at the first run after a stable Xdebug supports
  it. An older branch outside that range fails the plan. Every library linked into PHP is compiled from its source:
  the download selection excludes suggestions, matching the build's extension
  set, and a failed source never falls back to a prebuilt library. Only build
  tools come prebuilt: pkg-config, and Zig on Linux, which SPC's doctor installs
  into the workspace from its recipes.
  A fix SPC has not released reaches the build through `spc.fixes` in
  `php.json`. Its `sources` pin the release of each library whose SPC recipe
  resolves an older one: the plan hashes the archive, SPC downloads it from that
  URL like php-src wherever the target links the library, and the lock records
  the pinned version, which the stale report reads. A recipe whose build must
  change too has a class in `.github/config/spc-registry`, a registry every SPC
  command loads after SPC's own through `SPC_REGISTRIES`. SPC 3.0.1 takes only
  builds from it: every download is settled before an outside registry loads.
  `spc.fixes.release` names the SPC release the fixes were written for: the plan
  refuses another, so raising `spc.version` means removing each fix the new
  release ships, then `spc.fixes` and the registry once none is left. For SPC
  3.0.1 they pin no source and only build ICU on macOS without the link time
  optimization its `runConfigureICU` turns on there: a PHP linked against that
  bitcode stops exporting the functions Xdebug looks up when it loads.
  Preparation runs the doctor, then the downloads, then reads SPC's download lock,
  `downloads/.cache.json`. The snapshot records each artifact's kind, version and
  bytes, checked against the hash SPC locked. Each artifact must come from the
  primary location SPC declares for it, as `spc dev:info --json` reports it, and
  php-src and Xdebug from their planned URLs. Downloads skip SPC's declared mirrors,
  and the lock check rejects a mirror, a prebuilt library or a local tree even if a
  later SPC falls back to one implicitly, as 2.x did when it served libiconv 1.19
  for 1.19.1 while ftp.gnu.org was unreachable. When a site fails, the download
  runs again after one minute, then after three, since ftp.gnu.org refuses
  connections for minutes at a time. A site can stay down much longer:
  download.osgeo.org, libtiff's only host, failed over and over for more than an
  hour on 2026-12-09. So when the download still fails, the artifact SPC names in
  the output log of its last attempt comes from the copy the catalogue ships on
  `binaries.fadogen.app`, when the catalogue ships one, through a custom URL, and
  the download runs again, every other source still from upstream. Each attempt
  logs under its own directory of `log/downloads`. SPC stops at the first artifact
  that fails, so a second site down costs another round. A download of each source
  alone cannot tell which site is down: during that outage, libtiff downloaded alone
  right after the build's third attempt had failed on it. That copy holds the
  bytes upstream served, checked against the SHA-256 the catalogue records, and
  preparation writes its version into SPC's lock, so the snapshot and the
  fingerprint read as they would have from upstream. The lock check accepts that
  URL for those sources only. The target's own record comes first, then the record
  of the other compiled service on the same branch and target, which a FrankenPHP
  never published relies on. The run shows each source taken from the catalogue as
  a warning. A source the catalogue does not ship, a Git tree, a download SPC
  programs itself or a failure that names no artifact still fails the preparation
  step: the target keeps its published package, and the next run retries.
  Compilation then reads only the snapshot.
  No locked version may move backwards. Preparation compares each artifact with the
  version the target's published package lists in its `sources`, and fails, naming
  both versions, when the new one is older: a lagging mirror, an SPC pattern that
  falls back to an older release, as ICU 77 stood in for 79, or an SPC release that
  pins lower. Git artifacts carry no comparable version and are left out, and so is
  an artifact the published package took from Git, such as libaom before SPC 3.0.1
  built its releases instead of its main branch. A wanted
  downgrade passes only when `downgrades` in `php.json` names the artifact with that
  exact version.
  A new PHP branch also ships before every extension compiles on it. `incompatible`
  in `php.json` records, for each branch, the extension releases whose build fails
  there, such as Redis 6.3.0 on PHP 8.6. Preparation first downloads those
  extensions alone, in `releases/`, and reads the release SPC resolves for each. An
  extension still at its recorded release is left out of the download, the build and
  the qualification, and the prepared package lists it under `withheld`. Its next
  release is compiled again with no change to the recipe: if that release fails
  too, the target fails and keeps its published package until `incompatible`
  records the new release. A record may only name the newest branches, as for a
  missing DLL, and an extension recorded on every branch fails the plan.
  After each publication, a separate job compares the oldest published version of
  each artifact with the newest stable release of the Homebrew formula that
  `homebrew` in `php.json` maps it to, its versioned formulae included. Each
  artifact behind opens one issue labelled `stale-dependency`, once for each pair
  of versions, closed ones included. The report never blocks publication: SPC pins
  some dependencies on purpose, and PHP's own releases must keep shipping. An
  artifact SPC locks without a version is read from its file name, and SQLite,
  whose file name encodes its version as digits only, stays out of the report
  until SPC locks one. A mapping that Homebrew no longer resolves is set aside so
  that the other dependencies are still reported, then fails the job.
  SPC sends `GITHUB_TOKEN` to some hosts outside GitHub, compiler-rt's download
  among them, so only the doctor and the main download receive it.
  Linux PHP is compiled by Zig against glibc 2.17 symbols, so it runs on any glibc
  distribution since then and can load shared extensions. The Zig target names its
  architecture, `x86_64-linux-gnu.2.17` or `aarch64-linux-gnu.2.17`, which selects
  the baseline CPU: a `native` target also took the build runner's CPU model, and
  the PHP it built died with SIGILL on CPUs without AVX-512. Qualification therefore
  runs PHP again under QEMU on the oldest models it supports, Nehalem for
  x86-64-v2 and Cortex-A53 for ARMv8.0. Its executables may need only the C runtime
  libraries of the system allowlist; any other dynamic library fails the build.
  Each package ships the license texts of PHP and every artifact linked into it.
  SPC 3.0.1 skips the texts it bundles itself, so the plan also pins SPC's source
  archive at the same tag, and the build copies those texts from it. An artifact
  left without a license text fails the build.
  Every source artifact also needs a license: the one SPC declares, or, where SPC
  declares none or `Custom`, the one `licenses` in `php.json` names. An artifact
  with neither fails the build, and so does one whose every alternative is GPL or
  AGPL, which PHP's license cannot be combined with.
  PHP links libiconv, GMP, unixODBC, libheif and libde265 statically, all under the
  LGPL, which asks for the means to relink as well. Each package therefore mirrors
  its complete input to `binaries.fadogen.app`: every source archive SPC
  downloaded, each Git tree as a reproducible `tar.gz` of the files Git checks out,
  with the submodules SPC initializes, and SPC's source at its release tag. A
  submodule SPC leaves uninitialized, such as the test data of libjxl, takes no
  part in the build and is left out. The build gathers these files before
  compiling, and `PROVENANCE.json` names them with the fadogen-binaries commit
  whose recipe built the archive. Prebuilt host tools are not linked into
  PHP and are not mirrored. Only the publication job writes under `sources/`: each
  build hands over, as a workflow artifact, the files the bucket lacks, and the
  publication checks them against the receipt before uploading. A record published
  without its sources is built again, since only a build gathers them.
- FrankenPHP is built beside each compiled PHP, one package per branch and Unix
  target, for the Octane server Fadogen runs in its Native mode. It takes its
  PHP's plan, the same version, extensions, Xdebug and sources, and builds SPC's
  `frankenphp` target with the packages `frankenphp` in `php.json` names, brotli
  and watcher. SPC builds it only on a thread-safe PHP, so it is a second
  compilation, in its own job. SPC refuses ext-imap in a thread-safe build, so
  `without` in `php.json` leaves it out of FrankenPHP, and only an extension the
  PHP builds may be named there. Its catalogue is
  `metadata-frankenphp-<os>-<arch>.json`, keyed by branch like PHP's. SPC resolves
  FrankenPHP's release like any other source. Preparation refuses one older than
  `minimum` in `php.json`, 1.13.2, the floor of Octane 2, and the record names the
  release under `frankenphp`. SPC downloads FrankenPHP's newest stable release, which
  enters the prepared sources: a new release changes the package's fingerprint, and
  the next scheduled run builds it. Homebrew's core has no FrankenPHP formula, so
  `homebrew` maps none and the stale-dependency report leaves it out. Go is a build tool, which SPC downloads from go.dev as its
  `go-xcaddy` tool, but the binary links Go's runtime and every module Caddy and
  FrankenPHP need. The package therefore ships, under `license/go/`, Go's license
  and the license texts of each module `go version -m` reads from the binary,
  copied from the module cache the build filled, and `SOURCES.txt` names where the
  exact source of each one is downloaded, which the MPL asks of a binary. A module
  without a license text, or under a GNU license, fails the build. SPC would add
  the Caddy modules of Mercure and Vulcain, both under the AGPL, which PHP cannot
  be combined with: the recipe keeps only the Brotli encoder that Octane's
  Caddyfile asks for, and builds with the `nomercure` tag, so FrankenPHP links no
  Mercure hub of its own. Qualification checks the release and
  the PHP version FrankenPHP reports, the release Laravel Octane reads from
  `frankenphp build-info`, below whose floor Octane would offer its own download,
  its thread safety, the extension probe through
  `frankenphp php-cli`, under QEMU on Linux too, and a worker that counts its
  requests and must answer 1, then 2. Before PHP 8.6, `php-cli` takes a script and
  no option, so its settings come from a `php.ini` that `PHPRC` names. Each receipt
  records the modules its PHP loaded, PHP's too. Publication holds back a
  FrankenPHP whose modules differ from those of its PHP less `without`, built in
  the same run or else published, and keeps its previous record. A PHP that leaves its published
  FrankenPHP behind is published. Both cases fail the publication job, which names
  them.
- On Windows, FrankenPHP is built beside each PHP package, one per branch, the
  way FrankenPHP's own Windows release is built, with engine `go`. Go compiles
  FrankenPHP's main package from its newest stable release, at or above
  `minimum`, against the thread-safe x64 ZIP and devel pack that windows.php.net
  publishes for the version of the PHP package, the same release built from the
  same sources and DLLs as its NTS ZIP: the plan refuses a thread-safe build of
  another version or compiler. It takes the thread-safe builds of the PECL DLLs
  the PHP package carries, and names in `without` each one not published yet,
  the latest stable Go from go.dev, Brotli and pthreads from vcpkg at the
  baseline of FrankenPHP's `vcpkg.json`, with the pkgconf cgo asks for Brotli's
  flags from the same vcpkg, and clang and lld of Visual Studio. PHP 8.3's
  `zend_call_stack.h` gets the `intrin.h` include PHP 8.4 added, as clang refuses
  the intrinsic it calls undeclared, and its `zend_portability.h` gives clang the
  `__vectorcall` of `ZEND_FASTCALL`, as 8.4's does, the convention under which
  `php8ts.dll` exports those functions. The objects of the CLI SAPI leave a copy of `php8embed.lib`,
  which Visual Studio 2026 packs ship as bitcode lld cannot read. When the symbol
  table of what remains still names PHP's thread-local cache pointer, which
  `php_embed.obj` defines before PHP 8.6, the definition FrankenPHP adds for 8.6
  is taken out of `frankenphp.c`. The tags
  `nomercure,novulcain,nowatcher` keep Mercure and Vulcain out, as on Unix, and
  the watcher library, which Fadogen's own watcher replaces. The archive holds
  `frankenphp.exe` beside the thread-safe PHP, less its executables, which would
  shadow the native `php` on the PATH of the server, and less what only a build
  links. FrankenPHP's Brotli DLLs replace PHP's, as in FrankenPHP's release.
  `license/` holds the texts of FrankenPHP, of the vcpkg ports and, as on Unix,
  of Go and its modules. Qualification and publication are those of the Unix
  FrankenPHP, against the modules of the Windows PHP of the branch.
- Windows PHP keeps the official NTS x64 ZIP. The manifest determines its compiler
  ABI; Xdebug and Redis versions and bytes are included in the fingerprint. Their
  publishers build the DLLs of a new PHP branch after its release, so a DLL may be
  missing only on the branches newer than every branch it ships for. The package
  and its catalogue record name each DLL it carries. A DLL missing on an older
  branch, or on every branch, fails the plan.
- All macOS packaging targets ARM64 on macOS 26 runners. Linux uses Ubuntu 24.04
  ARM64 and x64. PHP additionally executes on Windows x64; the previously migrated
  database Windows packages still have structural-only qualification.

The native PHP dependency check still requires its target runner and fresh source
downloads. Compilation is skipped when its completed input snapshot is unchanged.
This is not a claim that every daily check is free of downloads or runner time,
nor a guarantee of byte-identical builds across different compiler images.

## Qualification gates

The workflow runs on pull requests without R2 publication or production signing.
Only the final compressed archive is tested: extraction, movement to an unrelated
path containing spaces, execution and restart. The receipt binds those tested
bytes to the immutable source plan. macOS native tests deny Homebrew and installed
Fadogen runtimes; Linux checks dynamic bindings and hides Linuxbrew on its disposable
runner. Linux archives are then qualified again in `fedora:latest`; each host writes
its evidence to its own directory. PHP checks
its full selected extension set, the loading of each PECL extension it carries, CLI and FPM/CGI requests, SQLite persistence, Intl, Sodium and GD. FrankenPHP checks the same set, less the extensions `without` names, through
its embedded PHP, and a worker that keeps its state across requests. Windows runner execution does
not establish independence from the Microsoft runtime already on that image.

Reverb's source update must be merged before its new publication can pass the
production dependency audit. Its previous lock contains advisories. This migration
must not be used to bypass that gate.

The old PHP build manager, patch hooks and individual utility workflows are removed.
SPC's pinned source recipe already excludes the problematic libsodium release and
contains the Linux IMAP compiler adjustment. Since 3.0, SPC also ignores the
`ext/imap` stub that PHP 8.4 and 8.5 tarballs keep, so PECL imap needs no hook.
CI compilation remains the acceptance test for replacing those hooks.

## Fadogen integration boundary

Archive extraction layouts and existing metadata field names remain compatible
with Fadogen's current installers. A changed `deps` fingerprint produces a new
archive and catalogue digest even when the upstream version stays the same.
The application must compare that digest to offer a same-version update. The
previous datastore change covers databases; singleton orchestration still compares
only the version and needs a separate consumer change for Garage, Typesense and
Reverb. Publication alone does not implement that UI behavior.

## References

- [Composer downloads](https://getcomposer.org/download/)
- [static-php-cli 3 migration guide](https://github.com/crazywhalecc/static-php-cli/blob/3.0.0/docs/en/guide/migrate-from-v2.md)
- [Typesense installation](https://typesense.org/docs/guide/install-typesense.html)
- [Garage quick start](https://garagehq.deuxfleurs.fr/documentation/quick-start/)
- [Laravel Reverb](https://laravel.com/docs/12.x/reverb)
- [vite-plus installer](https://viteplus.dev/install.sh)
- [GitHub's macOS signing procedure](https://docs.github.com/en/actions/how-tos/deploy/deploy-to-third-party-platforms/sign-xcode-applications)
