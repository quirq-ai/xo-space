import unittest

from services.cowork_agent.opentelemetry_exporter import (
    build_otel_genai_spans,
    GEN_AI_SYSTEM,
    GEN_AI_REQUEST_MODEL,
    GEN_AI_USAGE_INPUT_TOKENS,
    GEN_AI_TOOL_NAME,
)

class TestOpenTelemetryGenAIExporter(unittest.TestCase):
    def test_build_otel_genai_spans_basic(self):
        session_id = "test-session-123"
        agent_name = "claude_code"
        messages = [
            {
                "id": "msg-1",
                "data": {
                    "role": "user",
                    "model_id": "claude-3-7-sonnet",
                    "tokens": {"input": 100, "output": 0},
                    "cost": 0.001,
                },
                "parts": [{"type": "text", "text": "Refactor auth logic"}],
            },
            {
                "id": "msg-2",
                "data": {
                    "role": "assistant",
                    "model_id": "claude-3-7-sonnet",
                    "tokens": {"input": 50, "output": 200},
                    "cost": 0.005,
                },
                "parts": [
                    {"type": "text", "text": "Refactoring now..."},
                    {"type": "tool_call", "name": "Edit", "call_id": "tool-1"},
                ],
            },
        ]

        spans = build_otel_genai_spans(
            session_id=session_id,
            agent_name=agent_name,
            messages=messages,
            directory="/home/user/xo-projects/test",
            title="Test Session",
        )

        root, user_turn, assistant_turn, tool = spans
        self.assertEqual(
            [s["name"] for s in spans],
            ["claude_code: Test Session", "gen_ai.chat user", "gen_ai.chat assistant", "gen_ai.tool Edit"],
        )

        # One trace: session span -> turn spans -> tool span
        self.assertEqual({s["traceId"] for s in spans}, {root["traceId"]})
        self.assertEqual(root["parentSpanId"], "")
        self.assertEqual(user_turn["parentSpanId"], root["spanId"])
        self.assertEqual(assistant_turn["parentSpanId"], root["spanId"])
        self.assertEqual(tool["parentSpanId"], assistant_turn["spanId"])

        def attrs(span):
            return {a["key"]: a["value"] for a in span["attributes"]}

        self.assertEqual(attrs(root)[GEN_AI_SYSTEM]["stringValue"], "claude_code")
        turn = attrs(assistant_turn)
        self.assertEqual(turn[GEN_AI_REQUEST_MODEL]["stringValue"], "claude-3-7-sonnet")
        self.assertEqual(turn[GEN_AI_USAGE_INPUT_TOKENS]["intValue"], "50")
        self.assertEqual(attrs(user_turn)[GEN_AI_USAGE_INPUT_TOKENS]["intValue"], "100")
        self.assertEqual(attrs(tool)[GEN_AI_TOOL_NAME]["stringValue"], "Edit")


if __name__ == "__main__":
    unittest.main()
