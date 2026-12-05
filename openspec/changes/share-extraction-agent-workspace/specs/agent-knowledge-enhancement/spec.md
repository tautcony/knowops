## ADDED Requirements

### Requirement: Shared Extraction Agent Working Directory
The system SHALL use the knowledge base's `kb/` directory as the working directory for local ACP and Pi extraction agents. ACP SHALL use that same directory for session creation, including profile verification. A remote worker SHALL use one stable local `kb/` working directory per server URL.

#### Scenario: Multiple extraction jobs use one workspace
- **WHEN** a worker starts separate jobs for the same knowledge base
- **THEN** the agent invocations share a working directory
- **AND** each invocation and validation repair identifies its own snapshot manifest and candidate path
- **AND** the prompt directs the agent to analyze the primary input together with the references listed in that snapshot

#### Scenario: A remote worker downloads another job
- **WHEN** a worker receives another snapshot from the same server
- **THEN** both invocations use the same worker-local `kb/` working directory
- **AND** the downloaded snapshots and candidate files occupy separate task directories
