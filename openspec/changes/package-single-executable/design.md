## Context

The build job already supplies a wheel containing the Web UI. A platform job can install that wheel with its locked dependencies into an isolated build environment and freeze the result.

## Goals

The extracted executable runs from any directory on its target platform. Copying, replacing, or removing it manages the program independently of a knowledge workspace.

## Decisions

- Use PyInstaller in one-file mode. The release archive retains the platform and version in its name and preserves Unix execute permissions. It contains the standalone executable and its platform-specific installer at the root.
- Collect workspace resources, migration scripts, the Web UI, and ripgrep explicitly. At startup the executable extracts the private runtime into a temporary location.
- Use a shared command builder for the CLI subprocesses used by MCP and the Worker supervisor. The Python distribution still launches the CLI as a module.
- Include the shell installer on Unix and the PowerShell installer on Windows. Both call the same offline installation command in the extracted executable.
- Copy releases into a user-owned version directory and atomically activate the command with a symbolic link on Unix or a hard link on Windows. Users migrating from the old runtime-layout installer use its uninstaller first.

## Risks / Trade-offs

One-file startup includes temporary extraction. The release smoke test exercises a relocated executable and checks workspace initialization, search, Web UI, and MCP calls.
