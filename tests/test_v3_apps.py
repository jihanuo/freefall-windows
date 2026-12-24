"""V3 Phase 0 app coverage tests: AppProfile invariants, capability probe,
adapter registry selection/cache/invalidation and protocol data validation."""

from __future__ import annotations

import asyncio

import pytest

from freefall.computer_use.apps import (
    ActionSpec,
    AdapterBinding,
    AdapterObservation,
    AdapterRegistry,
    AdapterResult,
    AdapterVerification,
    AppAdapter,
    AppCapabilities,
    AppProfile,
    AppProfileStore,
    CapabilityProbe,
    ProbeSignals,
    builtin_profiles,
    builtin_store,
)


def test_builtin_profiles_are_valid_and_have_evidence_for_verified_grades():
    profiles = builtin_profiles()
    ids = {p.app_id for p in profiles}
    assert {"notepad", "calculator", "explorer", "managed-browser", "excel", "word", "edge-chrome-real"} <= ids
    for p in profiles:
        assert p.coverage in ("A", "B", "C", "D")
        assert p.target_coverage in ("A", "B", "C", "D")
        if p.coverage in ("A", "B"):
            assert p.status in ("verified", "isolated-verified")
            assert p.evidence and any(a.status == "available" and a.verified for a in p.adapters)
        if p.coverage == "D":
            assert p.target_coverage in ("C", "D")
    managed = next(p for p in profiles if p.app_id == "managed-browser")
    assert managed.executables == ()  # virtual managed window, never selected by normal msedge.exe


def test_profile_validation_rejects_unsupported_claims_and_roundtrips():
    good = AppProfile(
        app_id="demo", display_name="Demo", coverage="B", target_coverage="B", status="verified",
        adapters=(AdapterBinding("demo-adapter", "api", "available", True, ("read",)),),
        evidence=("docs/v3/run.json",),
    )
    assert AppProfile.from_dict(good.as_dict()).as_dict() == good.as_dict()
    with pytest.raises(ValueError):
        AppProfile(app_id="x", display_name="X", coverage="B", target_coverage="B", status="verified",
                   adapters=(AdapterBinding("a", "cua", "planned", False),), evidence=("e.json",))
    with pytest.raises(ValueError):
        AppProfile(app_id="x", display_name="X", coverage="A", target_coverage="A", status="verified",
                   adapters=(AdapterBinding("a", "cua", "available", True),), evidence=())
    with pytest.raises(ValueError):
        AppProfile(app_id="x", display_name="X", coverage="B", target_coverage="D", status="planned")
    with pytest.raises(ValueError):
        AppProfile(app_id="x", display_name="X", coverage="D", target_coverage="C", status="weird")
    with pytest.raises(ValueError):
        AdapterBinding("a", "cua", "planned", True)
    with pytest.raises(ValueError):
        AdapterBinding("a", "cua", "made-up", False)


def test_profile_store_matches_executable_or_explicit_id():
    store = builtin_store()
    assert store.match(executable=r"C:\Windows\System32\notepad.exe").app_id == "notepad"
    assert store.match(process_name="EXCEL.EXE").app_id == "excel"
    assert store.match(executable="msedge.exe").app_id == "edge-chrome-real"
    assert store.match(app_id="managed-browser").app_id == "managed-browser"
    assert store.match(executable="unknown-tool.exe") is None


def test_capability_probe_grades_known_profiles_and_environment_availability():
    store = builtin_store()
    probe = CapabilityProbe(profiles=store, cua_available=True, office_available=True, browser_available=True)
    np = probe.probe(ProbeSignals(executable="notepad.exe"))
    assert np.app_id == "notepad" and np.grade == "A" and np.adapters[0].adapter_id == "cua-uia"
    assert np.fallback_order == ("cua-uia",) and not np.blocked

    xl = probe.probe(ProbeSignals(executable="EXCEL.EXE", com_progid="Excel.Application"))
    assert xl.app_id == "excel" and xl.grade == "B" and xl.status == "isolated-verified"
    assert xl.adapters[0].adapter_id == "office-excel"
    # Planned fallbacks never come back in executable adapters.
    assert "cua-uia" not in xl.adapters and "cua-uia" in xl.details.get("planned_adapters", [])

    # Environment without COM/Playwright blocks already-verified B adapters.
    no_office = CapabilityProbe(profiles=store, cua_available=True, office_available=False).probe(
        ProbeSignals(executable="WINWORD.EXE")
    )
    assert no_office.blocked is True and no_office.grade == "D"

    planned = probe.probe(ProbeSignals(app_id="vscode"))
    assert planned.grade == "C" and planned.target_grade == "B" and planned.adapters == ()
    assert planned.status == "planned"


