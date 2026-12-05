"""Public provenance and editing policy for relationship projections."""

from __future__ import annotations


def relation_provenance(origin: str) -> dict[str, str | bool]:
    return {"origin": origin, "readonly": origin != "metadata"}
