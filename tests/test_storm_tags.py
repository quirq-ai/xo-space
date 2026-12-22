"""Projects tagged in a Workspace message: XO sends it to each of them, and
the Workspace coordinator replies in the Workspace chat."""

from __future__ import annotations

import asyncio
import json
import unittest
import uuid
from unittest import mock

import services.decision_models as dm
from services.cowork_agent import project_layout
from services.cowork_agent.storm import chats as storm_chats
from services.cowork_agent.storm.chats import ChatRefused, delivery, tags
from services.cowork_agent.storm.control import founder
from tests.fakes import claude
from tests.storm_comms_kit import CommsTestCase
from tests.test_storm_chats_flows import PC, WS, FlowTestCase, done, next_input, start

SEEN = claude.mcp_call("no_reply_needed", {"reason": "seen"})


class TagTests(unittest.TestCase):
    NAMES = {"billing-api": "billing-api", "web": "web", "shop": "store-front", "v1.2": "v1.2"}

    def test_what_counts_as_a_tag(self) -> None:
        for text, expected in (
                ("@billing-api add tests", ["billing-api"]),
                ("hey @WEB, and\n@Billing-API.", ["web", "billing-api"]),       # any case; the order written
                ("@web then @billing-api then @web", ["web", "billing-api"]),   # once each
                ("@shop @store", ["store-front"]),                              # a display name
                ("bump @v1.2... now", ["v1.2"]),                                # trailing dots dropped, inner kept
                ("@web- and @web.", ["web"]),
                ("ask @nope about it, or @workspace", []),
                ("mail me at a@web or (@web)", []),                             # only after whitespace
                ("meet @ 5pm", []),
                ("use `@web` as the handle", []),
                ("```py\n@web\n``` then @billing-api", ["billing-api"]),
                ("```\n@web", []),                                              # a fence never closed
        ):
            with self.subTest(text):
                self.assertEqual(tags.tagged(text, self.NAMES), expected)


class ProjectNameTests(CommsTestCase):
    async def test_a_folder_name_wins_over_a_display_name_and_workspace_is_no_project(self) -> None:
        for folder, display in (("api", "Billing"), ("billing", "Old"), ("ops", "Workspace")):
            project_layout.scaffold_project(folder, display_name=display)
        names = tags.project_names()
        self.assertEqual((names["api"], names["billing"], names["old"]), ("api", "billing", "billing"))
        self.assertNotIn("workspace", names)


