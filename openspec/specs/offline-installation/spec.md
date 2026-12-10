# offline-installation Specification

## Purpose
Allow a user to install and maintain a fully packaged CLI on a disconnected machine using a release archive transferred to that machine.

## Requirements

### Requirement: Complete platform archive

The system SHALL publish platform archives that contain the CLI, Python runtime, application dependencies, Web UI, and ripgrep.

#### Scenario: Fresh target without Python or a package manager

- **WHEN** a user extracts the matching platform archive and starts kb-cli
- **THEN** the CLI starts with its own runtime and can initialize a workspace, search documents, and serve the packaged Web UI without retrieving packages

### Requirement: Local installation maintenance

The system SHALL support checking the program version, switching to a selected archive version, and removing the program using local files.

#### Scenario: Upgrade or remove a local installation

- **WHEN** the user switches versions or removes the program
- **THEN** the operation completes using local files and keeps workspace content and state
