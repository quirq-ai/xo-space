"""The runtimes the usage service reads, found through the adapter loader.

Every runtime's usage lives in its ``adapters/<name>/usage/``; this module is the
only place the service looks at one, and it names none. The contract:

``READ``     how the service reads the runtime's files:
             ``"lines"``  append-only logs: ``read_lines(path, lines, state)`` gets only the
                          complete lines added since the last read (``state`` is the runtime's
                          own dict for that file, kept by the service across reads and restarts);
             ``"whole"``  stores rewritten in place: ``read_whole(path)`` is called again only
                          when the file changed, and its records replace the file's earlier ones;
             ``"keyed"``  one store holding many sources (a database of conversations):
                          ``sources(path)`` gives ``{key: version}`` and ``read_source(path, key)``
                          is called again only for a key whose version changed, its records
                          replacing that source's earlier ones (None: the source is gone). A
                          source that disappears keeps its records;
             absent       the runtime answers the usage views itself (``dashboard``,
                          ``summary_card``, ``analytics``, ``summary``, ``list_sessions``,
                          ``get_session``, ``aggregate_for_sync``); the service passes its answers on.
``discover()``  every file holding the runtime's usage (``READ`` runtimes).
``stamp(path)``  optional, ``"whole"`` and ``"keyed"`` runtimes: what changes when the usage the
             file stands for changes, when that is more than the file itself (a store's
             ``-wal``, a transcript beside it, the index naming its parent).
``RUNTIME``  how Space describes it: ``label``, ``provider``, ``cost`` ("reported": the
             runtime records what each call cost; "estimated": ``price(call)`` prices it;
             "unavailable": neither), ``pricing`` (the estimate's price list version),
             ``order`` (whose metadata the Sessions view shows first: the highest),
             and optionally ``config`` (where it reads from, for the Configure page).
``price(call)``  optional: the estimated cost of a :class:`~services.telemetry.records.Call`
             in USD, or None for a model it has no price for.
``PRICING``  required for estimated costs: a rate table with a nonempty string
             ``revision`` that changes whenever its rates change. The collector uses
             it to reprice stored calls. ``pricing.table(name)`` supplies this contract,
             including an "invalid" revision when its configuration cannot be read.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from types import ModuleType
from typing import Callable, Optional

from services.cowork_agent.adapters.loader import list_capability_providers, try_load_capability

logger = logging.getLogger(__name__)

CAPABILITY = "usage"
READS = ("lines", "whole", "keyed")
_COSTS = ("reported", "estimated", "unavailable")


@dataclass(frozen=True)
class Runtime:
    name: str
    module: ModuleType
    read: Optional[str]                 # None: the runtime answers its views itself
    label: str
    provider: str
    cost: str
    order: int = 100
    pricing: Optional[str] = None
    config: dict = field(default_factory=dict)

    @property
    def served(self) -> bool:
        """True when the service reads this runtime's files (False: it answers its own views)."""
        return self.read is not None

    def stamp(self, path: str, st) -> str:
        """What says the file's usage changed: the runtime's own ``stamp``, else the file's."""
        own = getattr(self.module, "stamp", None)
        return repr(own(path)) if callable(own) else file_stamp(st)

    @property
    def price(self) -> Optional[Callable]:
        return getattr(self.module, "price", None)


def file_stamp(st) -> str:
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


_broken: dict[str, str] = {}
_providers: tuple[Runtime, ...] | None = None
_providers_lock = threading.Lock()


def _describe(name: str, module: ModuleType) -> Runtime:
    read = getattr(module, "READ", None)
    if read is not None and read not in READS:
        raise TypeError(f"READ must be one of {READS}, not {read!r}")
    if read == "lines" and not callable(getattr(module, "read_lines", None)):
        raise TypeError("READ = 'lines' needs read_lines(path, lines, state)")
    if read == "whole" and not callable(getattr(module, "read_whole", None)):
        raise TypeError("READ = 'whole' needs read_whole(path)")
    if read == "keyed" and not all(callable(getattr(module, name, None)) for name in ("sources", "read_source")):
        raise TypeError("READ = 'keyed' needs sources(path) and read_source(path, key)")
    if read not in ("whole", "keyed") and getattr(module, "stamp", None) is not None:
        raise TypeError("stamp(path) is for READ = 'whole' or 'keyed' runtimes")
    if read is not None and not callable(getattr(module, "discover", None)):
        raise TypeError("a runtime the service reads needs discover()")
    info = getattr(module, "RUNTIME", None) or {}
    cost = info.get("cost", "unavailable")
    if cost not in _COSTS:
        raise TypeError(f"RUNTIME['cost'] must be one of {_COSTS}")
    if cost == "estimated" and not callable(getattr(module, "price", None)):
        raise TypeError("RUNTIME['cost'] = 'estimated' needs price(call)")
    if cost == "estimated":
        revision = getattr(getattr(module, "PRICING", None), "revision", None)
        if not isinstance(revision, str) or not revision:
            raise TypeError("RUNTIME['cost'] = 'estimated' needs a nonempty string PRICING.revision")
    return Runtime(name=name, module=module, read=read, label=info.get("label") or name,
                   provider=info.get("provider") or name, cost=cost, order=int(info.get("order", 100)),
                   pricing=info.get("pricing"),
                   config=dict(info.get("config") or {}))


def runtimes(*, refresh: bool = False) -> list[Runtime]:
    """Reuse the collector's provider list between collection passes."""
    global _providers
    with _providers_lock:
        if refresh or _providers is None:
            _providers = tuple(_discover())
        return list(_providers)


def _discover() -> list[Runtime]:
    """Every runtime with a usage module that loads and keeps the contract. One that doesn't is
    logged (once per reason) and left out, so one broken runtime can't blank the others."""
    out = []
    names = list_capability_providers(CAPABILITY)
    for removed in _broken.keys() - set(names):
        del _broken[removed]
    for name in names:
        try:
            module = try_load_capability(CAPABILITY, agent=name)
            if module is None:
                continue
            out.append(_describe(name, module))
            _broken.pop(name, None)
        except Exception as exc:  # a broken runtime is reported, never fatal
            reason = f"{type(exc).__name__}: {exc}"
            if _broken.get(name) != reason:
                _broken[name] = reason
                logger.warning("usage: runtime %s left out: %s", name, reason)
    return out


def runtime(name: str) -> Optional[Runtime]:
    return next((r for r in runtimes() if r.name == name), None)
