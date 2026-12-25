"""Storm's session engine on the fake claude CLI (design ch 07; ch 18 §2's
proof for PR 7): one turn end to end, idle release at 10 minutes, Stop, hold
and answer, park and wake, epochs fencing a stale process, boot recovery, wake
idempotency and batching, the admission gates."""

from __future__ import annotations

import asyncio
import json
import os
import unittest
import unittest.mock

from services.cowork_agent.adapters import contract as c
from services.cowork_agent.storm.engine.catalog import Catalog
from services.cowork_agent.adapters.claude_code.runtime import ClaudeRuntime
from services.cowork_agent.adapters.codex.runtime.core import CodexRuntime
from tests.fakes import claude, expect, install, scenario
from tests.fakes import codex as cx
from services.cowork_agent.storm.engine import Decision, SessionRefused, Wake, WouldStopRuns
from services.cowork_agent.storm.engine.engine import BACKGROUND, pool_id
from services.cowork_agent.storm.jobs.runs import PRIORITY as JOB_PRIORITY
from tests.storm_engine_kit import AGENT, SID, Desk, Kit, message


class EngineTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.kit = Kit()

    async def asyncTearDown(self) -> None:
        await self.kit.close()

    def started(self, *after: dict) -> list[dict]:
        return [*claude.initialize(), claude.user_message(), claude.init(SID), *after]


