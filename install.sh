#!/bin/sh
# Install from an extracted offline release.
set -eu

bundle_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
case "$(uname -s)" in
    Darwin) os=macos ;;
    Linux) os=linux ;;
    MINGW*|MSYS*|CYGWIN*) printf 'kb-cli: use install.ps1 in Windows PowerShell.\n' >&2; exit 1 ;;
    *) printf 'kb-cli: unsupported operating system.\n' >&2; exit 1 ;;
esac
case "$(uname -m)" in
    arm64|aarch64) arch=arm64 ;;
    x86_64|amd64) arch=x64 ;;
    *) printf 'kb-cli: unsupported CPU architecture.\n' >&2; exit 1 ;;
esac

if [ ! -f "$bundle_dir/bundle-platform" ] ||
    [ "$(cat "$bundle_dir/bundle-platform")" != "$os-$arch" ] ||
    [ ! -x "$bundle_dir/python/bin/python3.12" ]; then
    printf 'kb-cli: extract and run install.sh from the %s-%s offline release.\n' "$os" "$arch" >&2
    exit 1
fi
exec "$bundle_dir/python/bin/python3.12" -I -X utf8 "$bundle_dir/install_bundle.py" "$@"
