"""V3 universal app coverage: profiles, capability probe, adapter protocol, registry."""
from .adapter import (
    ActionSpec,
    AdapterError,
    AdapterObservation,
    AdapterResult,
    AdapterVerification,
    AppAdapter,
    AppCapabilities,
)
from .builtin import builtin_profiles, builtin_store
from .probe import CapabilityProbe, ProbeResult, ProbeSignals
from .profile import (
    ADAPTER_STATUSES,
    AdapterBinding,
    AppProfile,
    AppProfileStore,
    COVERAGE_GRADES,
    GRADE_LABELS,
    PROFILE_STATUSES,
)
from .registry import AdapterRegistry

__all__ = [
    "ActionSpec",
    "AdapterBinding",
    "AdapterError",
    "AdapterObservation",
    "AdapterRegistry",
    "AdapterResult",
    "AdapterVerification",
    "AppAdapter",
    "AppCapabilities",
    "AppProfile",
    "AppProfileStore",
    "COVERAGE_GRADES",
    "CapabilityProbe",
    "GRADE_LABELS",
    "ProbeResult",
    "ProbeSignals",
    "builtin_profiles",
    "builtin_store",
]
