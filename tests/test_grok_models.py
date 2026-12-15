import unittest

from services.cowork_agent.adapters.grok_build.runtime import model_probe


def _efforts(*rows):
    return [{"id": i, "value": i, "label": label, "description": f"{label} effort", "default": i == "high"}
            for i, label in rows]


# the live session/new shape of 2026-12-10, trimmed to two models
SESSION_NEW = {
    "sessionId": "s1",
    "models": {
        "currentModelId": "grok-4.7",
        "availableModels": [
            {"modelId": "grok-4.7", "name": "Grok 4.7", "description": "SpaceXAI's latest frontier model",
             "_meta": {"supportsReasoningEffort": True, "reasoningEffort": "high",
                       "reasoningEfforts": _efforts(("xhigh", "Extra High"), ("high", "High"),
                                                    ("medium", "Medium"), ("low", "Low"))}},
            {"modelId": "grok-4.5", "name": "Grok 4.5",
             "_meta": {"supportsReasoningEffort": True, "reasoningEffort": "high",
                       "reasoningEfforts": _efforts(("high", "High"), ("medium", "Medium"), ("low", "Low"))}},
        ],
    },
}


class GrokModelsTest(unittest.TestCase):
    def test_grok_models_from_acp(self):
        newest, older = model_probe.models_from(SESSION_NEW)
        self.assertEqual((newest.id, newest.name, newest.description),
                         ("grok-4.7", "Grok 4.7", "SpaceXAI's latest frontier model"))
        self.assertEqual(older.efforts, ("low", "medium", "high"))              # Grok lists highest first: lowest first here
        self.assertEqual(newest.efforts, ("low", "medium", "high", "xhigh"))
        self.assertEqual(newest.effort_options[-1].label, "Extra High")
        self.assertEqual(newest.effort_options[-1].description, "Extra High effort")
        self.assertEqual((newest.default_effort, older.default_effort), ("high", "high"))
        self.assertEqual((newest.is_default, older.is_default), (True, False))
        self.assertTrue(newest.takes_effort and older.takes_effort)

    def test_model_without_effort_support(self):
        result = {"models": {"currentModelId": "a", "availableModels": [
            {"modelId": "a", "name": "A", "_meta": {"supportsReasoningEffort": False}}]}}
        (model,) = model_probe.models_from(result)
        self.assertEqual((model.takes_effort, model.efforts, model.default_effort), (False, (), None))
