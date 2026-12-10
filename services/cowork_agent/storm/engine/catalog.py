"""An agent's catalog: its models and the efforts each takes (design ch 10
§3.3), read from its runtime. Every model or effort storm passes to a CLI is
checked against it: the person's pins, a live session's change
(``Engine.update``) and the router's choice of a new thread's model and
effort (§0.105). One rule: a model takes the efforts it lists, nothing is
mapped or clamped, and a model's alias resolves to it everywhere. A model
that takes effort but lists none is unknown: any shaped id passes. ``Catalog``
is pure; ``Catalogs`` (one per engine) reads a runtime's and keeps its last good one.
"""

from __future__ import annotations

import dataclasses
import re
import threading
from dataclasses import dataclass
from typing import Any, Iterable

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.contract import EFFORT_ID_MAX, EFFORT_ID_PATTERN, Effort, EffortOption, ModelInfo


def _fits(eid: str | None) -> bool:
    return eid is not None and len(eid) <= EFFORT_ID_MAX and re.fullmatch(EFFORT_ID_PATTERN, eid) is not None


def _storable(m: ModelInfo) -> ModelInfo:
    """The model without effort ids XO can't hold (outside EFFORT_ID_PATTERN); they're never offered."""
    kept = tuple(o for o in m.effort_options if _fits(o.id))
    if len(kept) == len(m.effort_options):
        return m
    return dataclasses.replace(m, effort_options=kept, takes_effort=m.takes_effort and bool(kept),
                               default_effort=m.default_effort if _fits(m.default_effort) else None,
                               aliases={a: e if _fits(e) else None for a, e in m.aliases.items()})


def _merged(lists: Iterable[Iterable[str]]) -> tuple[str, ...]:
    """Lowest-to-highest lists as one, keeping each list's order: an id new to the result goes after the one
    before it in its own list."""
    out: list[str] = []
    for ids in lists:
        at = 0
        for eid in ids:
            if eid in out:
                at = out.index(eid) + 1
            else:
                out.insert(at, eid)
                at += 1
    return tuple(out)


