# native-windows Specification

## Purpose
Allow Windows x64 users to install and operate kb-cli from native PowerShell and use the same local workspace workflow.

## Requirements

### Requirement: Native workspace operation

The CLI SHALL operate on Windows x64 with native shared and exclusive workspace locks and support local extraction workers.

#### Scenario: Concurrent queries and writes

- **WHEN** separate Windows processes access the same workspace
- **THEN** readers can share the workspace lock and writers wait for exclusive access

#### Scenario: Extraction agent exceeds its deadline

- **WHEN** a Windows extraction agent and its child processes are still running after the deadline
- **THEN** the Worker terminates the process tree and reports the extraction timeout
