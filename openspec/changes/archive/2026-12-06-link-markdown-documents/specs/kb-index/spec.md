## ADDED Requirements

### Requirement: Index Links in Committed Markdown
The index SHALL create a directed `references` relation when a Markdown inline or reference link in the committed base document uniquely identifies another active indexed document. It SHALL resolve relative and source-root paths within the same source and application paths of the form `/docs/<doc_id>` by document ID, ignoring query strings and fragments.

#### Scenario: A document links to one target more than once
- **GIVEN** document A contains inline and reference-style links to document B, including a link with a section fragment
- **WHEN** the index refreshes
- **THEN** one outgoing `references` edge from A to B appears in the document details, graph, and CLI expansion
- **AND** the same edge appears as an incoming reference for B
- **AND** the Web APIs identify the edge as originating from Markdown and expose it as read-only

#### Scenario: Links without a unique document target
- **WHEN** the Markdown contains external URLs, unresolved or ambiguous destinations, same-document links, images, or links inside code
- **THEN** these constructs produce no edge

#### Scenario: A target arrives or becomes unavailable
- **GIVEN** document A links to a source file that is not indexed yet
- **WHEN** only the target document is subsequently indexed
- **THEN** A's link becomes an edge
- **WHEN** the target document is removed or deprecated, or A removes the link
- **THEN** the link-derived edge disappears
- **AND** a full rebuild produces the same relationships for the resulting committed documents

#### Scenario: A matching metadata relationship already exists
- **GIVEN** document A has a metadata `references` relation to B and a matching body link
- **WHEN** the index refreshes
- **THEN** the metadata relation takes precedence and appears once
- **AND** removing the metadata relation exposes the body-link edge if the link still exists
