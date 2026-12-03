"""Session telemetry says when a figure is unknown: the validator passes a
source's ``null`` through (an absent figure still reads 0, as before), the
merge sums known figures and flags the rest."""

from __future__ import annotations

import types
import unittest
from unittest import mock

from services.cowork_agent.visualizer import session_telemetry as merged


def _payload(source_id: str, *, tokens, cost, tokens_complete=True) -> dict:
    row = {"id": "s", "key": f"{source_id}:s", "agent": source_id, "started_at": "2026-11-27T09:00:00Z",
           "fresh": None if tokens is None else tokens, "output": None if tokens is None else 0,
           "cache_read": None, "cache_write": None, "unclassified": None if tokens is None else 0,
           "tokens": tokens, "cost": cost}
    return {
        "source": {"id": source_id, "label": source_id, "cost_status": "reported" if cost is not None else "unavailable"},
        "totals": {"sessions": 1, "tokens": tokens, "cost_usd": cost, "tokens_complete": tokens_complete},
        "sessions": [row],
        "daily_models": [{"day": "2026-11-27", "agent": source_id, "model": "m", "tokens": tokens, "cost": cost}],
    }


def _runtime(name: str):
    return types.SimpleNamespace(name=name, label=name.title(), cost="reported", config={})


class ValidatorTests(unittest.TestCase):
    def test_an_explicit_null_stays_null_and_an_absent_figure_reads_zero(self) -> None:
        payload = _payload("a", tokens=None, cost=None)
        payload["sessions"].append({"id": "old", "started_at": "2026-11-26T09:00:00Z", "fresh": 5})
        checked = merged._validate_contribution("a", payload)
        unknown, legacy = checked["sessions"]
        self.assertEqual((unknown["tokens"], unknown["fresh"], unknown["cost"], unknown["tokens_known"]),
                         (None, None, None, False))
        self.assertEqual(unknown["own_tokens"], None)
        self.assertEqual((legacy["tokens"], legacy["output"], legacy["cost"]), (5, 0, 0))
        self.assertEqual((checked["daily_models"][0]["tokens"], checked["daily_models"][0]["cost"]), (None, None))

    def test_a_negative_figure_is_still_rejected(self) -> None:
        payload = _payload("a", tokens=-1, cost=None)
        with self.assertRaises(TypeError):
            merged._validate_contribution("a", payload)

    def test_the_merge_sums_known_figures_and_says_what_is_missing(self) -> None:
        payloads = {"known": _payload("known", tokens=100, cost=1.5),
                    "blind": _payload("blind", tokens=None, cost=None, tokens_complete=False)}

        rows = [(_runtime(name), payload, None) for name, payload in payloads.items()]
        with mock.patch.object(merged.telemetry, "sessions", return_value=rows):
            result = merged.build_session_telemetry()
        totals = result["totals"]
        self.assertEqual((totals["tokens"], totals["cost_usd"]), (100, 1.5))
        self.assertEqual(totals["tokens_by_agent"], {"known": 100, "blind": None})
        self.assertEqual(totals["cost_by_agent"], {"known": 1.5, "blind": None})
        self.assertEqual((totals["tokens_complete"], totals["cost_complete"]), (False, False))
        blind = next(s for s in result["meta"]["sources"] if s["id"] == "blind")
        self.assertIsNone(blind["token_count"])

    def test_a_source_that_says_its_cost_is_partial_makes_the_merged_cost_partial(self) -> None:
        payload = _payload("known", tokens=100, cost=1.5)
        payload["totals"]["cost_complete"] = False
        with mock.patch.object(merged.telemetry, "sessions", return_value=[(_runtime("known"), payload, None)]):
            totals = merged.build_session_telemetry()["totals"]
        self.assertEqual((totals["tokens_complete"], totals["cost_complete"]), (True, False))


if __name__ == "__main__":
    unittest.main()