@dataclass(frozen=True)
class Catalog:
    agent: str
    models: tuple[ModelInfo, ...]

    @classmethod
    def of(cls, agent: str, models: list[ModelInfo]) -> "Catalog":
        return cls(agent, tuple(_storable(m) for m in models))

    def resolve(self, model: str | None, effort: str | None) -> tuple[str | None, str | None]:
        """An alias as its model, at the effort it implies unless one is given; anything else as given."""
        if model is not None and not any(m.id == model for m in self.models):
            owner = next((m for m in self.models if model in m.aliases), None)
            if owner is not None:
                return owner.id, effort or owner.aliases[model]
        return model, effort

    def model(self, model_id: str | None) -> ModelInfo | None:
        resolved, _effort = self.resolve(model_id, None)
        return next((m for m in self.models if m.id == resolved), None)

    def options(self, model_id: str | None) -> tuple[EffortOption, ...]:
        """The model's own effort options; with no model, the default model's, else every chooser's."""
        if model_id is None:
            default = next((m for m in self.models if m.is_default), None)
            if default is not None:
                return self.options(default.id)
            every = [self.options(m.id) for m in self.models if not m.cli_choice]
            first = {o.id: o for options in reversed(every) for o in options}
            return tuple(first[eid] for eid in _merged([o.id for o in options] for options in every))
        found = self.model(model_id)
        return found.effort_options if found is not None and found.takes_effort else ()

    def efforts(self, model_id: str | None) -> tuple[Effort, ...]:
        return tuple(o.id for o in self.options(model_id))

    def unknown_efforts(self, model_id: str | None) -> bool:
        """The model (None: the default row) takes effort but its CLI didn't say which: any shaped id is let through."""
        found = self.model(model_id) if model_id is not None else next((m for m in self.models if m.is_default), None)
        return found is not None and found.takes_effort and not found.effort_options

    def offered(self) -> tuple[ModelInfo, ...]:
        """The models a person or router chooses from: one per family (its ``family_default`` model, else the
        first listed), else one per name, in catalog order; never the CLI's own-choice row."""
        stands: dict[tuple[str, str], ModelInfo] = {}
        for m in self.models:
            if m.cli_choice:
                continue
            key = ("family", m.family) if m.family else ("name", m.name or m.id)
            if key not in stands or (m.family_default and not stands[key].family_default):
                stands[key] = m
        return tuple(stands.values())

    def all_efforts(self) -> tuple[Effort, ...]:
        """Every effort an offered model takes, lowest to highest as the models list them."""
        return _merged(self.efforts(m.id) for m in self.offered())

    def effort_option(self, eid: str) -> EffortOption | None:
        """The first model's option with the id ``eid`` (its label and description)."""
        return next((o for m in self.models for o in m.effort_options if o.id == eid), None)

    def problem(self, model: str | None, effort: str | None) -> str | None:
        """``unsupported_model`` or ``unsupported_effort`` when the catalog
        lacks the pair (the effort checked with the model), else None."""
        model, effort = self.resolve(model, effort)
        if model is not None and self.model(model) is None:
            return "unsupported_model"
        if effort is not None and effort not in self.efforts(model):
            if self.unknown_efforts(model) and _fits(effort):
                return None
            return "unsupported_effort"
        return None

    def reset(self, model: str | None, kept: str | None) -> dict[str, Any] | None:
        """A kept effort the newly picked ``model`` (None: the default model) doesn't list: ``{from, to, why}``,
        ``to`` its default effort (else None, the CLI's own); None when it takes it, takes none, or isn't held."""
        found = self.model(model) if model is not None else next((m for m in self.models if m.is_default), None)
        if kept is None or found is None or not found.takes_effort or kept in self.efforts(model) \
                or self.unknown_efforts(model):
            return None
        to = found.default_effort if found.default_effort in self.efforts(model) else None
        return {"from": kept, "to": to, "why": f"{found.id} doesn't take effort {kept}, so it runs at "
                                              f"{f'effort {to}, its default' if to else 'its own default effort'}."}

    def running(self, model: str | None, effort: str | None) -> tuple[str | None, str | None, bool]:
        """A checked pair as the CLI runs it: ``(model, effort, takes_effort)``. A picked model is kept as
        picked; the CLI's own-choice row and None are no model (the CLI's own), and a model that takes no
        effort runs with none. A model the catalog doesn't hold is passed through."""
        model, effort = self.resolve(model, effort)
        found = self.model(model)
        if found is None:
            return model, effort, True
        return (None if found.cli_choice else model), (effort if found.takes_effort else None), found.takes_effort

    def describe(self) -> str:
        """The catalog in one clause: its models by id (and name), and their
        efforts; a model that takes fewer, or none, is named with its own. The CLI's own-choice row isn't one."""
        rows = [m for m in self.models if not m.cli_choice]
        models = ", ".join(m.id if not m.name or m.name == m.id else f"{m.id} ({m.name})" for m in rows)
        every = self.all_efforts()
        fewer = [f"{m.id} takes no effort" if not self.efforts(m.id) else f"{m.id} only {', '.join(self.efforts(m.id))}"
                 for m in rows if set(self.efforts(m.id)) != set(every)]
        return (f"the models {models or 'none'}, at effort {', '.join(every) or 'none'}"
                + (f" ({'; '.join(fewer)})" if fewer else ""))


class Catalogs:
    """Each runtime's last good catalog (one store per engine): every read goes through ``read``, and a read that
    lists models is kept, for views that label an effort without waiting on a CLI."""

    def __init__(self) -> None:
        self._lock = threading.Lock()           # /api/models reads on worker threads
        self._kept: dict[str, Catalog] = {}

    async def read(self, runtime: c.Runtime, agent: str | None = None) -> Catalog:
        """The runtime's catalog now (its ``RuntimeFailure`` raised as is); an empty read keeps the last good one.
        ``agent``: the name it is kept under, when not ``runtime.name``."""
        catalog = Catalog.of(agent or runtime.name, await runtime.models())
        if catalog.models:
            with self._lock:
                self._kept[catalog.agent] = catalog
        return catalog

    def kept(self, agent: str | None) -> Catalog | None:
        with self._lock:
            return self._kept.get(agent) if agent else None

    def label(self, agent: str | None, model: str | None, effort: str | None) -> str | None:
        """The CLI's own word for ``effort`` on ``model`` from ``agent``'s kept catalog; None when none is kept."""
        catalog = self.kept(agent) if effort else None
        if catalog is None:
            return None
        option = next((o for o in catalog.options(model) if o.id == effort), None) or catalog.effort_option(effort)
        return option.label if option else None
