## Why

The CLI depends on POSIX workspace and worker primitives. Installing a wheel also requires a Python environment and access to a package index. Provide complete platform archives for offline machines, including machines running native Windows.

## What Changes

- Publish archives containing the Python runtime, application, Web UI, dependencies, and ripgrep. Install and maintain them with Shell or PowerShell.
- Implement shared and exclusive workspace locking on Windows.
- Use Windows process controls and UTF-8 for worker subprocesses and query output.
- Verify the released wheel and installation lifecycle on Windows x64.

## Capabilities

### New Capabilities

- `offline-installation` provides local installation, version selection, and removal from platform archives.
- `native-windows` provides PowerShell installation and native workspace and worker operation on Windows x64.

### Modified Capabilities

None.

## Impact

- The GitHub Release gains platform archives and depends on an installation matrix.
- Windows uses the platform-specific `windows-curses` dependency for the existing worker TUI.
- Workspace layout, database schema, and queue contracts are preserved.
