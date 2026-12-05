## Why

Extraction agents start in per-job snapshot directories. Codex ACP uses its session directory to group conversations, so each extraction job appears as a separate workspace.

## What Changes

- Start local ACP and Pi extraction agents from the knowledge base's `kb/` directory.
- Group remote worker sessions under one persistent local `kb/` directory per server.
- Pass the per-job snapshot, skills, and candidate paths explicitly on extraction and validation repair turns.

## Capabilities

### Modified Capabilities

- `agent-knowledge-enhancement` covers shared agent working directories and per-job evidence and results.

## Impact

The extraction adapters, worker and profile verifier use the shared directory. Existing tasks and snapshots continue to use their original storage paths.
