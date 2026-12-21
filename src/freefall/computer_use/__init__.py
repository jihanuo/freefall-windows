"""Structured computer use: shared contracts, drivers, environment, gateway.

Brand-free and driver-neutral; both Aivela and Freefall for Windows import
this package. The gateway is the only door the model's structured tools
reach; private identifiers (hwnd, snapshot ids, element tokens) never leave
the gateway/environment boundary.
"""

from .contracts import (
    ACTIONS,
    COMPLETE,
    CLOSED,
    FRESH,
    GONE,
    PARTIAL,
    SCHEMA_VERSION,
    STALE,
    UNAVAILABLE,
    UNKNOWN,
    AmbiguousTarget,
    ComputerDriver,
    ComputerUseError,
    DriverCapabilities,
    DriverContractMismatch,
    DriverTimeout,
    DriverUnavailable,
    InvalidArguments,
    NotFound,
    Refused,
    SnapshotHandle,
    StaleState,
    WindowInfo,
    WindowKey,
    WindowObservation,
)
from .environment import DesktopRegistry, EntityRecord, WindowState
from .gateway import MAX_BATCH_ACTIONS, MAX_SUBSCRIPTIONS, ComputerUseGateway, TaskContext
from .locking import LEASE_NAME, DesktopBusy, MachineWriteLease
from .policy import ScopePolicy

__all__ = [
    "ACTIONS",
    "AmbiguousTarget",
    "CLOSED",
    "COMPLETE",
    "ComputerDriver",
    "ComputerUseError",
    "ComputerUseGateway",
    "DesktopBusy",
    "LEASE_NAME",
    "MachineWriteLease",
    "DesktopRegistry",
    "DriverCapabilities",
    "DriverContractMismatch",
    "DriverTimeout",
    "DriverUnavailable",
    "EntityRecord",
    "FRESH",
    "GONE",
    "InvalidArguments",
    "MAX_BATCH_ACTIONS",
    "MAX_SUBSCRIPTIONS",
    "NotFound",
    "PARTIAL",
    "Refused",
    "SCHEMA_VERSION",
    "STALE",
    "ScopePolicy",
    "SnapshotHandle",
    "StaleState",
    "TaskContext",
    "UNAVAILABLE",
    "UNKNOWN",
    "WindowInfo",
    "WindowKey",
    "WindowObservation",
    "WindowState",
]
