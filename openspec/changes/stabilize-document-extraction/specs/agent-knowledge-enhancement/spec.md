## ADDED Requirements

### Requirement: Consistent Candidate Publication and Index Recovery

Worker publication and candidate approval through CLI or Web SHALL use the same publication procedure. Accepted structured candidates SHALL retain suggestions and provenance. Edited candidates SHALL derive their evidence references from the edited items and validate their citations against the snapshot. Legacy Markdown candidates SHALL remain readable. Index refresh failures after publication SHALL leave a retryable index phase for the same job.

#### Scenario: Index refresh fails after the document is committed

- **WHEN** a worker next claims the job after an index refresh failure
- **THEN** it retries the index refresh without invoking the Agent or incrementing the document revision a second time

### Requirement: Profile-Aware Submission and Versioned Candidate Validation

Submission that skips current results SHALL match the selected profile ID and version. The structural validator SHALL reject unsupported candidate versions and malformed fields. It SHALL retain the implicit version 1.0 for previously unversioned candidates.

#### Scenario: A current result was produced using another profile

- **WHEN** a submit request selects a different profile ID or version
- **THEN** the document remains eligible for extraction

#### Scenario: Explicit base-only reference already has an extraction

- **WHEN** a job cites an explicit reference whose base content has remained unchanged
- **THEN** applying the candidate does not immediately invalidate it on account of the reference's existing derived result
