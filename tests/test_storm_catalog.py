"""The catalog's one per-model rule: a model takes the efforts it lists, a
picked model is kept, the CLI's own-choice row and None run no model, and an
alias resolves to its model everywhere."""

from __future__ import annotations

from services.cowork_agent.adapters.contract import EFFORT_ID_MAX, EFFORT_ID_PATTERN, EffortOption, ModelInfo
import asyncio
from types import SimpleNamespace

from services.cowork_agent.storm.engine.catalog import Catalog, Catalogs


def M(mid: str, *, effs: tuple[str, ...] = (), **kw) -> ModelInfo:
    return ModelInfo(id=mid, effort_options=EffortOption.plain(*effs), **kw)


def test_running_keeps_a_picked_default():
    cat = Catalog.of("rt", [M("a", is_default=True, effs=("low",)), M("b")])
    assert cat.running("a", "low") == ("a", "low", True)
    assert cat.running(None, None) == (None, None, True)


def test_cli_choice_row_runs_none_and_is_not_offered():
    cat = Catalog.of("rt", [M("default", cli_choice=True, is_default=True), M("opus", effs=("low",))])
    assert cat.running("default", None)[0] is None and [m.id for m in cat.offered()] == ["opus"]


def test_is_default_real_model_is_offered():
    assert [m.id for m in Catalog.of("rt", [M("g", is_default=True)]).offered()] == ["g"]


def test_effort_checked_against_the_model_only():
    cat = Catalog.of("rt", [M("g45", effs=("low", "high")), M("g47", effs=("low", "high", "xhigh"))])
    assert cat.problem("g45", "xhigh") == "unsupported_effort"
    assert cat.problem("g47", "xhigh") is None
    assert cat.efforts("g45") == ("low", "high")


def test_effort_on_model_without_effort_is_refused():
    cat = Catalog.of("rt", [M("mimo", takes_effort=False), M("big", effs=("low",))])
    assert cat.problem("mimo", "low") == "unsupported_effort"
    assert cat.problem("mimo", None) is None and cat.efforts("mimo") == ()
    assert cat.running("mimo", None) == ("mimo", None, False)


def test_a_model_whose_efforts_are_unknown_takes_any_shaped_effort():
    cat = Catalog.of("rt", [M("plain"), M("big", effs=("low",), is_default=True)])
    assert cat.efforts("plain") == () and [m.id for m in cat.offered()] == ["plain", "big"]
    assert cat.problem("plain", "ultra") is None and cat.problem("plain", "minimal") is None
    assert cat.problem("plain", "Ultra") == "unsupported_effort" and cat.problem("plain", "-x") == "unsupported_effort"
    assert cat.problem("plain", "x" * 33) == "unsupported_effort"
    assert cat.running("plain", "ultra") == ("plain", "ultra", True)
    assert cat.reset("plain", "ultra") is None
    assert cat.problem("big", "ultra") == "unsupported_effort"


def test_an_effort_id_xo_cant_hold_is_never_listed():
    big = M("big", effs=("4.5", "high"), default_effort="4.5", aliases={"big-45": "4.5", "big-hi": "high"})
    odd = M("odd", effs=("Ultra Max",))
    cat = Catalog.of("rt", [big, odd])
    assert cat.efforts("big") == ("high",) and cat.model("big").default_effort is None
    assert dict(cat.model("big").aliases) == {"big-45": None, "big-hi": "high"}     # an old pin still resolves
    assert cat.model("odd").takes_effort is False and cat.problem("odd", "ultra") == "unsupported_effort"


