"""V3 universal app coverage — AppProfile and coverage grades (A/B/C/D).

A grade describes *evidenced* coverage today, not an aspiration:
- A: structured direct adapter, verified with 3+ runs/read-back evidence;
- B: dedicated adapter (Office COM, managed browser DOM, etc.), verified;
- C: visual-fallback / best-effort, explicitly lower confidence;
- D: needs human takeover (secure desktop, DRM, no interface, etc.).
``target_coverage`` records the planned next grade (must not be lower than
current coverage grade).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

COVERAGE_GRADES = ("A", "B", "C", "D")
GRADE_RANK = {"A": 0, "B": 1, "C": 2, "D": 3}
GRADE_LABELS = {
    "A": "structured direct (verified)",
    "B": "dedicated adapter (verified)",
    "C": "visual fallback / best-effort",
    "D": "needs human takeover / blocked",
}
ADAPTER_STATUSES = ("available", "planned", "disabled", "blocked")
PROFILE_STATUSES = ("verified", "isolated-verified", "planned", "best-effort", "blocked")


def _str_tuple(value: Any, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} must be a list of strings")
    out = []
    for v in value:
        if not isinstance(v, str) or not v.strip():
            raise ValueError(f"{name} entries must be non-empty strings")
        out.append(v.strip())
    return tuple(out)


@dataclass(frozen=True)
class AdapterBinding:
    adapter_id: str
    kind: str  # cua | office | browser | electron-cdp | visual | api
    status: str = "planned"
    verified: bool = False
    supports: tuple[str, ...] = ()
    limits: str = ""

    def __post_init__(self) -> None:
        if not self.adapter_id or not self.kind:
            raise ValueError("adapter binding needs adapter_id and kind")
        if self.status not in ADAPTER_STATUSES:
            raise ValueError(f"unknown adapter status: {self.status!r}")
        if self.status != "available" and self.verified:
            raise ValueError("a planned/disabled adapter cannot be marked verified")

    def as_dict(self) -> dict[str, Any]:
        return {
            "adapter_id": self.adapter_id, "kind": self.kind, "status": self.status,
            "verified": bool(self.verified), "supports": list(self.supports), "limits": self.limits,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AdapterBinding":
        return cls(
            adapter_id=str(data["adapter_id"]), kind=str(data["kind"]),
            status=str(data.get("status", "planned")), verified=bool(data.get("verified", False)),
            supports=_str_tuple(data.get("supports", ()), "supports"),
            limits=str(data.get("limits", "") or ""),
        )


@dataclass(frozen=True)
class AppProfile:
    app_id: str
    display_name: str
    executables: tuple[str, ...] = ()
    frameworks: tuple[str, ...] = ()
    coverage: str = "D"
    target_coverage: str = "D"
    status: str = "planned"
    adapters: tuple[AdapterBinding, ...] = ()
    capabilities: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    known_limits: tuple[str, ...] = ()
    fallback_order: tuple[str, ...] = ()
    verified_on: str = ""
    notes: str = ""
    schema_version: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.app_id, str) or not self.app_id.strip():
            raise ValueError("app_id is required")
        if self.coverage not in COVERAGE_GRADES or self.target_coverage not in COVERAGE_GRADES:
            raise ValueError("coverage and target_coverage must be A/B/C/D")
        if GRADE_RANK[self.target_coverage] > GRADE_RANK[self.coverage]:
            raise ValueError(f"target_coverage {self.target_coverage} is worse than current {self.coverage}")
        if self.status not in PROFILE_STATUSES:
            raise ValueError(f"unknown profile status: {self.status!r}")
        # A/B are evidenced claims: require a verified available adapter + evidence.
        if self.coverage in ("A", "B"):
            usable = [a for a in self.adapters if a.status == "available" and a.verified]
            if not usable:
                raise ValueError(f"{self.app_id}: grade {self.coverage} needs an available verified adapter")
            if not self.evidence:
                raise ValueError(f"{self.app_id}: grade {self.coverage} needs evidence paths")
        if self.status in ("verified", "isolated-verified") and self.coverage in ("C", "D") and not self.evidence:
            # C/D can be best-effort without evidence, but a status claiming
            # verification must still point at evidence.
            raise ValueError(f"{self.app_id}: verified status needs evidence")

    def available_adapters(self) -> tuple[AdapterBinding, ...]:
        return tuple(a for a in self.adapters if a.status == "available")

    def ordered_adapters(self) -> tuple[AdapterBinding, ...]:
        available = {a.adapter_id: a for a in self.adapters if a.status == "available"}
        out: list[AdapterBinding] = []
        for aid in self.fallback_order:
            if aid in available and available[aid].adapter_id not in {x.adapter_id for x in out}:
                out.append(available[aid])
        for a in self.adapters:
            if a.status == "available" and a.adapter_id not in {x.adapter_id for x in out}:
                out.append(a)
        return tuple(out)

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "app_id": self.app_id,
            "display_name": self.display_name,
            "executables": list(self.executables),
            "frameworks": list(self.frameworks),
            "coverage": self.coverage,
            "coverage_label": GRADE_LABELS[self.coverage],
            "target_coverage": self.target_coverage,
            "status": self.status,
            "adapters": [a.as_dict() for a in self.adapters],
            "capabilities": list(self.capabilities),
            "evidence": list(self.evidence),
            "known_limits": list(self.known_limits),
            "fallback_order": list(self.fallback_order),
            "verified_on": self.verified_on,
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppProfile":
        return cls(
            app_id=str(data["app_id"]),
            display_name=str(data.get("display_name") or data["app_id"]),
            executables=_str_tuple(data.get("executables", ()), "executables"),
            frameworks=_str_tuple(data.get("frameworks", ()), "frameworks"),
            coverage=str(data.get("coverage", "D")),
            target_coverage=str(data.get("target_coverage", data.get("coverage", "D"))),
            status=str(data.get("status", "planned")),
            adapters=tuple(AdapterBinding.from_dict(a) for a in (data.get("adapters") or ())),
            capabilities=_str_tuple(data.get("capabilities", ()), "capabilities"),
            evidence=_str_tuple(data.get("evidence", ()), "evidence"),
            known_limits=_str_tuple(data.get("known_limits", ()), "known_limits"),
            fallback_order=_str_tuple(data.get("fallback_order", ()), "fallback_order"),
            verified_on=str(data.get("verified_on", "") or ""),
            notes=str(data.get("notes", "") or ""),
        )


@dataclass
class AppProfileStore:
    """In-memory profile table with executable/process lookup."""
    profiles: dict[str, AppProfile] = field(default_factory=dict)

    def add(self, profile: AppProfile) -> None:
        self.profiles[profile.app_id] = profile

    def get(self, app_id: str) -> AppProfile | None:
        return self.profiles.get(app_id)

    def match(self, executable: str = "", process_name: str = "", app_id: str = "") -> AppProfile | None:
        if app_id and app_id in self.profiles:
            return self.profiles[app_id]
        names = {n.casefold() for n in (executable, process_name) if n}
        # Strip path.
        import os
        names |= {os.path.basename(n).casefold() for n in list(names)}
        for profile in self.profiles.values():
            for exe in profile.executables:
                e = exe.casefold()
                if e in names or os.path.basename(e) in names:
                    return profile
        return None

    def as_list(self) -> list[dict[str, Any]]:
        return [self.profiles[k].as_dict() for k in sorted(self.profiles)]


__all__ = [
    "ADAPTER_STATUSES",
    "AdapterBinding",
    "AppProfile",
    "AppProfileStore",
    "COVERAGE_GRADES",
    "GRADE_LABELS",
    "GRADE_RANK",
    "PROFILE_STATUSES",
]
