"""Agent knowledge enhancement: profiles, persistent queue, Pi adapter, validator, and worker."""

from kb_cli.core.enhance.profiles import (
    ResolvedProfile,
    get_enhancement_config,
    resolve_profile,
    resolve_profile_id_for_doc,
    snapshot_profile_to_dir,
)
from kb_cli.core.enhance.state import (
    ENH_END,
    ENH_START,
    compute_base_fingerprint,
    compute_enhancement_output_hash,
    compute_llm_processing_state,
    strip_enhancement_section,
)

__all__ = [
    "ENH_END",
    "ENH_START",
    "ResolvedProfile",
    "compute_base_fingerprint",
    "compute_enhancement_output_hash",
    "compute_llm_processing_state",
    "get_enhancement_config",
    "resolve_profile",
    "resolve_profile_id_for_doc",
    "snapshot_profile_to_dir",
    "strip_enhancement_section",
]
