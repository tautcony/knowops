## Why

Parser routing and split reconciliation can silently publish incomplete documents. Extraction publication and freshness decisions diverge across entry points, making job outcomes and evidence difficult to trust.

## What Changes

- Validate configured parser routes and unit identities before staging. Reconcile active documents when the shape of a source changes, including parallel ingestion.
- Rebuild CodeGraph through the public parser interface.
- Share candidate publication across workers, CLI and Web, with independent retry for a failed index refresh.
- Match the requested extraction profile when deciding whether work is current. Track explicit base-only references independently of derived results and validate the candidate data contract.

## Capabilities

### Modified Capabilities

- `rich-doc-parsers` covers parser routing and split reconciliation.
- `codegraph` covers plugin-based rebuilds.
- `agent-knowledge-enhancement` covers publication, recovery and freshness.

## Impact

Applies to existing workspaces, staged data and extraction jobs. CLI flags and Web request shapes remain compatible.
