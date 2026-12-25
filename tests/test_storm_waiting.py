"""A session a gate holds back (a usage limit, the paid gate, near a limit,
the founder) is ``queued`` with no process: it isn't busy, and its view, its
``session`` event and its thread say what it waits for and until when. A
retired session never waits: nothing admits it again, and a wait for memory
an older build stored is no wait."""

from __future__ import annotations

import unittest
from unittest import mock

from services.advisory import Paid
from services.cowork_agent.storm import engine as storm_engine
from services.cowork_agent.storm.chats import rows, thread_status
from services.cowork_agent.storm.engine import Wake, admission, records
from services.cowork_agent.storm.engine.admission import Pool, Wait
from tests.fakes import claude
from tests.storm_comms_kit import CHOICE, CommsTestCase
from tests.storm_engine_kit import SID, Kit, message

RESET = "2099-01-01T05:00:00Z"
LIMIT = Wait("limit", RESET, "claude:acct", "usage limit reached", f"pool closed until {RESET}")


class WaitValueTests(unittest.TestCase):
    def test_each_pool_hold_is_a_wait_with_its_until_and_its_old_sentence(self) -> None:
        cases = [
            (Pool("p", "closed", RESET, admission.LIMIT),
             ("limit", RESET, "usage limit reached", f"pool closed until {RESET}")),
            (Pool("p", "paid", RESET, admission.PAID_THRESHOLD_REACHED),
             ("paid", RESET, "held at the paid-usage threshold",
              f"pool paid until {RESET}: held at the paid-usage threshold")),
            (Pool("p", "paid", None, admission.PAID_UNKNOWN),
             ("paid", None, admission.SAYS[admission.PAID_UNKNOWN], f"pool paid: {admission.SAYS[admission.PAID_UNKNOWN]}")),
            (Pool("p", "warn", RESET, admission.WARNING),
             ("near_limit", RESET, "near the usage limit: later work waits", f"pool warn until {RESET}")),
            (Pool("p", "warn", None, admission.OVERLOADED),
             ("near_limit", None, "the service is overloaded: later work waits", "pool warn")),
        ]
        for pool, (kind, until, why, reason) in cases:
            with self.subTest(pool=pool.reason):
                wait = pool.wait()
                self.assertEqual((wait.kind, wait.until, wait.pool, wait.why, wait.reason), (kind, until, "p", why, reason))
                self.assertEqual(wait.as_dict(), {"for": kind, "until": until, "pool": "p", "why": why})

    def test_a_queued_event_reads_back_as_its_wait_and_an_older_builds_sentence_too(self) -> None:
        self.assertEqual(Wait.from_event({"status": "queued", "reason": LIMIT.reason, "waiting": LIMIT.as_dict()}),
                         LIMIT)
        legacy = {
            f"pool closed until {RESET}": ("limit", RESET, "usage limit reached"),
            f"pool paid until {RESET}: held while paid usage is in use": ("paid", RESET,
                                                                          "held while paid usage is in use"),
            "pool warn": ("near_limit", None, "pool warn"),
            "paused by the founder (chat c1)": ("founder", None, "paused by the founder (chat c1)"),
        }
        for reason, (kind, until, why) in legacy.items():
            with self.subTest(reason=reason):
                wait = Wait.from_event({"status": "queued", "reason": reason})
                self.assertEqual((wait.kind, wait.until, wait.why, wait.reason), (kind, until, why, reason))
        self.assertIsNone(Wait.from_event({"status": "queued"}))

    def test_an_older_builds_memory_wait_reads_back_as_no_wait(self) -> None:
        said = {"for": "memory", "until": None, "pool": None, "why": "waiting for memory to free up"}
        self.assertIsNone(Wait.from_event({"status": "queued", "reason": "waiting for memory", "waiting": said}))
        self.assertIsNone(Wait.from_event({"status": "queued", "reason": "waiting for memory"}))

    def test_the_paid_gate_still_holds_as_before(self) -> None:
        """``Pool.wait`` replaced ``Pool.why``; the gate itself is unchanged."""
        seen = admission.Seen(RESET, 1.0, None, "test", None)
        pool = admission.standing("p", {"weekly": seen}, Paid(),
                                  mode="never", answers={}, now_s=0.0)
        self.assertEqual((pool.state, pool.wait().kind, pool.wait().until), ("paid", "paid", RESET))


class EngineWaitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.kit = Kit()
        self.kit.scenario([])
        self.kit.limit_reached = True  # no process starts: every session waits on it

    async def asyncTearDown(self) -> None:
        await self.kit.close()

    def status(self, sid: str) -> str:
        return self.kit.rows("SELECT status FROM sessions WHERE id = ?", (sid,))[0][0]

    async def queued(self, engine, sid: str) -> Wait:
        await engine.deliver(sid, message(1))
        await self.kit.recorder.seen("session", session_id=sid, status="queued")
        await self.kit.until(lambda: sid in engine._queued)
        self.assertEqual(engine._queued[sid].kind, "limit")
        return engine._queued[sid]

    async def test_the_view_reads_the_wait_from_its_event_once_the_engine_has_forgotten_it(self) -> None:
        engine = await self.kit.boot()
        sid = await self.kit.session()
        wait = await self.queued(engine, sid)
        self.assertEqual((await engine.get_session(sid))["waiting"], wait.as_dict())
        engine._queued.clear()                                     # as after a restart
        view = await engine.get_session(sid)
        self.assertEqual((view["state"], view["busy"], view["waiting"]), ("queued", False, wait.as_dict()))
        # A queued event an older build wrote has only its sentence: it reads back as the wait it said.
        await engine.write(lambda w: records.set_status(w, records.Ids(sid), "queued", 0, {"reason": LIMIT.reason}))
        engine._queued.clear()
        view = (await engine.get_sessions([sid]))[sid]
        self.assertEqual(view["waiting"], {"for": "limit", "until": RESET, "pool": None, "why": "usage limit reached"})
        (listed,) = [s for s in await engine.list_sessions() if s["id"] == sid]
        self.assertEqual(listed["waiting"], view["waiting"])

    async def test_a_later_status_ends_the_wait(self) -> None:
        engine = await self.kit.boot()
        sid = await self.kit.session()
        await self.queued(engine, sid)
        await engine.write(lambda w: records.set_status(w, records.Ids(sid), "cold", 0, {"reason": "test"}))
        await self.kit.until(lambda: sid not in engine._queued)
        view = await engine.get_session(sid)
        self.assertEqual((view["state"], view["busy"], view["waiting"]), ("cold", False, None))

    async def test_a_retired_session_is_never_made_to_wait(self) -> None:
        """A wait the admission pass decided before the session was retired
        doesn't land after it: nothing would ever admit it again."""
        engine = await self.kit.boot()
        sid = await self.kit.session()
        await self.queued(engine, sid)
        await engine.write(lambda w: records.set_status(w, records.Ids(sid), "cold", 0, {"reason": "test"}))
        await engine.write(lambda w: w.execute("UPDATE sessions SET retired_at = ? WHERE id = ?", (w.now, sid)))
        await self.kit.until(lambda: sid not in engine._queued)
        await engine._wait(sid, LIMIT)
        self.assertEqual(self.status(sid), "cold")
        self.assertNotIn(sid, engine._queued)

    async def test_the_boot_ends_the_wait_of_a_retired_session_left_queued(self) -> None:
        """As two coordinators retired by an older build on 11-12: retired
        while ``queued``, their wakes long consumed, still busy since."""
        engine = await self.kit.boot()
        stuck, live = await self.kit.session(), await self.kit.session()
        await storm_engine.shutdown()
        self.kit.execute("UPDATE sessions SET status = 'queued', retired_at = '2026-11-12T14:25:19Z', "
                         "retired_reason = 'legacy' WHERE id = ?", (stuck,))
        engine = await self.kit.boot()
        self.assertEqual(self.status(stuck), "cold")
        ended = [e.data for e in self.kit.recorder.of("session", stuck)]
        self.assertEqual(ended[-1], {"status": "cold", "reason": "retired_wait_ended"})
        view = await engine.get_session(stuck)
        self.assertEqual((view["busy"], view["waiting"]), (False, None))
        self.assertEqual(self.status(live), "cold")                 # a live one is left as it is
        await storm_engine.shutdown()
        engine = await self.kit.boot()                              # the next boot finds nothing to end
        self.assertEqual(len(self.kit.recorder.of("session", stuck)), len(ended))

    async def test_the_boot_move_sends_the_retired_session_cold_and_its_successor_runs_its_wakes(self) -> None:
        engine = await self.kit.boot()
        old, new = await self.kit.session(), await self.kit.session()
        await storm_engine.shutdown()
        self.kit.execute("UPDATE sessions SET status = 'queued', retired_at = '2026-11-12T14:22:43Z' WHERE id = ?",
                         (old,))
        self.kit.execute("UPDATE sessions SET predecessor = ? WHERE id = ?", (old, new))
        self.kit.execute("INSERT INTO wakes (id, session_id, priority, reason, envelope, meta, state, created_at) "
                         "VALUES ('review:rv_1:1', ?, 'next', 'review', 'answer', '{\"origin\": \"system\"}', "
                         "'queued', '2026-11-12T14:22:00Z')", (old,))
        engine = await self.kit.boot()
        self.assertEqual(self.kit.rows("SELECT session_id, state FROM wakes"), [(new, "queued")])
        self.assertEqual(self.status(old), "cold")
        await self.kit.until(lambda: new in engine._queued)       # the successor waits for it instead
        self.assertEqual((await engine.get_session(new))["waiting"], engine._queued[new].as_dict())

    async def test_a_session_an_older_build_held_for_memory_is_admitted_at_boot(self) -> None:
        """The upgrade: a store from a build with the memory guard holds a
        session queued for memory, its wake waiting. Nothing holds it now:
        until the boot's admission it reads as waiting for nothing, then runs."""
        engine = await self.kit.boot()
        sid = await self.kit.session()
        await self.queued(engine, sid)
        said = {"reason": "waiting for memory",
                "waiting": {"for": "memory", "until": None, "pool": None, "why": "waiting for memory to free up"}}
        await engine.write(lambda w: records.set_status(w, records.Ids(sid), "queued", 0, said))
        await storm_engine.shutdown()
        self.kit.limit_reached = False
        self.kit.scenario([*claude.initialize(), claude.user_message(), claude.init(SID),
                           *claude.text_turn(SID, "ok"), claude.idle(SID)])
        engine = await self.kit.boot()
        self.assertIsNone((await engine.get_session(sid))["waiting"])
        await self.kit.recorder.seen("turn.finished", session_id=sid)
        self.assertEqual(self.kit.rows("SELECT state FROM wakes WHERE session_id = ?", (sid,)), [("consumed",)])


