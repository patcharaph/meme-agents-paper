"""Pluggable scanner sources. Add a source by registering a factory; the pipeline never changes."""

from __future__ import annotations

from typing import Callable, Protocol, runtime_checkable

from ..models import Candidate


@runtime_checkable
class ScannerSource(Protocol):
    name: str

    def fetch(self) -> list[Candidate]:
        """Return normalised candidates. Raise http.SourceError when the source is unavailable."""
        ...


SourceFactory = Callable[..., ScannerSource]


class SourceRegistry:
    def __init__(self) -> None:
        self._factories: dict[str, SourceFactory] = {}

    def register(self, name: str, factory: SourceFactory) -> None:
        self._factories[name] = factory

    def names(self) -> list[str]:
        return sorted(self._factories)

    def build(self, names: list[str], **deps) -> list[ScannerSource]:
        missing = [n for n in names if n not in self._factories]
        if missing:
            raise KeyError(f"unknown scanner source(s): {missing}; registered: {self.names()}")
        return [self._factories[n](**deps) for n in names]


def default_registry() -> SourceRegistry:
    from .dexscreener import DexScreenerSearchSource
    from .geckoterminal import GeckoTerminalSource

    reg = SourceRegistry()
    reg.register("geckoterminal_new", lambda **d: GeckoTerminalSource(d["gecko"], "new_pools", d["chain"]))
    reg.register("geckoterminal_trending", lambda **d: GeckoTerminalSource(d["gecko"], "trending_pools", d["chain"]))
    reg.register(
        "dexscreener_search",
        lambda **d: DexScreenerSearchSource(d["dexscreener"], d["chain"], d.get("dexscreener_queries") or []),
    )
    return reg