def test_capability_probe_unknown_apps_fall_back_or_block_honestly():
    probe = CapabilityProbe(profiles=AppProfileStore(), cua_available=True, office_available=True,
                            browser_available=True, visual_available=False)
    secure = probe.probe(ProbeSignals(app_id="lockscreen", secure_desktop=True))
    assert secure.grade == "D" and secure.blocked and "secure desktop" in secure.reason

    com = probe.probe(ProbeSignals(executable="excel.exe", com_progid="Excel.Application"))
    assert com.grade == "C" and com.target_grade == "B" and com.adapters[0].adapter_id == "office-excel"
    assert com.adapters[0].verified is False  # not a verified profile yet

    cdp = probe.probe(ProbeSignals(executable="some-electron.exe", cdp_available=True, electron=True))
    assert cdp.grade == "C" and "electron-cdp" in cdp.reason

    uia = probe.probe(ProbeSignals(executable="old-app.exe", uia_node_count=12))
    assert uia.grade == "C" and uia.target_grade == "B" and "best-effort" in uia.reason

    no_visual = probe.probe(ProbeSignals(executable="canvas-app.exe", uia_node_count=1, custom_drawn_ratio=0.9))
    assert no_visual.grade == "D" and no_visual.blocked and no_visual.target_grade == "C"
    with_visual = CapabilityProbe(profiles=AppProfileStore(), visual_available=True).probe(
        ProbeSignals(executable="canvas-app.exe", uia_node_count=1, custom_drawn_ratio=0.9)
    )
    assert with_visual.grade == "C" and not with_visual.blocked
    admin = probe.probe(ProbeSignals(executable="old-app.exe", uia_node_count=8, admin_window=True))
    assert any("admin/UAC" in n for n in admin.details.get("notes", []))


class FakeAdapter:
    def __init__(self, app_id="notepad", adapter_id="cua-uia", *, available=True, priority=10, frameworks=("uia",)):
        self.app_id = app_id
        self.adapter_id = adapter_id
        self.priority = priority
        self.frameworks = frameworks
        self.is_available = available
        self.invalidated = []
        self.observed = []

    def available(self):
        return self.is_available

    def probe(self, window=None):
        return AppCapabilities(self.app_id, self.adapter_id, "uia", structured=True, operations=("observe",))

    async def observe(self, ctx, window_id, *, query=None):
        self.observed.append((ctx, window_id, query))
        return AdapterObservation(window_id, revision=3, controls=({"role": "Button", "name": "Save"},), source="cua")

    async def act(self, ctx, action: ActionSpec):
        if action.action == "stale":
            return AdapterResult("refused", reason="stale test")
        return AdapterResult("ok", effect="confirmed", revision=4,
                             verification=AdapterVerification("satisfied", {"source": "readback"}))

    async def verify(self, ctx, expect):
        return AdapterVerification("satisfied", {"checked": True})

    def invalidate(self, *, window_id=None, document_id=None, reason=""):
        self.invalidated.append((window_id, document_id, reason))


def test_adapter_protocol_and_registry_order_cache_invalidation():
    store = builtin_store()
    a1 = FakeAdapter(adapter_id="cua-uia", priority=10)
    a2 = FakeAdapter(adapter_id="browser-playwright", app_id="managed-browser", priority=20, frameworks=("browser",))
    assert isinstance(a1, AppAdapter)
    reg = AdapterRegistry([a1, a2], profiles=store)
    with pytest.raises(ValueError):
        reg.register(a1)
    notepad = store.get("notepad")
    assert [a.adapter_id for a in reg.adapters_for(notepad)] == ["cua-uia"]
    # Framework filter and fallback order: unknown adapter app not matched.
    assert reg.adapters_for(store.get("managed-browser"), framework="browser") == [a2]
    assert reg.adapters_for(store.get("managed-browser"), framework="browser") == [a2]
    # Unavailable adapter excluded.
    a1.is_available = False
    assert reg.adapters_for(notepad) == []
    a1.is_available = True

    p1 = reg.probe(executable="notepad.exe")
    p2 = reg.probe(executable="notepad.exe")
    assert p1 is p2 and reg.cache_size() == 1
    removed = reg.invalidate(executable="notepad.exe", reason="window recreated")
    assert removed == 1 and a1.invalidated[-1] == (None, None, "window recreated")
    assert reg.probe(executable="notepad.exe") is not p1

    async def go():
        obs = await a1.observe({"task": "t1"}, "win_001", query="save")
        assert obs.revision == 3 and obs.controls[0]["name"] == "Save" and obs.coordinate_space == "global_physical_px"
        assert obs.as_dict()["controls"][0]["role"] == "Button"
        res = await a1.act({"task": "t1"}, ActionSpec("set_value", entity_id="el_1", expected_revision=3))
        assert res.status == "ok" and res.verification.status == "satisfied" and res.effect == "confirmed"
        refused = await a1.act({"task": "t1"}, ActionSpec("stale"))
        assert refused.status == "refused" and refused.effect == "none"
        ver = await a1.verify({"task": "t1"}, {"field": "value"})
        assert ver.status == "satisfied"

    asyncio.run(go())
    with pytest.raises(ValueError):
        AdapterResult("not-a-status")
    assert AdapterResult("unsupported").as_dict()["status"] == "unsupported"
