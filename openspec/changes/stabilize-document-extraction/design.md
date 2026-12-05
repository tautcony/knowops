## Context

The parser registry, committed document files, independent jobs database and derived index already provide the necessary boundaries. Drift occurs where code routes a parser twice, reconciles source fragments differently across execution modes or publishes extraction results independently for each entry point.

## Decisions

- Validate a complete set of parser units before writing staging. Preserve existing unit keys and let workbooks retain a surviving sheet key after a split. Apply source item updates for each chunk under the workspace lock.
- Use the public parser interface for CodeGraph reprocessing. Persist the render mode explicitly and keep a compatibility reader for old staging.
- Publish extraction artifacts in core and commit metadata last. Use the applied job ID as the publication marker and reuse the same job for index retries. Keep author edits and the legacy Markdown display format supported.
- Keep document freshness separate from matching a requested profile. Preserve existing refresh behavior for supplemental automatic references. Skip derived fingerprint comparison for explicit base-only snapshots.
- Give the core store ownership of the jobs database schema. Keep web transaction behavior and idempotency responses compatible.

## Risks and validation

Validate existing workspace shapes, split transitions, parser rebuild, both approval entry points, evidence changes, and index failure after publication with integration tests and fault injection.