def test_effort_label_is_the_clis_word_from_the_kept_catalog():
    big = ModelInfo(id="big", is_default=True, aliases={"big-x": "xhigh"},
                    effort_options=(EffortOption(id="xhigh", label="Extra High"), EffortOption(id="low", label="Low")))
    listed = [big]

    async def models():
        return listed
    catalogs, runtime = Catalogs(), SimpleNamespace(name="label-rt", models=models)
    Catalog.of("label-rt", [big])                                               # pure: keeps nothing
    assert catalogs.label("label-rt", "big", "xhigh") is None and catalogs.kept("label-rt") is None
    asyncio.run(catalogs.read(runtime))
    assert catalogs.label("label-rt", "big", "xhigh") == "Extra High"
    assert catalogs.label("label-rt", None, "low") == "Low"                     # no model: the default model's
    assert catalogs.label("label-rt", "big-x", "xhigh") == "Extra High"         # an alias reads its model's
    assert catalogs.label("label-rt", "big", "ultra") is None                   # not listed: the id is shown
    assert catalogs.label("never-read", "big", "xhigh") is None and catalogs.label("label-rt", "big", None) is None
    listed = []
    assert asyncio.run(catalogs.read(runtime)).models == ()                     # the read itself is as listed
    assert catalogs.label("label-rt", "big", "xhigh") == "Extra High"           # an empty read keeps the last good one
    assert Catalogs().label("label-rt", "big", "xhigh") is None                 # one store per engine


def test_alias_resolves_everywhere():
    cat = Catalog.of("rt", [M("g", effs=("low", "high"), aliases={"g-low": "low"})])
    assert cat.model("g-low").id == "g" and cat.efforts("g-low") == ("low", "high")
    assert cat.running("g-low", None) == ("g", "low", True) and [m.id for m in cat.offered()] == ["g"]
    assert cat.resolve("g-low", "high") == ("g", "high") and cat.resolve("nope", None) == ("nope", None)
    assert cat.problem("g-low", "high") is None and cat.problem("g-low", "max") == "unsupported_effort"


def test_no_model_takes_the_default_models_efforts_else_the_union():
    named = Catalog.of("rt", [M("a", effs=("low", "high")), M("d", is_default=True, effs=("medium",))])
    assert named.efforts(None) == ("medium",)
    none = Catalog.of("rt", [M("default", cli_choice=True), M("a", effs=("low", "high")), M("b", effs=("max", "low"))])
    assert none.efforts(None) == ("max", "low", "high")              # b lists max below low: each list's order kept


def test_all_efforts_keep_each_offered_models_order():
    cat = Catalog.of("rt", [M("default", cli_choice=True, effs=("zzz",)), M("a", effs=("low", "ultra")),
                            M("b", effs=("medium", "low"))])
    assert cat.all_efforts() == ("medium", "low", "ultra")          # b puts medium below low; never the CLI's row


def test_options_and_effort_option_carry_the_clis_words():
    ultra = EffortOption(id="ultra", label="Ultra", description="Deepest")
    cat = Catalog.of("rt", [ModelInfo(id="a", effort_options=(EffortOption(id="low", label="Low"), ultra))])
    assert cat.options("a") == (EffortOption(id="low", label="Low"), ultra)
    assert cat.effort_option("ultra") == ultra and cat.effort_option("nope") is None


def test_effort_id_shape():
    import re
    assert re.fullmatch(EFFORT_ID_PATTERN, "x-high_2") and not re.fullmatch(EFFORT_ID_PATTERN, "High")
    assert re.fullmatch(EFFORT_ID_PATTERN, "0x") and not any(re.fullmatch(EFFORT_ID_PATTERN, b) for b in ("--foo", "_x", ""))
    assert EFFORT_ID_MAX == 32


def test_describe_skips_the_cli_choice_row():
    cat = Catalog.of("rt", [M("default", cli_choice=True, effs=("zzz",)), M("a", effs=("low",))])
    assert cat.describe() == "the models a, at effort low"


def test_efforts_across_models_keep_lowest_to_highest():
    cat = Catalog.of("rt", [M("a", effs=("low", "high")), M("b", effs=("low", "medium", "high", "max"))])
    assert cat.all_efforts() == ("low", "medium", "high", "max")      # not low, high, medium, max (first seen)
    assert cat.efforts(None) == ("low", "medium", "high", "max")      # no default model: every chooser's, merged


def test_merged_efforts_put_an_id_after_its_predecessor_and_a_lowest_one_first():
    from services.cowork_agent.adapters.contract import merged_efforts
    assert merged_efforts([("medium", "high"), ("low", "high")]) == ("low", "medium", "high")
    assert merged_efforts([("low", "high"), ("high", "max"), ("low", "medium")]) == ("low", "medium", "high", "max")
    assert merged_efforts([("low", "high"), ("medium", "high"), ("low", "medium", "high")]) == ("low", "medium", "high")
    assert merged_efforts([]) == ()
