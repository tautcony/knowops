# Spec Delta

## ADDED Requirements

### Requirement: LLM Tag Suggestion, Snapshot Taxonomy Injection, and Controlled Persistence
The system SHALL inject workspace `tag_taxonomy` and `tag_aliases` into extraction job snapshots, SHALL allow extraction candidates to include document-level `suggested_tags` (array of `{tag, confidence, reason}` or strings) and optional per-item `tags`, SHALL validate and normalize them in `validator.py` (with optional `taxonomy` parameter for backward compatibility) and `verify_candidate.py`, and SHALL persist normalized `llm_tags` (plus tag confidence metadata) into `doc.meta.json` in both `apply_validated_candidate` and Web UI `POST /api/docs/{doc_id}/merge` (`job_id`) without overwriting `curated.extra_tags` or re-adding `curated.excluded_tags`.

#### Scenario: Applying validated extraction with suggested tags via worker or Web UI merge
- **WHEN** an extraction job completes with `suggested_tags` containing `role:ops` and `ops:config` and is applied via `apply_validated_candidate` or merged via `POST /api/docs/{doc_id}/merge`
- **THEN** `doc.meta.json` `llm_tags` is updated with those normalized tags (excluding any in `curated.excluded_tags`), `index.sqlite` is refreshed, and existing `curated.extra_tags` remain untouched

#### Scenario: Preserving llm_tags across upstream proposed document merges
- **WHEN** an upstream `.proposed` document update is merged via `merge_review.py` or `POST /api/docs/{doc_id}/merge`
- **THEN** existing `llm_tags` and `curated` (`extra_tags`, `excluded_tags`) on `doc.meta.json` are preserved
