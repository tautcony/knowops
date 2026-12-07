#!/bin/sh
set -eu

bundle_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
executable="$bundle_dir/kb-cli"
if [ ! -f "$executable" ] || [ ! -x "$executable" ]; then
    printf 'Place install.sh next to the executable extracted from the kb-cli archive.\n' >&2
    exit 1
fi
exec "$executable" _install-binary "$@"
