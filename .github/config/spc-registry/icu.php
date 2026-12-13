<?php

declare(strict_types=1);

// The macOS build of ICU from static-php-cli 3.0.1, static-php-cli's code under
// the MIT license, Copyright (c) 2022-2023 Jerry Ma, with link time optimization
// turned off. runConfigureICU of ICU 79 compiles MacOSX with -flto, and a PHP
// linked against that bitcode no longer exports the PHP functions a shared
// extension such as Xdebug looks up when it loads.

namespace Fadogen\SpcRegistry;

use StaticPHP\Attribute\Package\BuildFor;
use StaticPHP\Attribute\Package\Library;
use StaticPHP\Package\LibraryPackage;
use StaticPHP\Package\PackageBuilder;
use StaticPHP\Util\FileSystem;

#[Library('icu')]
class icu
{
    #[BuildFor('Darwin')]
    public function buildDarwin(LibraryPackage $lib, PackageBuilder $builder): void
    {
        // runConfigureICU puts its own flags first, so -fno-lto overrides its -flto.
        shell()->cd($lib->getSourceDir() . '/source')
            ->exec("CFLAGS=-fno-lto CXXFLAGS=-fno-lto ./runConfigureICU MacOSX --enable-static --disable-shared --disable-extras --disable-samples --disable-tests --prefix={$lib->getBuildRootPath()}")
            ->exec('make clean')
            ->exec("make -j{$builder->concurrency}")
            ->exec('make install');

        $lib->patchPkgconfPrefix(patch_option: PKGCONF_PATCH_PREFIX);
        FileSystem::removeDir("{$lib->getLibDir()}/icu");
    }
}
