# Spec Delta

## MODIFIED Requirements

### Requirement: Human-Lock Isolation and Merge Workflow
The system SHALL replace the explicit `lock_human_edits` toggle with automatic conflict detection based on `governance.machine_body_hash` (the SHA-256 of the last machine-committed `doc.md`) while keeping `source.content_hash` immutable on human edits: upstream changes SHALL overwrite directly and refresh `machine_body_hash` when `sha256(doc.md) == machine_body_hash`, SHALL write `doc.md.proposed` and `doc.meta.proposed.json` when `sha256(doc.md) != machine_body_hash` (falling back read-only to legacy `lock_human_edits` only for pre-upgrade docs lacking `machine_body_hash`), and SHALL resolve conflicts via `kb-cli merge <doc_id> [--diff | --accept-proposed | --keep-human]` or Web merge delegating to `core/pipeline/merge_review.py`.

#### Scenario: Upstream update on human-locked document
- **WHEN** an upstream source change arrives for a document whose committed `doc.md` differs from `governance.machine_body_hash`
- **THEN** `doc.md` and published metadata in `doc.meta.json` are not overwritten, `doc.md.proposed` and `doc.meta.proposed.json` are written, `governance.revision` increments by 1, and `kb-cli pipeline run` exits with code `3` if conflicts remain

#### Scenario: Upstream update on unedited document overwrites directly
- **WHEN** an upstream source change arrives for a document whose `sha256(doc.md)` equals `governance.machine_body_hash`
- **THEN** `doc.md` is overwritten with the new machine output, `source.content_hash` and `governance.machine_body_hash` are updated, and no `.proposed` files are created

#### Scenario: Human Web edit preserves source.content_hash and activates conflict protection
- **WHEN** a user edits and saves `doc.md` via `core/pipeline/doc_edit.py` (`PUT /api/docs/{doc_id}`)
- **THEN** `doc.md` is updated, `governance.revision` increments by 1, `source.content_hash` and `governance.machine_body_hash` remain unchanged, and the next upstream change automatically produces `.proposed`

#### Scenario: Accepting proposed update resets baseline and preserves relations
- **WHEN** the user runs `kb-cli merge <doc_id> --accept-proposed` (or Web merge)
- **THEN** `doc.md` is replaced with the proposed body, `governance.machine_body_hash` and `source.content_hash` update to the accepted baseline, and latest committed `relations[]`, `curated`, and `llm_tags` are preserved

#### Scenario: Accepting proposed update preserves post-staging relation edits
- **WHEN** a user adds or edits a human relation on a locked document after `.proposed` was generated and then runs `kb-cli merge <doc_id> --accept-proposed`
- **THEN** the merged `doc.meta.json` retains the latest committed `relations[]` rather than reverting to the stale `.proposed` relations

#### Scenario: Custom merge sets machine_body_hash to upstream proposed body
- **WHEN** a user submits a custom merged Markdown body via `POST /api/docs/{doc_id}/merge` (`action="custom"`)
- **THEN** `doc.md` saves the custom body, `source.content_hash` updates to the merged proposed upstream hash, `governance.machine_body_hash` is set to the SHA-256 of the upstream `doc.md.proposed` body (so `sha256(doc.md) != machine_body_hash` whenever custom edits differ from upstream), `.proposed*` files are removed, `governance.revision` increments by 1, and the next upstream change triggers `.proposed` instead of overwriting the custom merge

#### Scenario: Rejecting proposed update with keep-human
- **WHEN** the user runs `kb-cli merge <doc_id> --keep-human`
- **THEN** `.proposed*` files are deleted, `governance.revision` increments by 1, `governance.machine_body_hash` remains at the previous machine baseline, and the ignored upstream hash/commit is recorded in `sources/sync-state.json` so re-syncing the same input does not regenerate `.proposed`