class ThreadWaitTests(CommsTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.kit.limit_reached = True  # every pool is at its limit: no session starts
        # The admission passes in flight: a test that rewrites the held session's
        # status must start once none runs or is due, or a late pass re-queues it.
        self.passes = 0
        real = storm_engine.Engine._admission_pass

        async def counted(engine) -> None:
            self.passes += 1
            try:
                await real(engine)
            finally:
                self.passes -= 1
        patcher = mock.patch.object(storm_engine.Engine, "_admission_pass", counted)
        patcher.start()
        self.addCleanup(patcher.stop)
        await self.boot()
        self.chat = await self.project("held")
        pc = await self.token(await self.coordinator(self.chat))
        self.root = await self.owner_message(self.chat, "Fix the login.")
        made = await self.call(pc, "create_task", message_id=self.root["id"], title="Login", instructions="x",
                               **CHOICE)
        self.sid = made["session_id"]
        self.engine = self.kit.engine
        await self.kit.until(lambda: self.sid in self.engine._queued)
        await self.kit.until(lambda: not self.passes and not self.engine._wakeup.is_set())

    async def status(self) -> dict:
        return await self.engine.store.read(lambda conn: thread_status.read(
            conn, rows.get_thread(conn, self.chat["id"], self.root["id"]), now=self.kit.clock.time()))

    async def thread(self) -> dict:
        return (await self.http.get(f"/api/chat/chats/{self.chat['id']}/threads/{self.root['id']}")).json()

    async def test_a_pool_held_thread_waits_for_its_reset_and_isnt_busy(self) -> None:
        found = await self.status()
        self.assertEqual((found["activity"], found["state"], found["wait_reason"], found["waiting_until"]),
                         ("waiting", "working", "usage limit reached", None))
        await self.engine._wait(self.sid, LIMIT)
        found = await self.status()
        self.assertEqual((found["activity"], found["state"], found["wait_reason"], found["waiting_until"]),
                         ("waiting", "working", "usage limit reached", RESET))
        # The queued event re-emits the thread's state keys to the stream.
        sent = await self.kit.recorder.seen("thread", wait_reason="usage limit reached", waiting_until=RESET)
        self.assertEqual((sent.data["activity"], sent.data["waiting_until"]), ("waiting", RESET))
        thread = await self.thread()
        self.assertEqual((thread["busy"], thread["session"]["busy"], thread["session"]["state"]),
                         (False, False, "queued"))
        self.assertEqual(thread["session"]["waiting"], LIMIT.as_dict())
        (listed,) = (await self.http.get("/api/chat/sessions", params={"thread": self.root["id"]})).json()["sessions"]
        self.assertEqual((listed["busy"], listed["waiting"]), (False, LIMIT.as_dict()))

    async def test_queued_input_with_no_gate_still_says_queued_input(self) -> None:
        await self.engine.write(lambda w: records.set_status(w, records.Ids(self.sid), "cold", 0, {"reason": "test"}))
        found = await self.status()
        self.assertEqual((found["activity"], found["wait_reason"], found["waiting_until"]),
                         ("waiting", "queued input", None))

    async def test_a_session_that_couldnt_open_says_why_not_queued_input(self) -> None:
        async def failed(retryable: bool, reason: str = "open_failed") -> dict:
            await self.engine.write(lambda w: records.set_status(w, records.Ids(self.sid), "cold", 0, {
                "reason": reason, "error": "the CLI ran no guard", "retryable": retryable}))
            return await self.status()
        for reason in ("open_failed", "start_failed"):      # refused, or given up after several tries
            found = await failed(False, reason)
            self.assertEqual((found["activity"], found["state"], found["wait_reason"]),
                             ("failed", "failed", "couldn't start: the CLI ran no guard"))
        found = await failed(True)
        self.assertEqual((found["activity"], found["state"], found["wait_reason"]),
                         ("waiting", "working", "starting again after: the CLI ran no guard"))

    async def test_a_removed_projects_queued_session_goes_cold(self) -> None:
        from services import project_management
        self.assertEqual(self.rows("SELECT status FROM sessions WHERE id = ?", (self.sid,)), [("queued",)])
        await project_management.remove_project("held", "held")
        self.assertEqual(self.rows("SELECT status FROM sessions WHERE id = ?", (self.sid,)), [("cold",)])
        view = await self.engine.get_session(self.sid)
        self.assertEqual((view["busy"], view["waiting"]), (False, None))
        retired = [e for e in self.kit.recorder.of("session", self.sid) if e.data.get("reason") == "retired"]
        self.assertEqual(retired[-1].data["status"], "cold")


if __name__ == "__main__":
    unittest.main()