class TurnTests(EngineTestCase):
    async def test_one_turn_end_to_end(self) -> None:
        kit = self.kit
        kit.scenario(self.started(*claude.text_turn(SID, "hi there"), claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()

        self.assertTrue(await engine.deliver(sid, message(1, "hello")))
        finished = await kit.recorder.seen("turn.finished", session_id=sid)
        # The turn names the input it started with as it starts (a client ties it to its message then).
        self.assertEqual(kit.recorder.of("turn.started", sid)[0].data, {"origin": "person", "wakes": ["msg:cmsg_1"]})

        # The wake was consumed in the turn-end transaction itself.
        self.assertEqual(finished.data["wakes"], ["msg:cmsg_1"])
        self.assertEqual(finished.data["status"], "finished")
        self.assertEqual(kit.rows("SELECT state, turn_id FROM wakes"), [("consumed", finished.turn_id)])
        (turn,) = kit.rows("SELECT status, origin, steps, tool_calls, wall_ms IS NOT NULL, cost_source, "
                           "json_extract(usage, '$.input') FROM turns")
        self.assertEqual(turn, ("finished", "person", 1, 0, 1, "reported", 10))
        # Spawned through the engine's launcher, registered while it ran.
        (run,) = kit.runs()
        self.assertEqual(run["stdin"][1]["message"]["content"][0]["text"], "hello")
        await kit.recorder.seen("session", session_id=sid, status="warm", count=2)   # attached, then idle
        self.assertEqual(len(kit.rows("SELECT pid FROM procs WHERE session_id = ?", (sid,))), 1)
        view = await engine.get_session(sid)
        self.assertEqual((view["state"], view["native_id"] is not None, view["epoch"]), ("warm", True, 1))
        # Everything under the state root override, nothing under ~/.quirq.
        self.assertTrue((kit.state / "engine" / "xo.db").is_file())
        self.assertTrue((kit.state / "run" / "engine.lock").is_file())
        self.assertFalse((kit.home / ".quirq").exists())
        # The state log, in seq order, in one vocabulary.
        types = kit.recorder.types(sid)
        self.assertEqual(types[:3], ["session", "session", "session"])        # created, starting, attached
        self.assertEqual([t for t in types if t.startswith("turn.")], ["turn.started", "turn.finished"])
        self.assertIn("step.text", types)

    async def test_view_reports_running_live(self) -> None:
        kit = self.kit
        kit.scenario(self.started(*claude.text_turn(SID, "hi"), claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1, "hello"))
        await kit.recorder.seen("turn.finished", session_id=sid)
        live = engine._live[sid]
        view = await engine.get_session(sid)
        self.assertEqual((view["running"]["model"], view["running"]["effort"]), live.session.running())
        listed = [c.ModelInfo(id="m-1", effort_options=(c.EffortOption(id="high", label="High"),))]
        runtime = unittest.mock.Mock(models=unittest.mock.AsyncMock(side_effect=lambda: listed))
        runtime.name = view["agent"]
        Catalog.of(view["agent"], listed)                       # pure: another engine's or test's read labels nothing
        with unittest.mock.patch.object(live.session, "running", return_value=("m-1", "high")):
            self.assertIsNone((await engine.get_session(sid))["running"]["effort_label"])      # this engine read none
            await engine.catalogs.read(runtime)
            self.assertEqual((await engine.get_session(sid))["running"], {"model": "m-1", "effort": "high", "effort_label": "High"})
            listed = []
            await engine.catalogs.read(runtime)                 # an empty read keeps the last good catalog
            self.assertEqual((await engine.get_session(sid))["running"]["effort_label"], "High")
            listed = [c.ModelInfo(id="m-1")]                    # listed without that effort: no label
            await engine.catalogs.read(runtime)
            self.assertIsNone((await engine.get_session(sid))["running"]["effort_label"])

    async def test_view_running_none_when_cold(self) -> None:
        kit = self.kit
        kit.scenario(self.started(*claude.text_turn(SID, "hi"), claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()
        self.assertIsNone((await engine.get_session(sid))["running"])

    async def test_a_wake_is_delivered_once_and_waiting_wakes_share_one_turn_in_order(self) -> None:
        kit = self.kit
        kit.scenario(self.started({"sleep": 1.0}, *claude.text_turn(SID, "one"), claude.idle(SID),
                                  claude.user_message(), *claude.text_turn(SID, "two", message_id="m2"),
                                  claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1, "first"))
        await kit.recorder.seen("turn.started", session_id=sid)
        # While the turn runs: two more inputs, one of them delivered twice.
        self.assertTrue(await engine.deliver(sid, message(2, "second")))
        self.assertTrue(await engine.deliver(sid, message(3, "third")))
        self.assertFalse(await engine.deliver(sid, message(2, "second, again")))
        second = await kit.recorder.seen("turn.finished", session_id=sid, count=2)
        self.assertEqual(second.data["wakes"], ["msg:cmsg_2", "msg:cmsg_3"])
        (run,) = kit.runs()                          # one process for both turns
        user = [line for line in run["stdin"] if line.get("type") == "user"]
        self.assertEqual([u["message"]["content"][0]["text"] for u in user],
                         ["first", "[1 of 2: message]\nsecond\n\n[2 of 2: message]\nthird"])   # each its own block
        self.assertEqual(kit.rows("SELECT id, state FROM wakes ORDER BY rowid"),
                         [("msg:cmsg_1", "consumed"), ("msg:cmsg_2", "consumed"), ("msg:cmsg_3", "consumed")])

    async def test_add_joins_the_running_turn_where_the_runtime_steers(self) -> None:
        kit = self.kit
        kit.scenario(self.started(claude.user_message(), *claude.text_turn(SID, "both"), claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1, "first"))
        started = await kit.recorder.seen("turn.started", session_id=sid)
        await engine.deliver(sid, message(2, "and this", delivery="add"))
        finished = await kit.recorder.seen("turn.finished", session_id=sid)
        self.assertEqual(finished.turn_id, started.turn_id)
        self.assertEqual(finished.data["wakes"], ["msg:cmsg_1", "msg:cmsg_2"])
        self.assertEqual(len(kit.rows("SELECT id FROM turns")), 1)


class CodexSteerTests(EngineTestCase):
    async def test_add_steers_a_running_codex_turn(self) -> None:
        """An ``add`` wake joins a running Codex turn through ``turn/steer``, on the fake app-server."""
        kit, thread = self.kit, "01a165ad-83f1-72e2-a03d-5bfa9b662c93"
        steps = [*cx.started(thread), *cx.turn_start(thread, "tu"), cx.command_started(thread, "tu", "e1", "sleep 5"),
                 *cx.steer(thread, "tu"), cx.command_completed(thread, "tu", "e1", "sleep 5"),
                 *cx.agent_message(thread, "tu", "both"), *cx.turn_end(thread, "tu")]
        fake = install("codex", kit.root / "bin", scenario(steps, argv=[cx.version()]))
        (kit.home / ".codex").mkdir()
        with unittest.mock.patch.dict(os.environ, {"CODEX_CLI_PATH": str(fake.path)}):
            engine = await kit.boot_with(CodexRuntime(home=kit.home / ".codex"))
            sid = await kit.session()
            await engine.deliver(sid, message(1, "sleep"))
            started = await kit.recorder.seen("turn.started", session_id=sid)
            await engine.deliver(sid, message(2, "and this", delivery="add"))
            finished = await kit.recorder.seen("turn.finished", session_id=sid)
        self.assertEqual(finished.turn_id, started.turn_id)
        self.assertEqual(finished.data["wakes"], ["msg:cmsg_1", "msg:cmsg_2"])


class PermissionModeChangeTests(EngineTestCase):
    async def start_auto(self, *, running: bool, fail_resume: bool = False):
        kit = self.kit
        steps = [{"sleep": 1.0}] if running else []
        turn = [claude.user_message(), claude.init(SID), *claude.text_turn(SID, "ok"), claude.idle(SID)]
        fake = install("claude", kit.root / "bin", {
            "argv": [claude.version(), claude.auth_status()],
            "runs": [
                [*claude.initialize(mode="auto"), *turn[:2], *steps, *turn[2:]],
                [*claude.initialize(mode="bypassPermissions"), *turn],
            ],
        })
        os.environ["CLAUDE_CLI_PATH"] = str(fake.path)
        runtime = ClaudeRuntime(claude_home=kit.home / ".claude")
        original_open = runtime.open
        opened = []

        async def record_open(spec, host, *, session_id):
            opened.append(spec)
            if fail_resume and spec.resume:
                raise c.RuntimeFailure("session_not_found", "The native session was not found")
            return await original_open(spec, host, session_id=session_id)

        runtime.open = record_open
        engine = await kit.boot_with(runtime)
        sid = await kit.session(permissions=c.PermissionPolicy(mode="auto"))
        await engine.deliver(sid, message(1))
        if running:
            await kit.recorder.seen("turn.started", session_id=sid)
        else:
            await kit.recorder.seen("session", session_id=sid, status="warm", count=2)
        return engine, sid, opened

    async def next_turn(self, engine, sid):
        await engine.deliver(sid, message(2))
        async with self.kit.pacing():
            await self.kit.recorder.seen("turn.finished", session_id=sid, count=2)

    async def test_mode_change_respawns_at_turn_end_same_native_id(self) -> None:
        engine, sid, opened = await self.start_auto(running=True)
        live = engine._live[sid]
        native = live.native_id

        await engine.update(sid, permission_mode="bypass")
        self.assertIs(engine._live[sid], live)
        self.assertEqual(live.session._spec.permissions.mode, "auto")
        self.assertEqual(self.kit.recorder.of("turn.finished", sid), [])

        await self.next_turn(engine, sid)
        self.assertEqual(len(opened), 2)
        self.assertEqual((opened[1].permissions.mode, opened[1].resume), ("bypass", native))
        self.assertEqual((await engine.get_session(sid))["native_id"], native)

    async def test_mode_change_when_idle_applies_next_turn(self) -> None:
        engine, sid, opened = await self.start_auto(running=False)
        native = engine._live[sid].native_id
        await engine.update(sid, permission_mode="bypass")
        await self.next_turn(engine, sid)
        self.assertEqual(len(opened), 2)
        self.assertEqual((opened[1].permissions.mode, opened[1].resume), ("bypass", native))

    async def test_opened_mode_is_the_running_mode(self) -> None:
        engine, sid, _ = await self.start_auto(running=True)
        live = engine._live[sid]
        await engine.update(sid, permission_mode="bypass")
        self.assertEqual((live.spec.permissions.mode, live.opened_mode), ("bypass", "auto"))
        await self.next_turn(engine, sid)
        live = engine._live[sid]
        self.assertEqual((live.spec.permissions.mode, live.opened_mode), ("bypass", "bypass"))

    async def test_mode_change_resume_failure_is_reported(self) -> None:
        engine, sid, opened = await self.start_auto(running=False, fail_resume=True)
        native = engine._live[sid].native_id
        await engine.update(sid, permission_mode="bypass")
        await engine.deliver(sid, message(2))
        async with self.kit.pacing():
            failed = await self.kit.recorder.seen("session", session_id=sid, reason="open_failed")
        self.assertEqual(failed.data["error"], "The native session was not found")
        self.assertFalse(failed.data["retryable"])
        self.assertEqual([spec.resume for spec in opened], [None, native])
        self.assertEqual((await engine.get_session(sid))["native_id"], native)


class IdleTests(EngineTestCase):
    async def test_an_idle_process_is_released_after_ten_minutes_and_resumed_on_the_next_wake(self) -> None:
        kit = self.kit
        kit.scenario(self.started(*claude.text_turn(SID, "hi"), claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        await kit.recorder.seen("session", session_id=sid, status="warm", count=2)
        native = (await engine.get_session(sid))["native_id"]
        await kit.idle_timer()
        kit.clock.advance(599)
        await asyncio.sleep(0.05)
        self.assertEqual((await engine.get_session(sid))["state"], "warm")
        kit.clock.advance(1)
        released = await kit.recorder.seen("session", session_id=sid, status="cold", count=2)
        self.assertEqual(released.data["reason"], "idle")
        await kit.recorder.wait(lambda: not kit.rows("SELECT pid FROM procs"))

        await engine.deliver(sid, message(2))
        await kit.recorder.seen("turn.finished", session_id=sid, count=2)
        first, second = kit.runs()
        self.assertNotIn("--resume", first["argv"])
        self.assertEqual(second["argv"][second["argv"].index("--resume") + 1], native)
        self.assertEqual((await engine.get_session(sid))["epoch"], 2)

    async def test_a_live_sub_agent_keeps_the_session_busy(self) -> None:
        kit = self.kit
        kit.scenario(self.started(claude.task_started(SID, "task-1"), *claude.text_turn(SID, "launched"),
                                  claude.idle(SID), {"sleep": 1.0},
                                  claude.system(SID, "task_notification", task_id="task-1", status="completed",
                                                summary="done")))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        await kit.recorder.seen("turn.finished", session_id=sid)
        kit.clock.advance(3600)
        await asyncio.sleep(0.05)
        self.assertEqual((await engine.get_session(sid))["state"], "running")     # the run still works
        await kit.recorder.seen("run.finished", session_id=sid)
        await kit.recorder.seen("session", session_id=sid, status="warm", count=2)
        await kit.idle_timer()
        kit.clock.advance(600)
        await kit.recorder.seen("session", session_id=sid, status="cold", count=2)


class StopTests(EngineTestCase):
    async def test_stop_interrupts_the_turn_and_records_what_ran_last(self) -> None:
        kit = self.kit
        kit.scenario(self.started(claude.tool_call(SID, "t1", "Bash", {"command": "make test"}),
                                  *claude.host_control("interrupt"),
                                  claude.result(SID, "", subtype="error_during_execution",
                                                terminal_reason="aborted_tools"),
                                  claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        await kit.recorder.seen("step.tool", session_id=sid)
        result = await engine.stop(sid, by="person")
        stopped = await kit.recorder.seen("turn.stopped", session_id=sid)
        self.assertEqual((result.stopped, result.turn_id), (True, stopped.turn_id))
        self.assertEqual(stopped.data["by"], "person")
        self.assertTrue(stopped.data["last_step"])
        self.assertEqual(kit.rows("SELECT status FROM turns"), [("stopped",)])
        await kit.recorder.seen("session", session_id=sid, status="warm", count=2)
        self.assertIn("stopping", [e.data["status"] for e in kit.recorder.of("session", sid)])
        self.assertEqual((await engine.stop(sid, by="person")).stopped, False)    # nothing runs now

    async def test_a_stopped_turn_that_ends_in_a_passing_error_isnt_run_again(self) -> None:
        kit = self.kit
        kit.scenario(self.started(claude.tool_call(SID, "t1", "Bash", {"command": "make test"}),
                                  *claude.host_control("interrupt"),
                                  {"emit": {"type": "result", "subtype": "error_during_execution", "is_error": True,
                                            "result": "", "api_error_status": 529, "session_id": SID}},
                                  claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        await kit.recorder.seen("step.tool", session_id=sid)
        await engine.stop(sid, by="person")
        await kit.recorder.seen("turn.stopped", session_id=sid)
        self.assertEqual(kit.rows("SELECT status FROM turns"), [("stopped",)])
        self.assertEqual(kit.rows("SELECT state FROM wakes"), [("consumed",)])

    async def test_a_turn_that_ignores_the_interrupt_loses_its_process_group(self) -> None:
        kit = self.kit
        kit.scenario(self.started(claude.tool_call(SID, "t1", "Bash", {"command": "sleep 100"}),
                                  expect({"type": "control_request", "request": {"subtype": "interrupt"}}),
                                  {"sleep": 60}))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        await kit.recorder.seen("step.tool", session_id=sid)
        with unittest.mock.patch("services.cowork_agent.storm.engine.session.STOP_GRACE_S", 0.5):
            await engine.stop(sid, by="person")
        await kit.recorder.seen("turn.stopped", session_id=sid)
        closed = await kit.recorder.seen("session", session_id=sid, status="cold", count=2)
        self.assertEqual(closed.data["reason"], "interrupted")
        await kit.recorder.wait(lambda: not kit.rows("SELECT pid FROM procs"))


PUSH = {"command": "git push origin main"}


class HoldParkTests(EngineTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.desk = Desk(loop=asyncio.get_running_loop())

    async def test_a_call_is_held_until_the_person_answers(self) -> None:
        kit = self.kit
        kit.scenario(self.started(claude.tool_call(SID, "t1", "Bash", PUSH),
                                  claude.can_use_tool("p1", "Bash", PUSH, tool_use_id="t1"),
                                  claude.permission_answer("p1", "allow"), claude.tool_result(SID, "t1", "pushed"),
                                  *claude.text_turn(SID, "done"), claude.idle(SID)))
        engine = await kit.boot(desk=self.desk)
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        opened = await kit.recorder.seen("review.opened", session_id=sid)
        waiting = await kit.recorder.seen("session", session_id=sid, status="waiting_on_person")
        self.assertEqual(waiting.seq, opened.seq + 1)                 # one transaction
        (item, ask), = self.desk.opened
        self.assertEqual((ask.kind, ask.request.command, ask.call.tool), ("permission", "git push origin main",
                                                                          "Bash"))
        # Held as long as it takes: an hour later, nothing has moved.
        kit.clock.advance(3600)
        await asyncio.sleep(0.1)
        self.assertEqual((await engine.get_session(sid))["state"], "waiting_on_person")
        self.assertEqual(self.desk.parked, [])

        delivery = await engine.deliver_decision(item, Decision(allow=True), ask.call,
                                                 self.desk.record(item, "allow"))
        self.assertEqual(delivery, "in_call")
        finished = await kit.recorder.seen("turn.finished", session_id=sid)
        self.assertGreaterEqual(finished.data["wait_person_ms"], 3_600_000)
        self.assertEqual(kit.rows("SELECT state, delivery FROM review_items"), [("decided", "in_call")])
        self.assertEqual(kit.rows("SELECT count(*) FROM grants"), [(0,)])

    async def test_routine_work_is_allowed_without_asking(self) -> None:
        kit = self.kit
        (kit.work / "a.txt").write_text("x")
        read = {"file_path": str(kit.work / "a.txt")}
        kit.scenario(self.started(claude.tool_call(SID, "t1", "Read", read),
                                  claude.can_use_tool("p1", "Read", read, tool_use_id="t1"),
                                  claude.permission_answer("p1", "allow"), claude.tool_result(SID, "t1", "x"),
                                  *claude.text_turn(SID, "read it"), claude.idle(SID)))
        engine = await kit.boot(desk=self.desk)
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        await kit.recorder.seen("turn.finished", session_id=sid)
        self.assertEqual(self.desk.opened, [])

    async def test_without_a_review_queue_an_ask_is_denied(self) -> None:
        kit = self.kit
        kit.scenario(self.started(claude.tool_call(SID, "t1", "Bash", PUSH),
                                  claude.can_use_tool("p1", "Bash", PUSH, tool_use_id="t1"),
                                  claude.permission_answer("p1", "deny"), claude.tool_result(SID, "t1", "no"),
                                  *claude.text_turn(SID, "ok"), claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        await kit.recorder.seen("turn.finished", session_id=sid)
        (run,) = kit.runs()
        answer = next(line for line in run["stdin"] if line.get("type") == "control_response"
                      and line["response"].get("request_id") == "p1")
        self.assertIn("review queue", answer["response"]["response"]["message"])
        self.assertNotIn("waiting_on_person", [e.data["status"] for e in kit.recorder.of("session", sid)])

    async def test_a_native_question_is_held_and_answered_in_the_call(self) -> None:
        kit = self.kit
        kit.scenario(self.started(claude.ask_user_question("q1", "Which branch?", ["main", "dev"]),
                                  claude.permission_answer("q1", "allow"), *claude.text_turn(SID, "ok"),
                                  claude.idle(SID)))
        engine = await kit.boot(desk=self.desk)
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        await kit.recorder.seen("review.opened", session_id=sid, kind="question")
        (item, ask), = self.desk.opened
        await engine.deliver_decision(item, Decision(allow=True, answers={"Which branch?": "dev"}), ask.call,
                                      self.desk.record(item, "answer"))
        await kit.recorder.seen("turn.finished", session_id=sid)
        (run,) = kit.runs()
        answer = next(line for line in run["stdin"] if line.get("type") == "control_response"
                      and line["response"].get("request_id") == "q1")["response"]["response"]
        self.assertEqual(answer["updatedInput"]["answers"], {"Which branch?": "dev"})

    async def test_a_call_the_cli_withdraws_withdraws_its_item(self) -> None:
        kit = self.kit
        kit.scenario(self.started(claude.tool_call(SID, "t1", "Bash", PUSH),
                                  claude.can_use_tool("p1", "Bash", PUSH, tool_use_id="t1"), {"sleep": 0.3},
                                  {"emit": {"type": "control_cancel_request", "request_id": "p1"}},
                                  *claude.text_turn(SID, "never mind"), claude.idle(SID)))
        engine = await kit.boot(desk=self.desk)
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        await kit.recorder.seen("turn.finished", session_id=sid)
        await kit.until(lambda: self.desk.withdrawn)
        self.assertEqual(self.desk.withdrawn, [(self.desk.opened[0][0], "withdrawn")])
        self.assertEqual(self.desk.parked, [])

    async def test_a_call_held_when_its_process_dies_is_parked_and_decided_as_a_grant(self) -> None:
        kit = self.kit
        kit.scenario(self.started(claude.tool_call(SID, "t1", "Bash", PUSH),
                                  claude.can_use_tool("p1", "Bash", PUSH, tool_use_id="t1"), {"sleep": 0.3},
                                  {"exit": 1}))
        engine = await kit.boot(desk=self.desk)
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        parked = await kit.recorder.seen("session", session_id=sid, status="parked")
        (item, ask), = self.desk.opened
        self.assertEqual(self.desk.parked, [(item, "process_ended")])
        self.assertEqual(parked.data["reason"], "process_died")
        (turn,) = kit.rows("SELECT status, stop_reason FROM turns")
        self.assertEqual(turn, ("failed", "failed"))
        self.assertIn("claude exited", kit.recorder.of("turn.finished", sid)[0].data["error"])
        # Its epoch is gone: the allow becomes a grant and a wake, never an
        # answer into another process.
        self.assertEqual(await engine.deliver_decision(item, Decision(allow=True), ask.call,
                                                       self.desk.record(item, "allow")), "grant")
        self.assertEqual(kit.rows("SELECT tool, input_sha256 = ? FROM grants", (ask.call.input_sha256,)),
                         [("Bash", 1)])
        # The crash handed the person's message back and the session backs off a moment.
        self.assertEqual(kit.rows("SELECT id, state, redelivery FROM wakes WHERE id LIKE 'msg:%'"),
                         [("msg:cmsg_1", "queued", 1)])
        kit.clock.advance(2)
        await kit.recorder.seen("session", session_id=sid, status="starting", count=2)   # woken


class EpochTests(EngineTestCase):
    async def test_a_stale_process_is_fenced_and_what_it_says_is_dropped(self) -> None:
        kit = self.kit
        kit.scenario(self.started({"sleep": 0.5}, *claude.text_turn(SID, "late"), claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()
        with self.assertLogs("services.cowork_agent.storm.engine", "WARNING") as logs:
            await engine.deliver(sid, message(1))
            started = await kit.recorder.seen("turn.started", session_id=sid)
            # Another attach moves the epoch on (as a restart's recovery does).
            await engine.store.write(lambda tx: tx.execute("UPDATE sessions SET epoch = epoch + 1 WHERE id = ?",
                                                           (sid,)))
            await kit.until(lambda: not kit.rows("SELECT pid FROM procs"))
        self.assertTrue(any("stale process" in line for line in logs.output))
        self.assertEqual(kit.rows("SELECT status FROM turns WHERE id = ?", (started.turn_id,)), [("running",)])
        self.assertEqual(kit.recorder.of("turn.finished"), [])
        # Taken by the turn, or still queued if the process went stale before
        # the wake was handed over: either way a later boot redelivers it.
        self.assertIn(kit.rows("SELECT state FROM wakes"), ([("taken",)], [("queued",)]))


class RecoveryTests(EngineTestCase):
    async def crashed(self, count: int, *, steps: list[dict]) -> list[str]:
        """Sessions caught mid-turn by a crash: a running turn, its wake taken."""
        kit = self.kit
        kit.scenario(steps)
        await kit.boot()
        ids = [await kit.session() for _ in range(count)]
        await self.kit_restart_store(ids)
        return ids

    async def kit_restart_store(self, ids: list[str]) -> None:
        from services.cowork_agent.storm import engine as storm_engine
        await storm_engine.shutdown()
        for n, sid in enumerate(ids):
            kit_rows = [("UPDATE sessions SET status = 'running', epoch = 1 WHERE id = ?", (sid,)),
                        ("INSERT INTO turns (id, session_id, epoch, origin, status, started_at) VALUES (?, ?, 1, "
                         "'person', 'running', '2026-10-15T09:00:00Z')", (f"turn_crash{n}", sid)),
                        ("INSERT INTO wakes (id, session_id, priority, reason, envelope, meta, state, turn_id, "
                         "created_at, taken_at) VALUES (?, ?, 'now', 'message', ?, '{\"origin\": \"person\"}', "
                         "'taken', ?, ?, ?)", (f"msg:cmsg_{n}", sid, f"do {n}", f"turn_crash{n}",
                                               f"2026-10-15T09:00:0{n}Z", "2026-10-15T09:00:10Z"))]
            for sql, params in kit_rows:
                self.kit.execute(sql, params)

    async def test_boot_requeues_taken_wakes_and_re_admits_them_four_at_a_time(self) -> None:
        kit = self.kit
        steps = [{"sleep": 1.0}, *claude.initialize(), claude.user_message(), claude.init(SID),
                 *claude.text_turn(SID, "resumed"), claude.idle(SID)]
        ids = await self.crashed(6, steps=steps)
        engine = await kit.boot()
        peak = 0

        def measure() -> None:
            nonlocal peak
            peak = max(peak, engine._starting)
        async with kit.pacing(measure):           # time passes; spawn pacing lets about two a second through
            for sid in ids:
                await kit.recorder.seen("turn.finished", session_id=sid)
        self.assertEqual(peak, 4)                  # each one opens for a second: never more than four at once
        starts = [e.session_id for e in kit.recorder.of("session") if e.data["status"] == "starting"]
        self.assertEqual(sorted(starts), sorted(ids))
        runs = kit.runs()
        self.assertEqual(len(runs), 6)
        # Six processes wrote one record file at once: read their inputs together.
        inputs = [line["message"]["content"][0]["text"] for r in runs for line in r["stdin"]
                  if line.get("type") == "user"]
        self.assertEqual(len(inputs), 6)
        self.assertTrue(all(t.startswith("Your previous turn was interrupted after it started") for t in inputs))
        # A restart doesn't count toward the redelivery bound (it isn't the message's fault).
        self.assertEqual(kit.rows("SELECT redelivery, state FROM wakes ORDER BY id"), [(0, "consumed")] * 6)

    async def test_a_session_whose_process_survived_recovery_is_not_re_admitted(self) -> None:
        kit = self.kit
        steps = [*claude.initialize(), claude.user_message(), claude.init(SID), *claude.text_turn(SID, "ok"),
                 claude.idle(SID)]
        survivor, other = await self.crashed(2, steps=steps)
        kit.execute("INSERT INTO procs VALUES (999999, 1, ?, 1, 'claude', '2999-01-01T00:00:00Z')", (survivor,))
        with unittest.mock.patch("services.cowork_agent.storm.store.recovery.reap_orphan",
                                 unittest.mock.AsyncMock(return_value=False)):
            engine = await kit.boot()
        await kit.recorder.seen("turn.finished", session_id=other)
        await asyncio.sleep(0.2)
        self.assertEqual(kit.recorder.of("turn.started", survivor), [])
        self.assertEqual((await engine.status())["sessions"]["held_back"], [survivor])
        self.assertEqual(kit.rows("SELECT state FROM wakes WHERE session_id = ?", (survivor,)), [("queued",)])
        # The registry keeps the survivor's row for the next boot; this test's process never existed.
        await engine.store.write(lambda tx: tx.execute("DELETE FROM procs WHERE pid = 999999"))


class AdmissionTests(EngineTestCase):
    async def held(self, engine, sid: str, event) -> dict:
        """A session a gate holds back: its view isn't busy (nothing runs it)
        and says what it waits for, as its ``queued`` event does."""
        view = await engine.get_session(sid)
        self.assertEqual((view["state"], view["busy"]), ("queued", False))
        self.assertEqual(event.data["waiting"], view["waiting"])
        listed = {s["id"]: s for s in await engine.list_sessions()}
        self.assertEqual((listed[sid]["busy"], listed[sid]["waiting"]), (False, view["waiting"]))
        return view["waiting"]

    def limited(self, *rate: dict) -> list[dict]:
        return self.started(*rate, *claude.text_turn(SID, "ok"), claude.idle(SID))

    async def test_a_closed_pool_admits_nothing_new_until_its_reset(self) -> None:
        kit = self.kit
        resets = kit.clock.time() + 1.0
        kit.scenario(self.limited(claude.rate_limit("rejected", resets_at=resets)))
        engine = await kit.boot()
        first, second = await kit.session(), await kit.session()
        await engine.deliver(first, message(1))
        await kit.recorder.seen("pool", state="closed")
        await kit.recorder.seen("turn.finished", session_id=first)    # a running turn always finishes
        await engine.deliver(second, message(2))
        waiting = await kit.recorder.seen("session", session_id=second, status="queued")
        self.assertTrue(waiting.data["reason"].startswith("pool closed until"))
        said = await self.held(engine, second, waiting)
        self.assertEqual(said, {"for": "limit", "until": waiting.data["reason"].removeprefix("pool closed until "),
                                "pool": pool_id(AGENT, None), "why": "usage limit reached"})
        await asyncio.sleep(1.1)                                       # the runtime's own guard is real time
        kit.clock.advance(2)
        await kit.recorder.seen("pool", state="open")
        await kit.recorder.seen("turn.finished", session_id=second)
        view = await engine.get_session(second)
        self.assertNotEqual(view["state"], "queued")
        self.assertIsNone(view["waiting"])                              # the wait ended with it

    async def test_a_warn_pool_holds_later_work_until_it_ages_into_next(self) -> None:
        kit = self.kit
        kit.scenario(self.limited(claude.rate_limit("allowed_warning")))
        engine = await kit.boot()
        first, later, urgent = await kit.session(), await kit.session(), await kit.session()
        await engine.deliver(first, message(1))
        await kit.recorder.seen("pool", state="warn")
        await kit.recorder.seen("turn.finished", session_id=first)
        kit.pace()
        await engine.deliver(later, Wake(id="sched:job:1", text="nightly", priority="later", reason="schedule"))
        await engine.deliver(urgent, message(3))
        await kit.recorder.seen("turn.finished", session_id=urgent)
        self.assertEqual(kit.recorder.of("turn.started", later), [])
        held = await kit.recorder.seen("session", session_id=later, status="queued")
        self.assertEqual(held.data["reason"], "pool warn")
        self.assertEqual(await self.held(engine, later, held),
                         {"for": "near_limit", "until": None, "pool": pool_id(AGENT, None),
                          "why": "near the usage limit: later work waits"})
        await kit.until(lambda: "aging:" + later in engine._timers)
        kit.clock.advance(600)
        await kit.recorder.seen("turn.finished", session_id=later)

    async def test_a_job_run_starts_in_a_warn_pool_as_a_thread_would(self) -> None:
        """The 11-27 16:51 replay: a scheduled run in a pool the vendor warned
        about (claude's weekly pace warning at 27 % used) starts at once; it
        isn't held as ``later`` work."""
        kit = self.kit
        kit.scenario(self.limited(claude.rate_limit("allowed_warning")))
        engine = await kit.boot()
        first, run = await kit.session(), await kit.session()
        await engine.deliver(first, message(1))
        await kit.recorder.seen("pool", state="warn")
        await kit.recorder.seen("turn.finished", session_id=first)
        kit.pace()
        await engine.deliver(run, Wake(id="sched:job:1", text="nightly", priority=JOB_PRIORITY, reason="schedule"))
        await kit.recorder.seen("turn.finished", session_id=run)
        self.assertEqual([e for e in kit.recorder.of("session", run) if e.data.get("status") == "queued"], [])

    async def test_a_job_run_waits_for_a_vendor_limit_like_a_thread(self) -> None:
        kit = self.kit
        resets = kit.clock.time() + 1.0
        kit.scenario(self.limited(claude.rate_limit("rejected", resets_at=resets)))
        engine = await kit.boot()
        first, run = await kit.session(), await kit.session()
        await engine.deliver(first, message(1))
        await kit.recorder.seen("pool", state="closed")
        await kit.recorder.seen("turn.finished", session_id=first)
        await engine.deliver(run, Wake(id="sched:job:1", text="nightly", priority=JOB_PRIORITY, reason="schedule"))
        waiting = await kit.recorder.seen("session", session_id=run, status="queued")
        self.assertEqual((await self.held(engine, run, waiting))["for"], "limit")
        await asyncio.sleep(1.1)                                       # the runtime's own guard is real time
        kit.clock.advance(2)
        await kit.recorder.seen("pool", state="open")
        await kit.recorder.seen("turn.finished", session_id=run)

    async def test_news_held_in_warn_follows_the_persons_message_as_background(self) -> None:
        """The 11-26 17:59:17 replay: a thread's result waits as ``later`` in a
        warn pool, then the person writes. Their message starts the turn and
        the result follows it, marked as background."""
        kit = self.kit
        kit.scenario(self.limited(claude.rate_limit("allowed_warning")))
        engine = await kit.boot()
        first, coordinator = await kit.session(), await kit.session()
        await engine.deliver(first, message(1))
        await kit.recorder.seen("pool", state="warn")
        await kit.recorder.seen("turn.finished", session_id=first)
        kit.pace()
        await engine.deliver(coordinator, Wake(id="result:r1", text="<relay>done</relay>", priority="later",
                                               reason="delegation-result", background=True))
        await kit.recorder.seen("session", session_id=coordinator, status="queued")
        await engine.deliver(coordinator, message(2, "what next?"))
        finished = await kit.recorder.seen("turn.finished", session_id=coordinator)
        self.assertEqual(finished.data["wakes"], ["result:r1", "msg:cmsg_2"])
        (run,) = kit.runs()[1:]
        (user,) = [line for line in run["stdin"] if line.get("type") == "user"]
        self.assertEqual(user["message"]["content"][0]["text"],
                         f"what next?\n\n{BACKGROUND}\n\n[background 1 of 1: delegation-result]\n<relay>done</relay>")

    async def test_paid_usage_in_use_holds_new_turns_and_asks_nothing_under_never(self) -> None:
        """claude says a call went on paid usage (``isUsingOverage``): with no
        paid intent (never), the pool is held, the turn that ran on it is
        halted, nothing new starts, and nobody is asked to continue."""
        kit = self.kit
        desk = Desk(loop=asyncio.get_running_loop())
        kit.scenario(self.limited(claude.rate_limit("allowed", overage=True)))
        engine = await kit.boot(desk=desk)
        first, second = await kit.session(), await kit.session()
        await engine.deliver(first, message(1))
        held = await kit.recorder.seen("pool", state="paid")
        self.assertEqual(held.data["reason"], "paid_in_use")
        await kit.recorder.seen("session.halted", session_id=first)
        kit.pace()
        await engine.deliver(second, message(2))
        waiting = await kit.recorder.seen("session", session_id=second, status="queued")
        self.assertEqual(waiting.data["reason"], "pool paid: held while paid usage is in use")
        self.assertEqual(await self.held(engine, second, waiting),
                         {"for": "paid", "until": None, "pool": pool_id(AGENT, None),
                          "why": "held while paid usage is in use"})
        self.assertEqual(desk.opened, [])
        self.assertEqual((await engine.get_session(first))["pool"], pool_id(AGENT, None))   # this fake has no account

class InputWhileRunningTests(EngineTestCase):
    async def test_send_now_with_live_sub_agents_asks_to_confirm_then_interrupts(self) -> None:
        kit = self.kit
        kit.scenario(self.started(claude.task_started(SID, "task-1"), *claude.host_control("interrupt"),
                                  claude.result(SID, "", subtype="error_during_execution",
                                                terminal_reason="aborted_tools"),
                                  *claude.task_killed(SID, "task-1"), claude.idle(SID),
                                  claude.user_message(), *claude.text_turn(SID, "now then", message_id="m2"),
                                  claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        await kit.recorder.seen("run.started", session_id=sid)
        with self.assertRaises(WouldStopRuns) as caught:
            await engine.deliver(sid, message(2, "urgent", delivery="now"))
        self.assertEqual((caught.exception.status, caught.exception.count), (409, 1))
        self.assertTrue(await engine.deliver(sid, message(2, "urgent", delivery="now"), confirm_stop_runs=1))
        second = await kit.recorder.seen("turn.finished", session_id=sid, count=2)
        first = kit.recorder.of("turn.finished", sid)[0]
        self.assertEqual((first.data["status"], first.data["wakes"]), ("interrupted", ["msg:cmsg_1"]))
        self.assertEqual(second.data["wakes"], ["msg:cmsg_2"])
        self.assertEqual(kit.recorder.of("turn.stopped"), [])         # not a Stop

    async def test_send_now_counts_only_the_background_runs_not_the_turns_own_shell(self) -> None:
        # claude reports the turn's foreground Bash as a task too (2.1.306, the B4 live run): it ends with
        # the turn, so only the background sub-agent is the person's to confirm, and the count holds still.
        kit = self.kit
        kit.scenario(self.started(claude.task_started(SID, "task-1"),
                                  claude.task_started(SID, "bash-1", tool_use_id="toolu_bash",
                                                      task_type="local_bash", background=False),
                                  *claude.host_control("interrupt"),
                                  claude.result(SID, "", subtype="error_during_execution",
                                                terminal_reason="aborted_tools"),
                                  *claude.task_killed(SID, "bash-1"), *claude.task_killed(SID, "task-1"),
                                  claude.idle(SID), claude.user_message(),
                                  *claude.text_turn(SID, "now then", message_id="m2"), claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        await kit.recorder.seen("run.started", session_id=sid, count=2)
        with self.assertRaises(WouldStopRuns) as caught:
            await engine.deliver(sid, message(2, "urgent", delivery="now"), confirm_stop_runs=2)
        self.assertEqual(caught.exception.count, 1)
        self.assertIn("1 background task(s) (sub-agents or shells)", caught.exception.message)
        self.assertTrue(await engine.deliver(sid, message(2, "urgent", delivery="now"), confirm_stop_runs=1))
        second = await kit.recorder.seen("turn.finished", session_id=sid, count=2)
        self.assertEqual(second.data["wakes"], ["msg:cmsg_2"])

    async def now_count(self, *runs: dict, kills: tuple[str, ...], stored: int) -> int:
        """The count a "send now" must confirm while ``runs`` work (``stored``
        of them are the person's), confirmed then: the turn is interrupted."""
        kit = self.kit
        kit.scenario(self.started(*runs, *claude.host_control("interrupt"),
                                  claude.result(SID, "", subtype="error_during_execution",
                                                terminal_reason="aborted_tools"),
                                  *[e for run in kills for e in claude.task_killed(SID, run)], claude.idle(SID),
                                  claude.user_message(), *claude.text_turn(SID, "now then", message_id="m2"),
                                  claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        await kit.recorder.seen("run.started", session_id=sid, count=stored)
        with self.assertRaises(WouldStopRuns) as caught:
            await engine.deliver(sid, message(2, "urgent", delivery="now"))
        count = caught.exception.count
        self.assertTrue(await engine.deliver(sid, message(2, "urgent", delivery="now"), confirm_stop_runs=count))
        second = await kit.recorder.seen("turn.finished", session_id=sid, count=2)
        self.assertEqual(second.data["wakes"], ["msg:cmsg_2"])
        return count

    async def test_send_now_counts_a_background_sub_agents_own_shell(self) -> None:
        # The second go/no-go review: claude reports a sub-agent's own Bash as not backgrounded (it is the
        # sub-agent's foreground), so it was taken for the turn's own, though the interrupt stops it with its
        # sub-agent and the person sees it under it.
        self.assertEqual(await self.now_count(
            claude.task_started(SID, "task-1"),
            claude.task_started(SID, "bash-1", tool_use_id="toolu_bash", task_type="local_bash", background=False,
                                parent_task_id="task-1"), kills=("bash-1", "task-1"), stored=2), 2)

    async def test_send_now_leaves_internal_runs_out_of_its_count(self) -> None:
        # The second go/no-go review: claude's internal runs (dream, ambient) were counted, though the person
        # never sees them, so the count asked to confirm more than the person could find.
        self.assertEqual(await self.now_count(
            claude.task_started(SID, "dream-1", tool_use_id="toolu_dream", task_type="dream"),
            claude.task_started(SID, "task-1"), kills=("task-1", "dream-1"), stored=1), 1)

    async def test_a_foreground_shell_moved_to_the_background_counts(self) -> None:
        # claude 2.1.306 moves a foreground Bash to the background at its 120 s timeout (the B4 live run,
        # s5f): from then on the turn's interrupt stops it, so "now" must confirm it (review 23, item 1).
        kit = self.kit
        kit.scenario(self.started(claude.task_started(SID, "bash-1", tool_use_id="toolu_bash",
                                                      task_type="local_bash", background=False),
                                  *[claude.system(SID, "task_updated", task_id="bash-1",
                                                  patch={"is_backgrounded": True})] * 2,       # said twice
                                  claude.system(SID, "background_tasks_changed",
                                                tasks=[{"task_id": "bash-1", "task_type": "local_bash"}]),
                                  *claude.host_control("interrupt"),
                                  claude.result(SID, "", subtype="error_during_execution",
                                                terminal_reason="aborted_tools"),
                                  *claude.task_killed(SID, "bash-1"), claude.idle(SID), claude.user_message(),
                                  *claude.text_turn(SID, "now then", message_id="m2"), claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        # The CLI's list comes after the patch, on the same pump: once it is heard, the patch was read.
        await kit.recorder.wait(lambda: any(isinstance(e, c.RunSnapshot) for e in kit.recorder.ephemerals))
        with self.assertRaises(WouldStopRuns) as caught:
            await engine.deliver(sid, message(2, "urgent", delivery="now"))
        self.assertEqual(caught.exception.count, 1)
        # The store's runs (what the UI lists) say so too, once, with the event the stream carries.
        self.assertEqual(kit.rows("SELECT background FROM runs WHERE native_run_id = 'bash-1'"), [(1,)])
        moved = [e for e in kit.recorder.of("run.state", sid) if e.data.get("background")]
        self.assertEqual([(e.run_id, e.data["state"]) for e in moved], [("bash-1", "running")])
        self.assertTrue(await engine.deliver(sid, message(2, "urgent", delivery="now"), confirm_stop_runs=1))
        second = await kit.recorder.seen("turn.finished", session_id=sid, count=2)
        self.assertEqual(second.data["wakes"], ["msg:cmsg_2"])

    async def test_a_send_now_checked_before_its_turn_started_never_stops_unconfirmed_runs(self) -> None:
        # The B4 live run: two "now"s 5 ms apart while only a background sub-agent ran. The first started
        # its own turn; the second's check ran before that turn was known, so it needed no confirmation,
        # and its interrupt then stopped the sub-agent. Made deterministic: the second's write waits until
        # the first's turn has started, after its check passed.
        kit = self.kit
        kit.scenario(self.started(claude.task_started(SID, "task-1"), *claude.text_turn(SID, "launched"),
                                  claude.idle(SID),
                                  claude.user_message(), claude.user_message(),      # the first, then the second
                                  *claude.text_turn(SID, "both", message_id="m2"), claude.idle(SID),
                                  claude.system(SID, "task_notification", task_id="task-1", status="completed",
                                                summary="done")))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        await kit.recorder.seen("turn.finished", session_id=sid)
        await kit.until(lambda: engine._live[sid].facts.input is None)     # only the sub-agent runs now
        checked, write = asyncio.Event(), engine.write

        async def write_once_the_turn_started(fn):
            if asyncio.current_task() is second:
                checked.set()                       # its check passed: no turn ran
                await kit.recorder.seen("turn.started", session_id=sid, count=2)
            return await write(fn)
        with unittest.mock.patch.object(engine, "write", write_once_the_turn_started):
            second = asyncio.create_task(engine.deliver(sid, message(3, "second", delivery="now")))
            await checked.wait()
            await engine.deliver(sid, message(2, "first", delivery="now"))
            self.assertTrue(await second)
        finished = await kit.recorder.seen("turn.finished", session_id=sid, count=2)
        self.assertEqual((finished.data["status"], finished.data["wakes"]), ("finished", ["msg:cmsg_2", "msg:cmsg_3"]))
        ended = await kit.recorder.seen("run.finished", session_id=sid)
        self.assertEqual(ended.data["state"], "finished")                  # the sub-agent was never stopped
        self.assertEqual(kit.rows("SELECT json_extract(meta, '$.delivery') FROM wakes WHERE id = 'msg:cmsg_3'"),
                         [("add",)])                                       # added to the turn instead

    async def test_a_send_now_confirmed_for_fewer_runs_than_now_run_joins_the_turn(self) -> None:
        # Confirmed for 1 background run, 2 by the time it would interrupt (review 23, nit 5): the
        # confirmation doesn't cover the new one, so nothing is stopped. The stale wake is queued as
        # it would be had another run started between the 409's confirmation and the interrupt.
        kit = self.kit
        kit.scenario(self.started(claude.task_started(SID, "task-1"),
                                  claude.task_started(SID, "task-2", tool_use_id="toolu_task2"),
                                  claude.user_message(), *claude.text_turn(SID, "both"), claude.idle(SID),
                                  *(claude.system(SID, "task_notification", task_id=t, status="completed",
                                                  summary="done") for t in ("task-1", "task-2"))))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        await kit.recorder.seen("run.started", session_id=sid, count=2)
        await engine.write(lambda w: w.wake(sid, message(2, "urgent", delivery="now", confirmed_runs=1)))
        finished = await kit.recorder.seen("turn.finished", session_id=sid)
        self.assertEqual((finished.data["status"], finished.data["wakes"]), ("finished", ["msg:cmsg_1", "msg:cmsg_2"]))
        # Said on the stream (UI gap #13): the "now" joined the turn, and how many runs it would have stopped.
        said = await kit.recorder.seen("session", session_id=sid, reason="now_became_add")
        self.assertEqual((said.data["status"], said.data["wakes"], said.data["runs"]), ("running", ["msg:cmsg_2"], 2))
        self.assertLess(said.seq, finished.seq)
        await kit.recorder.seen("run.finished", session_id=sid, count=2)
        self.assertEqual({e.data["state"] for e in kit.recorder.of("run.finished", sid)}, {"finished"})
        self.assertEqual(kit.rows("SELECT json_extract(meta, '$.delivery') FROM wakes WHERE id = 'msg:cmsg_2'"),
                         [("add",)])


class ReconnectTests(EngineTestCase):
    async def test_a_new_login_recycles_the_pool_at_the_turn_boundary(self) -> None:
        kit = self.kit
        creds = kit.home / ".claude" / ".credentials.json"
        creds.write_text(json.dumps({"claudeAiOauth": {"refreshToken": "old"}}))
        kit.scenario(self.started({"sleep": 0.5}, *claude.text_turn(SID, "ok"), claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        await kit.recorder.seen("turn.started", session_id=sid)
        creds.write_text(json.dumps({"claudeAiOauth": {"refreshToken": "new"}}))   # the person reconnected
        recycled = await kit.recorder.seen("session", session_id=sid, status="cold", count=2)
        self.assertEqual(recycled.data["reason"], "recycle")
        self.assertEqual(kit.recorder.of("turn.finished", sid)[0].data["status"], "finished")   # it finished first
        self.assertEqual(kit.rows("SELECT recycle_pending FROM sessions"), [(1,)])
        kit.pace()
        await engine.deliver(sid, message(2))
        await kit.recorder.seen("turn.finished", session_id=sid, count=2)
        self.assertEqual(kit.rows("SELECT recycle_pending FROM sessions"), [(0,)])
        self.assertIn("--resume", kit.runs()[1]["argv"])


#: The row today's /api/chat claude turn wrote (``write_preliminary_entry`` at
#: 6febccd, removed with that path in PR 19): observation reads these keys.
TODAYS_ROW_KEYS = {"sessionId", "nativeSessionId", "directory", "backend", "updatedAt", "usage"}
TODAYS_USAGE_KEYS = {"input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"}


class ObservationTests(EngineTestCase):
    async def test_an_engine_session_writes_todays_session_index_row(self) -> None:
        from services.cowork_agent.engine import sessions_io
        kit = self.kit
        kit.scenario(self.started(*claude.text_turn(SID, "ok"), claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        await kit.recorder.seen("turn.finished", session_id=sid)
        await kit.until(lambda: any(r.get("usage", {}).get("input_tokens") for r in
                                    sessions_io.read_session_index("demo").values()))
        (key, row), = sessions_io.read_session_index("demo").items()
        self.assertEqual(set(row), TODAYS_ROW_KEYS)
        self.assertEqual(set(row["usage"]), TODAYS_USAGE_KEYS)
        native = (await engine.get_session(sid))["native_id"]
        self.assertEqual((row["sessionId"], row["nativeSessionId"], row["backend"], row["directory"]),
                         (native, native, AGENT, str(kit.work)))
        self.assertEqual((row["usage"]["input_tokens"], row["usage"]["output_tokens"]), (10, 5))
        self.assertEqual(key.split(":")[1], "demo")                    # the key's project segment, as today's


def _grok(**kw) -> c.ModelInfo:
    return c.ModelInfo(effort_options=c.EffortOption.plain(*kw.pop("effs")), **kw)


#: Grok 4.7 takes xhigh, grok-4.5 doesn't (Review focus 3); "g-low" is an old id of "g" at low (Review focus 2).
SWITCH_MODELS = [_grok(id="grok-4.7", effs=("low", "high", "xhigh"), default_effort="high"),
                 _grok(id="grok-4.5", effs=("low", "high"), default_effort="high"),
                 _grok(id="g", effs=("low", "high"), aliases={"g-low": "low"}),
                 _grok(id="unread", effs=())]                 # takes effort, its CLI didn't say which


class ModelSwitchTests(EngineTestCase):
    async def boot(self):
        engine = await self.kit.boot()
        runtime = engine._runtimes(AGENT)

        async def models():
            return list(SWITCH_MODELS)
        runtime.models = models
        return engine

    async def test_model_switch_resets_carried_effort_and_says_so(self) -> None:
        engine = await self.boot()
        sid = await self.kit.session(model="grok-4.7", effort="xhigh")
        view = await engine.update(sid, model="grok-4.5")
        self.assertEqual((view["model"], view["effort"]), ("grok-4.5", "high"))
        self.assertEqual(view["effort_label"], "high")                     # the CLI's word (here, as listed)
        self.assertEqual({k: view["effort_reset"][k] for k in ("from", "to")}, {"from": "xhigh", "to": "high"})
        self.assertIn("grok-4.5", view["effort_reset"]["why"])
        self.assertTrue(view["effort_reset"]["applied"])
        self.assertEqual(self.kit.recorder.of("step.notice", sid), [])   # the thread paths say it, as a message
        # A carried effort the new model lists is kept, and nothing is said.
        again = await engine.update(sid, model="grok-4.7")
        self.assertEqual((again["model"], again["effort"], "effort_reset" in again), ("grok-4.7", "high", False))

    async def test_model_switch_refuses_explicit_unlisted_effort(self) -> None:
        engine = await self.boot()
        sid = await self.kit.session(model="grok-4.7", effort="xhigh")
        with self.assertRaises(SessionRefused) as caught:
            await engine.update(sid, model="grok-4.5", effort="xhigh")
        self.assertEqual(caught.exception.code, "unsupported_effort")
        self.assertIn("low, high", caught.exception.message)
        view = await engine.get_session(sid)
        self.assertEqual((view["model"], view["effort"]), ("grok-4.7", "xhigh"))

    async def test_a_refused_reset_is_kept_and_respawns_never_update_refused(self) -> None:
        kit = self.kit
        kit.scenario(self.started(*claude.text_turn(SID, "ok"), claude.idle(SID), {"sleep": 5}))
        engine = await self.boot()
        sid = await kit.session(model="grok-4.7", effort="xhigh")
        await engine.deliver(sid, message(1))
        await kit.recorder.seen("session", session_id=sid, status="warm", count=2)
        live = engine._live[sid]

        async def update(**now):
            return c.SupportReport(items=(
                c.SupportItem(feature="update.model", support="native", mechanism="m", enforced_by="cli"),
                c.SupportItem(feature="update.effort", support="refused", mechanism="m", enforced_by="none",
                              note="a sub-agent runs")))
        live.update = update
        view = await engine.update(sid, model="grok-4.5")             # no update_refused: effort wasn't sent
        # Kept as reset, never the old unlisted effort: the process is released and the next turn starts on it.
        self.assertEqual((view["model"], view["effort"]), ("grok-4.5", "high"))
        self.assertEqual((view["effort_reset"]["to"], view["effort_reset"]["applied"]), ("high", True))
        self.assertTrue(live.respawn or live.ended)

    async def test_an_unread_models_effort_passes_for_the_cli_to_judge(self) -> None:
        engine = await self.boot()
        sid = await self.kit.session(model="unread")
        self.assertEqual((await engine.update(sid, effort="ultra"))["effort"], "ultra")
        with self.assertRaises(SessionRefused) as caught:
            await engine.update(sid, effort="Not An Id")
        self.assertEqual(caught.exception.code, "unsupported_effort")

    async def test_resumed_alias_effort_change(self) -> None:
        engine = await self.boot()
        sid = await self.kit.session(model="g-low")
        view = await engine.update(sid, effort="high")             # checked against g, the alias's model
        self.assertEqual(view["effort"], "high")
        with self.assertRaises(SessionRefused) as caught:
            await engine.update(sid, effort="xhigh")
        self.assertEqual(caught.exception.code, "unsupported_effort")


if __name__ == "__main__":
    unittest.main()
