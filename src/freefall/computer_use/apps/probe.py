"""V3 capability probe — choose adapter order and grade before operating.

This probe is read-only: callers pass observed signals (window class, UIA
node count, COM ProgID, CDP/Electron/WebView2 flags, etc.) or use the known
profile table; the builtin probe never captures the screen or opens documents.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

from .builtin import builtin_store
from .profile import AdapterBinding, AppProfile, AppProfileStore, GRADE_RANK


@dataclass(frozen=True)
class ProbeSignals:
    executable: str = ""
    process_name: str = ""
    window_class: str = ""
    app_id: str = ""
    uia_node_count: int = 0
    msaa_available: bool = False
    com_progid: str = ""
    cdp_available: bool = False
    electron: bool = False
    webview2: bool = False
    custom_drawn_ratio: float = 0.0
    admin_window: bool = False
    secure_desktop: bool = False
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProbeResult:
    app_id: str
    grade: str
    target_grade: str
    status: str
    adapters: tuple[AdapterBinding, ...] = ()
    fallback_order: tuple[str, ...] = ()
    blocked: bool = False
    reason: str = ""
    signals: dict[str, Any] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "app_id": self.app_id, "grade": self.grade, "target_grade": self.target_grade,
            "status": self.status, "adapters": [a.as_dict() for a in self.adapters],
            "fallback_order": list(self.fallback_order), "blocked": self.blocked,
            "reason": self.reason, "signals": dict(self.signals), "details": dict(self.details),
        }


class CapabilityProbe:
    def __init__(self, *, profiles: AppProfileStore | None = None, cua_available: bool = True,
                 office_available: bool | None = None, browser_available: bool | None = None,
                 visual_available: bool = False):
        self.profiles = profiles or builtin_store()
        self.cua_available = bool(cua_available)
        if office_available is None:
            try:
                from ..drivers.office import office_com_available
                office_available = bool(office_com_available().get("pywin32"))
            except Exception:  # noqa: BLE001
                office_available = False
        if browser_available is None:
            try:
                import importlib.util
                browser_available = importlib.util.find_spec("playwright") is not None
            except Exception:  # noqa: BLE001
                browser_available = False
        self.office_available = bool(office_available)
        self.browser_available = bool(browser_available)
        self.visual_available = bool(visual_available)

    def _adapter_usable(self, a: AdapterBinding) -> bool:
        if a.status != "available" or not a.verified:
            return False
        if a.kind == "cua" and not self.cua_available:
            return False
        if a.kind == "office" and not self.office_available:
            return False
        if a.kind == "browser" and not self.browser_available:
            return False
        if a.kind == "visual" and not self.visual_available:
            return False
        return True

    def probe(self, signals: ProbeSignals | None = None, *, profile: AppProfile | None = None) -> ProbeResult:
        sig = signals or ProbeSignals()
        sig_dict = sig.__dict__.copy()
        if sig.secure_desktop:
            return ProbeResult(
                app_id=sig.app_id or "secure-desktop", grade="D", target_grade="D", status="blocked",
                adapters=(), blocked=True,
                reason="secure desktop / UAC / lock screen cannot be automated; human input required",
                signals=sig_dict,
            )
        profile = profile or self.profiles.match(sig.executable, sig.process_name, sig.app_id)
        app_id = profile.app_id if profile else (sig.app_id or os.path.basename(sig.executable or sig.process_name or "unknown").casefold() or "unknown")
        if profile is not None:
            usable = tuple(a for a in profile.ordered_adapters() if self._adapter_usable(a))
            if profile.coverage in ("A", "B"):
                if not usable:
                    return ProbeResult(
                        app_id=app_id, grade="D", target_grade=profile.target_coverage, status="blocked",
                        adapters=(), blocked=True,
                        reason="verified adapter for this profile is unavailable in this runtime/environment",
                        signals=sig_dict, details={"profile_status": profile.status},
                    )
                grade = profile.coverage
                status = profile.status
                reason = f"profile {app_id} grade {grade} via {usable[0].adapter_id}"
            else:
                grade = profile.coverage
                status = profile.status
                reason = f"profile {app_id} current grade {grade}; target {profile.target_coverage}"
            # Planned fallback adapters are reported but never returned as usable.
            return ProbeResult(
                app_id=app_id, grade=grade, target_grade=profile.target_coverage, status=status,
                adapters=usable, fallback_order=tuple(a.adapter_id for a in usable),
                blocked=False, reason=reason, signals=sig_dict,
                details={"planned_adapters": [a.adapter_id for a in profile.adapters if a.status == "planned"]},
            )

        # Unknown app: infer conservative grade from signals.
        com = (sig.com_progid or "").strip().lower()
        notes: list[str] = []
        if sig.admin_window:
            notes.append("admin/UAC window: automation may be limited by integrity level")
        if self.office_available and com in ("excel.application", "word.application"):
            app = "excel" if com.startswith("excel") else "word"
            a = AdapterBinding(f"office-{app}", "office", "available", False,
                               ("read", "write", "save"), "adapter exists but no verified profile for this document")
            return ProbeResult(app_id=app, grade="C", target_grade="B", status="planned",
                               adapters=(a,), fallback_order=(a.adapter_id,), reason="Office COM available; run verified profile tests first",
                               signals=sig_dict, details={"notes": notes})
        if self.browser_available and (sig.cdp_available or sig.electron or sig.webview2):
            aid = "electron-cdp" if (sig.electron or sig.webview2) else "browser-cdp"
            a = AdapterBinding(aid, "electron-cdp" if aid == "electron-cdp" else "browser",
                               "planned", False, ("observe", "act"), "CDP/authorized-domain adapter not verified for this app")
            return ProbeResult(app_id=app_id, grade="C", target_grade="B", status="best-effort",
                               adapters=(), fallback_order=(), reason=f"{aid} is planned/unverified for this app",
                               signals=sig_dict, details={"notes": notes})
        if sig.uia_node_count >= 5 or sig.msaa_available:
            if self.cua_available:
                return ProbeResult(app_id=app_id, grade="C", target_grade="B", status="best-effort",
                                   adapters=(), fallback_order=(), reason="generic UIA/MSAA is best-effort until 3-run evidence exists",
                                   signals=sig_dict, details={"notes": notes})
        if sig.custom_drawn_ratio >= 0.6 or sig.uia_node_count < 5:
            if self.visual_available:
                return ProbeResult(app_id=app_id, grade="C", target_grade="B", status="best-effort",
                                   adapters=(), fallback_order=(), reason="visual fallback available; no verified adapter for this app",
                                   signals=sig_dict, details={"notes": notes})
            return ProbeResult(
                app_id=app_id, grade="D", target_grade="C", status="blocked", adapters=(), blocked=True,
                reason="no reliable structured interface and visual fallback is not enabled; human takeover required",
                signals=sig_dict, details={"notes": notes},
            )
        return ProbeResult(
            app_id=app_id, grade="D", target_grade="C", status="blocked", adapters=(), blocked=True,
            reason="no usable adapter detected for this app; human takeover required",
            signals=sig_dict, details={"notes": notes},
        )


__all__ = ["CapabilityProbe", "ProbeResult", "ProbeSignals"]
