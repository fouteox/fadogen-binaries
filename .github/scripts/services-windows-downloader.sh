#!/usr/bin/env bash
# Repackage the existing vendor distributions into Fadogen's Windows layout.
# The plan resolves the vendor URL and its top-level directory. vendor.py then
# leaves out of the ZIP the files windows_files.py names.
set -euo pipefail

service="${1:-}"
version="${2:-}"
url="${3:-}"
source_root="${4:-}"
if [[ ! "$service" =~ ^[a-z]+$ || ! "$version" =~ ^[0-9]+(\.[0-9]+)+$ \
    || ! "$url" =~ ^https:// || ! "$source_root" =~ ^[A-Za-z0-9._-]+$ ]]; then
    echo 'Usage: services-windows-downloader.sh <service> <numeric-version> <https-url> <source-root>' >&2
    exit 1
fi

output="$PWD/${service}-${version}-windows-x86_64.zip"
workspace=$(mktemp -d)
trap 'rm -rf "$workspace"' EXIT
echo "Downloading $url" >&2
curl -fSL --retry 3 --retry-delay 5 -o "$workspace/source.zip" "$url"
unzip -q "$workspace/source.zip" -d "$workspace/extracted"
mv "$workspace/extracted/$source_root" "$workspace/${service}-${version}"
(cd "$workspace" && zip -rq "$output" "${service}-${version}")
echo "$output"
