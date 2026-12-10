## Context

Release builds already produce a portable application wheel with compiled Web assets. A runtime and several dependencies are platform-specific, and the CLI invokes ripgrep for search.

## Goals

Install, upgrade, and uninstall on an offline target with the platform's standard shell. Preserve concurrent readers and exclusive writers on every supported platform.

## Decisions

- Build the wheel once and assemble each archive on a runner with the target OS and architecture. Package a uv-managed CPython installation, wheel dependencies including MCP, and the native ripgrep executable. Keep uv and GitHub authorization on the acquisition and build side.
- Use each archive's Python to run a shared installer. Stage files in the user installation directory and activate them by replacing the launcher after the copy completes. The former version remains available if the copy fails.
- Use `flock` on POSIX and `LockFileEx` on Windows. Preserve blocking shared and exclusive semantics on the same workspace lock path.
- Use Windows process-tree termination for extraction timeouts. Enable the existing curses UI with the Windows curses port on x64 and send a Windows console break when stopping supervised workers.

## Risks / Trade-offs

Platform archives are larger than wheels. Release CI builds and smoke-tests each archive, including native Windows x64. Git-based synchronization continues to use the existing Git installation and source access.
