## Purpose

Allow a user to install and maintain a fully packaged CLI on a disconnected machine using a release archive transferred to that machine.

## ADDED Requirements

### Requirement: Complete platform archive

The system SHALL publish platform archives that contain the CLI, Python runtime, application dependencies, Web UI, and ripgrep.

#### Scenario: Fresh target without Python or a package manager

- **WHEN** a user extracts the matching platform archive and runs its installer
- **THEN** the CLI starts with its own runtime and can initialize a workspace, search documents, and serve the packaged Web UI without retrieving packages

### Requirement: Local installation maintenance

The installer SHALL support checking the included and installed versions, switching to the selected archive version, and uninstalling the managed software.

#### Scenario: Upgrade or remove a local installation

- **WHEN** the user invokes the installer from a transferred archive to upgrade or uninstall
- **THEN** the operation completes using local files and keeps workspace content and state
