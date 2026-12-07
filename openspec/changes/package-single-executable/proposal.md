## Why

Offline releases currently expose the runtime, support files, and installers as separate files. A single native executable lets users move or replace the program as one file.

## What Changes

- Assemble each platform release around one executable containing Python, dependencies, ripgrep, Web UI, and workspace resources.
- Keep the platform archives and include one executable named `kb-cli` or `kb-cli.exe` alongside its installer.
- Run MCP queries and supervised Workers through the same executable.
- Use the bundled installer to place the executable on PATH.

## Capabilities

### New Capabilities

- `single-executable-distribution` provides a movable executable for offline use on each release platform.

### Modified Capabilities

None.

## Impact

The change affects platform packaging, release smoke tests, version reporting, and internal CLI subprocess launches. The wheel remains available for Python environments.
