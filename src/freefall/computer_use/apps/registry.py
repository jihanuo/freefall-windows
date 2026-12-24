"""V3 AdapterRegistry — select executable adapters and cache capability probes."""
from __future__ import annotations

from typing import Any, Iterable

from .adapter import AppAdapter
from .builtin import builtin_store
from .probe import CapabilityProbe, ProbeResult, ProbeSignals
from .profile import AppProfile, AppProfileStore


class AdapterRegistry:
    def __init__(self, adapters: Iterable[AppAdapter] = (), *, profiles: AppProfileStore | None = None,
                 probe: CapabilityProbe | None = None):
        self.profiles = profiles or builtin_store()
        self.probe_engine = probe or CapabilityProbe(profiles=self.profiles)
        self._adapters: dict[str, AppAdapter] = {}
        self._probe_cache: dict[str, ProbeResult] = {}
        for adapter in adapters:
            self.register(adapter)

    def register(self, adapter: AppAdapter) -> None:
        aid = str(getattr(adapter, "adapter_id", "") or "")
        if not aid or not str(getattr(adapter, "app_id", "") or ""):
            raise ValueError("an adapter needs app_id and adapter_id")
        if aid in self._adapters:
            raise ValueError(f"adapter {aid} is already registered")
        self._adapters[aid] = adapter

    def get(self, adapter_id: str) -> AppAdapter | None:
        return self._adapters.get(adapter_id)

    def all(self) -> list[AppAdapter]:
        return list(self._adapters.values())

    def adapters_for(self, profile: AppProfile, *, framework: str = "") -> list[AppAdapter]:
        """Return available adapters in profile fallback order.

        Adapters with ``available() == False`` are excluded. Adapter priority is
        the tie-breaker when a profile does not list an explicit order.
        """
        order = {aid: i for i, aid in enumerate(profile.fallback_order)}
        found: list[AppAdapter] = []
        for a in self._adapters.values():
            if str(getattr(a, "app_id", "")) != profile.app_id:
                continue
            if framework and getattr(a, "frameworks", ()) and framework.casefold() not in {f.casefold() for f in a.frameworks}:
                continue
            try:
                if not a.available():
                    continue
            except Exception:  # noqa: BLE001 - an availability check failing is unavailable
                continue
            found.append(a)
        found.sort(key=lambda a: (order.get(a.adapter_id, 10_000), -int(getattr(a, "priority", 0))))
        return found

    def probe(self, signals: ProbeSignals | None = None, *, executable: str = "", process_name: str = "",
              app_id: str = "", cache_key: str | None = None) -> ProbeResult:
        sig = signals or ProbeSignals(executable=executable, process_name=process_name, app_id=app_id)
        key = cache_key or "|".join([
            sig.app_id, sig.executable.casefold(), sig.process_name.casefold(),
            str(sig.com_progid).casefold(), str(sig.uia_node_count), str(sig.cdp_available),
            str(sig.secure_desktop), str(sig.admin_window),
        ])
        if key in self._probe_cache:
            return self._probe_cache[key]
        res = self.probe_engine.probe(sig)
        self._probe_cache[key] = res
        return res

    def invalidate(self, *, cache_key: str | None = None, executable: str | None = None,
                   window_id: str | None = None, reason: str = "") -> int:
        """Drop cached probes and notify adapters to invalidate observations."""
        before = len(self._probe_cache)
        if cache_key is not None:
            self._probe_cache.pop(cache_key, None)
        elif executable:
            exe = executable.casefold()
            for k in list(self._probe_cache):
                if exe in k.casefold() or exe == __import__("os").path.basename(k.casefold()):
                    self._probe_cache.pop(k, None)
        else:
            self._probe_cache.clear()
        for a in self._adapters.values():
            inv = getattr(a, "invalidate", None)
            if callable(inv):
                try:
                    inv(window_id=window_id, reason=reason)
                except Exception:  # noqa: BLE001 - invalidation must not fail callers
                    pass
        return before - len(self._probe_cache)

    def cache_size(self) -> int:
        return len(self._probe_cache)


__all__ = ["AdapterRegistry"]
