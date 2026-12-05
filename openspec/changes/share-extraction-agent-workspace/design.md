## Context

The worker holds a separate snapshot for every job. ACP uses the snapshot for both the subprocess working directory and the session directory. Pi uses the snapshot as its subprocess working directory. This couples session grouping to job storage.

## Goals

- Group sessions for a knowledge base in one directory.
- Keep frozen evidence, skills, and candidate files specific to their jobs.

## Decisions

- Local workers and profile verification use the workspace's `kb/` directory. ACP passes the same directory to the subprocess and to `session/new`.
- Remote workers use a stable local cache directory keyed by the server URL because the server's filesystem path may be unavailable to the worker. Each downloaded snapshot continues to live in its own temporary directory.
- Prompts identify an absolute snapshot directory, manifest, and candidate path. Evidence references in the manifest are resolved relative to the snapshot. Skills are loaded from the frozen job copy. The host keeps responsibility for validation and publication.
