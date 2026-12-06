## ADDED Requirements

### Requirement: Rejected relationships are hidden in the interface by default

The document details page SHALL NOT list rejected relationships by default and SHALL offer a "show rejected" switch that lists them with their rejection reason. The graph canvas SHALL NOT draw rejected relationships.

#### Scenario: A rejected relationship is hidden until requested

- **GIVEN** a document whose relationship to another document was rejected
- **WHEN** the document page is opened
- **THEN** the relationship is not listed
- **WHEN** "show rejected" is switched on
- **THEN** the relationship is listed as rejected with its reason

#### Scenario: Evidence that fails to load is reported as a failure

- **WHEN** the graph page cannot load the relationship evidence of the selected node
- **THEN** the evidence panel shows an error state with the reason
- **AND** a late failure for a previously selected node does not clear the evidence of the node selected now

### Requirement: Saving an unchanged document is a no-op

`PUT /api/docs/{doc_id}` SHALL return `changed: false` and SHALL leave the revision, `doc.md`, and `doc.meta.json` untouched when the submitted content and metadata equal the stored values, including when the metadata has no `curated` or `governance` block yet.

#### Scenario: The first identical save changes nothing

- **GIVEN** a document whose metadata has no `curated` block
- **WHEN** the client saves the document with the content and the revision it just read
- **THEN** the response has `changed: false` and the stored revision
- **AND** `doc.meta.json` is byte-identical and no `curated` block was added

#### Scenario: A real change is still saved

- **WHEN** only the status, only a metadata field, or a `curated.*` field is changed
- **THEN** the response has `changed: true`, the revision advances, and the change is persisted

### Requirement: Relationship compatibility route has no ignored fields

`POST /api/docs/{doc_id}/relations` SHALL accept `target_doc_id`, `relation_type`, `expected_revision`, and the optional `note` and `reason`. The former `status` field SHALL no longer be part of the request, and a new relationship SHALL always start as `draft`; confirming a relationship uses the revisioned knowledge-edge action.

#### Scenario: A new relationship starts as a draft

- **WHEN** `POST /api/docs/{doc_id}/relations` is called with a target, a relationship type, and the current revision
- **THEN** the relationship is stored as `draft`
- **AND** confirming it requires `POST /api/knowledge/edges` with `action: confirm`