class TaggedMessageTests(FlowTestCase):
    async def start(self, *workspace: list[dict], project: list[dict] | None = None) -> None:
        """The Space with projects demo and api; its coordinator plays one
        script for each input it takes."""
        steps = [*start("ws"), *workspace[0]] if workspace else [*start("ws"), SEEN, *done("ws")]
        for more in workspace[1:]:
            steps += [next_input(), *more]
        await self.boot_roles({WS: steps, PC: [*start("pc"), *(project or [SEEN]), *done("pc")]})
        (self.kit.projects / "api").mkdir()
        self.ids = await self.chat_ids()
        self.ws = self.ids["workspace"]

    def forwards(self) -> list[tuple[str, str | None]]:
        """``(project, note)`` of each forward, by project."""
        return self.rows("SELECT c.project_name, h.note FROM hops h JOIN chats c ON c.id = h.chat_id "
                         "WHERE h.kind = 'forward' ORDER BY 1")

    def copies(self, project: str) -> list[str]:
        return [text for kind, text in self.texts(self.ids[project]) if kind == "owner"]

    def woken_with(self, message_id: str) -> str | None:
        """What the Workspace coordinator got with the message, once it did."""
        found = self.rows("SELECT envelope FROM wakes WHERE id = ?", (f"msg:{message_id}",))
        return found[0][0] if found else None

    def decisions(self, message_id: str) -> list[tuple[str, dict]]:
        return [(by, json.loads(route)) for by, route in self.rows(
            "SELECT decided_by, route FROM router_decisions WHERE message_id = ? ORDER BY rowid", (message_id,))]

    async def restart(self) -> None:
        """The lifespan at a restart: what the chats were doing is cancelled."""
        await storm_chats.shutdown()
        self.chats = storm_chats.boot(self.kit.engine, self.queue)

    async def test_every_tagged_project_gets_it_and_the_workspace_replies_and_hears_back(self) -> None:
        replies = [[claude.mcp_call("post_message", {"text": text}), *done("ws", n)] for n, text in enumerate(
            ("demo and api have it.", "Dark mode is on.", "Dark mode is on there too."), 1)]
        await self.start(*replies, project=[claude.mcp_call("post_message", {"text": "Dark mode is on."})])
        text = "@demo and @api: add dark mode"
        said = await self.post(self.ws, text)
        # The two outcomes may reach the coordinator in one input or in two.
        await self.settle(lambda: self.rows("SELECT count(*) FROM wakes WHERE reason = 'request-status' AND "
                                            "state = 'consumed'") == [(2,)] and len(self.decisions(said["id"])) == 2)
        self.assertEqual(self.texts(self.ws)[:2], [("owner", text), ("agent", "demo and api have it.")])
        self.assertEqual((self.copies("demo"), self.copies("api")), ([text], [text]))
        self.assertEqual([p for p, _note in self.forwards()], ["api", "demo"])
        for _project, note in self.forwards():
            self.assertIn("several projects (demo, api); each got the same message", note)
        self.assertIn("XO has already sent this message to demo, api.", self.woken_with(said["id"]))
        # Each forward is a request the workspace follows, and its outcome came back.
        self.assertEqual(self.rows("SELECT message_id, state FROM workspace_requests"), [(said["id"], "answered")] * 2)
        by, route = self.decisions(said["id"])[0]
        self.assertEqual((by, [a["project"] for a in route["actions"]], route["reasons"]),
                         ("tags", ["demo", "api"], []))
        # What XO forwarded for the coordinator isn't counted as its own doing: only its reply is.
        by, route = self.decisions(said["id"])[1]
        self.assertEqual((by, [a["kind"] for a in route["actions"]]), ("agent", ["answer"]))
        self.assertEqual(self.rows("SELECT count(*) FROM wakes WHERE id LIKE 'gate:%'"), [(0,)])

    async def test_a_coordinator_silent_after_the_forward_is_still_gated(self) -> None:
        await self.start(done("ws"), [claude.mcp_call("post_message", {"text": "demo has it."}), *done("ws", 2)])
        await self.post(self.ws, "@demo add dark mode")
        await self.settle(lambda: ("agent", "demo has it.") in self.texts(self.ws))
        self.assertEqual(self.rows("SELECT count(*) FROM wakes WHERE id LIKE 'gate:%'"), [(1,)])
        self.assertEqual(self.forwards(), [("demo", None)])                 # one project: no note to share it out

    async def test_a_project_that_cant_take_it_stops_neither_the_others_nor_the_reply(self) -> None:
        await self.start()
        await founder.stop(self.kit.engine, "coordinator", self.ids["demo"])
        said = await self.post(self.ws, "@demo @api add dark mode")
        await self.settle(lambda: self.woken_with(said["id"]))
        self.assertEqual([p for p, _note in self.forwards()], ["api"])
        self.assertEqual(self.copies("demo"), [])
        note = self.woken_with(said["id"])
        self.assertIn("XO has already sent this message to api.", note)
        self.assertIn("XO could not send it to demo: Stopped by the founder", note)

    async def test_a_decision_model_is_not_asked_about_a_tagged_message(self) -> None:
        await self.start()
        await self.http.post("/api/chat/router/models", json={"provider": "jev", "api_key": "k"})
        await self.http.put("/api/chat/router", json={"mode": "decision", "decision_model": "jev"})
        with mock.patch.object(dm, "ask", side_effect=AssertionError("asked")) as ask:
            said = await self.post(self.ws, "@demo add dark mode")
            await self.settle(lambda: self.woken_with(said["id"]))
        ask.assert_not_called()
        self.assertEqual([p for p, _note in self.forwards()], ["demo"])

    async def test_the_router_off_still_refuses_it(self) -> None:
        await self.start()
        await self.http.put("/api/chat/router", json={"mode": "off"})
        refused = await self.http.post(f"/api/chat/chats/{self.ws}/messages",
                                       json={"text": "@demo hi", "client_id": uuid.uuid4().hex})
        self.assertEqual(refused.status_code, 409)
        self.assertEqual((self.texts(self.ws), self.forwards()), ([], []))

    async def test_a_retried_post_forwards_once(self) -> None:
        await self.start()

        async def post() -> dict:
            return await self.post(self.ws, "@demo @api hi", client_id="same")
        first, second = await asyncio.gather(post(), post())
        await self.settle(lambda: self.woken_with(first["id"]))
        third = await post()
        self.assertEqual({first["id"], second["id"], third["id"]}, {first["id"]})
        self.assertEqual([p for p, _note in self.forwards()], ["api", "demo"])

    async def test_a_restart_part_way_sends_only_what_is_missing(self) -> None:
        await self.start()
        forward = delivery._forward

        async def stuck(chats, chat, message, decision, name, among):
            if name == "api":
                await asyncio.Event().wait()            # the server stops before this one is sent
            await forward(chats, chat, message, decision, name, among)
        with mock.patch.object(delivery, "_forward", stuck):
            said = await self.post(self.ws, "@demo @api hi")
            await self.settle(self.forwards)
        self.assertEqual(([p for p, _note in self.forwards()], self.woken_with(said["id"])), (["demo"], None))
        await self.restart()
        await self.settle(lambda: self.woken_with(said["id"]))
        self.assertEqual([p for p, _note in self.forwards()], ["api", "demo"])
        self.assertIn("XO has already sent this message to demo, api.", self.woken_with(said["id"]))
        self.assertEqual((self.copies("demo"), self.copies("api")), (["@demo @api hi"],) * 2)

    async def test_a_restart_before_the_wake_only_wakes(self) -> None:
        await self.start()
        never = asyncio.Event()
        with mock.patch.object(delivery, "hand_over", lambda *_a, **_kw: never.wait()):
            said = await self.post(self.ws, "@demo hi")
            await self.settle(self.forwards)
        await self.restart()
        await self.settle(lambda: self.woken_with(said["id"]))
        self.assertEqual([p for p, _note in self.forwards()], ["demo"])

    async def test_a_workspace_that_cant_reply_says_who_has_it(self) -> None:
        await self.start()
        refused = ChatRefused("auth_required", "The CLI isn't logged in.", status=409)
        with mock.patch.object(delivery, "to_coordinator", side_effect=refused), \
                self.assertLogs("services.cowork_agent.storm.chats", "ERROR"):
            await self.post(self.ws, "@demo hi")
            await self.settle(lambda: len(self.texts(self.ws)) == 2)
        self.assertEqual(self.texts(self.ws)[1], ("system", "This message reached demo, but the Workspace coordinator "
                                                            "can't reply: The CLI isn't logged in."))

    async def test_untagged_messages_and_project_chats_go_where_they_went(self) -> None:
        await self.start()
        plain = await self.post(self.ws, "how is demo? cc @nobody")
        elsewhere = await self.post(self.ids["demo"], "ask @api about it")
        for said in (plain, elsewhere):
            self.assertNotIn("<system-note>", self.woken_with(said["id"]))      # woken in the POST itself
        self.assertEqual(self.forwards(), [])


if __name__ == "__main__":
    unittest.main()
