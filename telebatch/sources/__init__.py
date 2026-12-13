"""Sources: how a link becomes a file on disk. Each one is a small plugin.

See docs/ADDING_A_SOURCE.md. Built-in sources live in this package, your own
go into the `plugins/` folder; both are found automatically.
"""
from __future__ import annotations

import importlib
import importlib.util
import logging
import pkgutil
import sys
from pathlib import Path

from telebatch.core.variables import VarSpec
from telebatch.sources.base import FetchContext, Fetched, Source

__all__ = ["FetchContext", "Fetched", "Registry", "Source", "VarSpec"]

LOG = logging.getLogger("telebatch.sources")


class Registry:
    def __init__(self, sources: list[Source] | None = None):
        self.sources: list[Source] = list(sources or [])
        self.plugin_modules: list = []  # plugin files that loaded; postprocess/ looks in them too

    @classmethod
    def discover(cls, plugins_dir: Path | None = None) -> Registry:
        registry = cls()
        for info in pkgutil.iter_modules(__path__):
            if info.name != "base":
                registry._collect(importlib.import_module(f"{__name__}.{info.name}"))
        if plugins_dir and plugins_dir.is_dir():
            for path in sorted(plugins_dir.glob("*.py")):
                if not path.name.startswith("_"):
                    registry._load_file(path)
        LOG.info("Sources: %s", ", ".join(s.name for s in registry.sources) or "none")
        return registry

    def _load_file(self, path: Path) -> None:
        name = f"telebatch_plugin_{path.stem}"
        try:
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            self._collect(module)
            self.plugin_modules.append(module)
        except Exception:  # one broken plugin must not stop the bot
            LOG.exception("Plugin %s could not be loaded", path.name)

    def _collect(self, module) -> None:
        for value in vars(module).values():
            if (isinstance(value, type) and issubclass(value, Source) and value is not Source
                    and value.__module__ == module.__name__ and not getattr(value, "__abstractmethods__", None)):
                self.add(value())

    def add(self, source: Source) -> None:
        self.sources = [s for s in self.sources if s.name != source.name] + [source]

    def candidates(self, url: str) -> list[Source]:
        """Every source that accepts the link, best first."""
        scored = []
        for source in self.sources:
            try:
                score = source.score(url)
            except Exception:
                LOG.exception("%s.score failed", source.name)
                score = 0
            if score > 0:
                scored.append((score, source))
        scored.sort(key=lambda pair: -pair[0])
        return [source for _, source in scored]

    def best(self, url: str) -> Source | None:
        found = self.candidates(url)
        return found[0] if found else None

    def declared(self) -> list[VarSpec]:
        """The variables every source declares; a name declared twice keeps
        its first declaration."""
        found: dict[str, VarSpec] = {}
        for source in self.sources:
            for spec in getattr(source, "variables", ()) or ():
                if not isinstance(spec, VarSpec):
                    LOG.warning("%s.variables: %r is not a VarSpec", source.name, spec)
                elif spec.name in found:
                    LOG.warning("Variable %s is declared by two sources; %s's is ignored", spec.name, source.name)
                else:
                    found[spec.name] = spec
        return list(found.values())

    def hold_key(self, url: str) -> str:
        """The best source's hold key for this link ("" = never held)."""
        source = self.best(url)
        if not source:
            return ""
        try:
            return str(source.hold_key(url) or "")
        except Exception:
            LOG.exception("%s.hold_key failed", source.name)
            return ""
