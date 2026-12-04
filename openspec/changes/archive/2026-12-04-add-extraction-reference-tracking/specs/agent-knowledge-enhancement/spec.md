## ADDED Requirements

### Requirement: Reference Selection at Extraction Start

For a new extraction job without explicit references, the Worker SHALL select a bounded, deterministic set of related documents from the committed knowledge base after claiming the job and before opening an Agent session. It SHALL use the same selection behavior for jobs submitted through the CLI, Web API, and governance pipeline.

#### Scenario: Evidence becomes available while a job is queued

- **GIVEN** a queued code extraction job with no explicit references
- **WHEN** the only eligible design document, which matches the interface anchor and fits the reference budget, is indexed before input preparation
- **THEN** the Worker selects that document and expose its selection reason and evidence snapshot in the job
- **AND** the Agent receives the reference in its input manifest before extraction starts

#### Scenario: Explicit references take priority

- **WHEN** the caller supplies `--ref` or a non-empty `reference_doc_ids` list
- **THEN** the supplied references form the job's reference set

#### Scenario: No eligible reference can be selected

- **WHEN** the index returns no sufficiently related document or the selector cannot use the index
- **THEN** the job proceeds with its existing primary inputs and reports the selection outcome

### Requirement: Freeze References for Extraction and Retry

The system SHALL freeze the selected reference bodies and their source identities and base fingerprints before exposing them to the Agent. The evidence manifest SHALL separate document identity from per-job input identifiers. Reference evidence SHALL come from redacted committed source content.

#### Scenario: Retry reuses frozen references

- **GIVEN** an extraction job has frozen its references
- **WHEN** the job is retried after a transient failure or lease expiry
- **THEN** the retry uses the same reference content, IDs, and fingerprints even if the index has changed

#### Scenario: A related document has derivative extraction and proposed edits

- **WHEN** a document is selected as reference evidence
- **THEN** the frozen evidence contains its committed, redacted base body, excluding standalone or inline extraction output and proposed edits

### Requirement: Persist and Revalidate Cited References

The system SHALL record each distinct reference document actually cited in the last applied candidate together with its snapshot base fingerprint. For automatic publication and manual candidate merge, it SHALL verify that those references are still available and match the frozen versions before writing the result.

#### Scenario: Cited evidence changes while the candidate is in flight

- **GIVEN** a validated candidate cites an earlier version of a reference document
- **WHEN** the Worker attempts to publish it or a user attempts to merge it after the reference changes, is deprecated, or is deleted
- **THEN** the job is marked `superseded` with the affected reference identified, and the previously applied result is preserved

#### Scenario: A selected reference is never cited

- **WHEN** the system applies a candidate that cited only a subset of its selected references
- **THEN** only the cited reference documents are stored as provenance dependencies of the applied result

### Requirement: Derive Extraction Freshness from Cited References

The system SHALL include the availability and base fingerprints of recorded cited references when computing `llm_processing_state`. Reference-driven refresh SHALL update the derived state independently of whether pipeline auto-submission is enabled. The flag `--with-llm` SHALL govern automatic job submission by the existing pipeline trigger.

#### Scenario: A reference is edited with pipeline auto-submission disabled

- **GIVEN** a current extraction for document A cites the committed base of document B
- **WHEN** B's changed base is published and indexed without `--with-llm`
- **THEN** A appears as `stale` in the index, catalog and detail view, with A's base revision, previous extraction and governance status preserved
- **AND** that refresh creates no extraction job

#### Scenario: A reference only receives a new extraction result

- **WHEN** reference B's extraction output or metadata revision changes but its committed base fingerprint and availability do not
- **THEN** documents referencing B keep their existing reference freshness

#### Scenario: A stale extraction is visited by a later normal trigger

- **WHEN** a manual submission or an enabled pipeline auto-submission encounters a reference-stale document within its existing scope
- **THEN** the document is eligible for extraction and normal active-job deduplication still applies
- **AND** once a new result is applied, freshness is based on its newly recorded references

#### Scenario: Historical extraction predates reference tracking

- **WHEN** an existing result has no recorded reference provenance
- **THEN** its status uses the existing base and result checks until a new extraction is applied
