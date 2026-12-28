"""Redaction of what storm stores (design ch 16 §3; §0.76) and the raw
per-turn CLI logs (ch 08 §4; §0.106).

Every secret here is made up, and every store is a temp file: a value in the
secrets store, an auth variable a runtime names, each token shape and a
comms token must come out ``[redacted]`` in each kind of record storm keeps
(events, notices, errors, messages, hops, threads, review items, run titles
and summaries, the raw turn files, the logs), while ordinary text stays as
it was.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

import services.decision_models as dm
from services import project_management
from services.cowork_agent.adapters import contract as c
from services.cowork_agent.adapters.claude_code.runtime import session as claude_session
from services.cowork_agent.registry import agent_env
from services.cowork_agent.storm import redact
from services.cowork_agent.storm.chats import envelope as envelopes
from services.cowork_agent.storm.chats import router, rows
from services.cowork_agent.storm.comms import owner
from services.cowork_agent.storm.engine import raw_turns, records
from services.cowork_agent.storm.engine.model import SESSION_TOKEN_ENV, Wake
from services.cowork_agent.storm.engine.ports import Writes
from services.cowork_agent.storm.engine.raw_turns import RawTurnLog
from services.cowork_agent.storm.engine.records import Ids
from services.cowork_agent.storm.review import items
from services.cowork_agent.storm.review.items import ItemSpec
from services.cowork_agent.storm.review.queue import ReviewQueue
from services.cowork_agent.storm.runs import records as run_records
from services.cowork_agent.storm.store import MAX_REDELIVERIES, Store, hand_back
from services.storage.layout import turn_logs_dir
from services.timestamps import now_iso
from tests.fakes import claude
from tests.storm_comms_kit import CHOICE, CommsTestCase
from tests.storm_engine_kit import SID, Kit, message
from tests.storm_review_kit import ReviewTestCase
from tests.test_storm_chats_flows import PC, TH, FlowTestCase, done, next_input, start

R = redact.REDACTED
STORE_KEY, STORE_VALUE = "MADE_UP_STORE_KEY", "made-up-store-value-7f3a9c"
AUTH_NAME, AUTH_VALUE = "XO_TEST_MADE_UP_AUTH", "made-up-auth-value-51be02"
COMMS = "made-up-comms-token-" + "q" * 24
SHAPES = ("sk-ant-api03-" + "Ab1" * 10, "sk-proj-" + "Cd2" * 10, "ghp_" + "Ef3" * 12, "gho_" + "Ef4" * 12,
          "ghs_" + "Ef5" * 12, "github_pat_" + "Gh6_" * 8)
BEARER = "Bearer " + "Ij7." * 8
PLAIN = "plain words stay"


def leaky() -> str:
    """One text with every kind of secret, between ordinary words."""
    return " | ".join([PLAIN, STORE_VALUE, AUTH_VALUE, COMMS, *SHAPES, BEARER, "the end"])


CLEAN = " | ".join([PLAIN, *[R] * (3 + len(SHAPES)), f"Bearer {R}", "the end"])


class SecretsCase(unittest.TestCase):
    """A secrets store of the test's own, one watched auth variable and one
    live comms token; all put back afterwards."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store_file = self.root / "secrets.env"
        self.store_file.write_text(f"# made up\n{STORE_KEY}={STORE_VALUE}\nSHORT_SETTING=true\n")
        for patch in (mock.patch.object(agent_env, "ENV_FILE", self.store_file),
                      mock.patch.dict(os.environ, {AUTH_NAME: AUTH_VALUE, "QUIRQ_STATE_ROOT": str(self.root)})):
            patch.start()
            self.addCleanup(patch.stop)
        redact.watch_env([AUTH_NAME])
        self.addCleanup(redact.watch_env, ())
        redact.add_token(COMMS)
        self.addCleanup(redact.drop_token, COMMS)


class RedactTests(SecretsCase):
    def test_every_kind_of_secret_is_redacted_and_ordinary_text_is_not(self) -> None:
        self.assertEqual(redact.redact(leaky()), CLEAN)
        for text in (PLAIN, "true", "a task-" + "x" * 30, "Bearer token", "Bearer ${XO_COMMS_TOKEN}", "sk-short",
                     "see https://example.com/path?q=1", ""):
            with self.subTest(text=text):
                self.assertIs(redact.redact(text), text)

    def test_the_common_credential_shapes_go_and_what_says_what_they_were_stays(self) -> None:
        """go/no-go 2, S4: made-up values, each shaped like the real thing."""
        pem = "-----BEGIN RSA PRIVATE KEY-----\nTUFERS1VUC1LRVk=\n-----END RSA PRIVATE KEY-----"
        cases = {
            "AKIA" + "Q7" * 8: R,
            "ASIA" + "Z3" * 8: R,
            "aws_secret_access_key = " + "aB3/" * 10: f"aws_secret_access_key = {R}",
            '"AWS_SECRET_ACCESS_KEY": "' + "aB3+" * 10 + '"': f'"AWS_SECRET_ACCESS_KEY": "{R}"',
            "xoxb-" + "1234567890-" * 2 + "aBcD" * 5: R,
            "https://hooks.slack.com/services/T0000/B0000/" + "aBcD" * 6: f"https://hooks.slack.com/services/{R}",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJtYWRlLXVwIn0." + "c2ln" * 6: R,
            pem: f"-----BEGIN RSA PRIVATE KEY-----{R}",
            "git clone https://me:made-up-pw-77@example.com/x.git": f"git clone https://me:{R}@example.com/x.git",
            "AIza" + "Sy" + "aB3_" * 8 + "x": R,
            "Authorization: Basic bWFkZTp1cA==": f"Authorization: Basic {R}",
            "authorization: token " + "aB3" * 8: f"authorization: token {R}",
            "glpat-" + "aB3_" * 5: R,
            "hf_" + "aBcD" * 8: R,
            "sk-" + "aB3" * 16: R,
        }
        for text, clean in cases.items():
            with self.subTest(text=text):
                self.assertEqual(redact.redact(f"before {text} after"), f"before {clean} after")
        line = json.dumps({"text": pem, "header": '{"Authorization": "Basic bWFkZTp1cA=="}'})   # a raw turn line
        self.assertEqual(json.loads(redact.redact(line)), {"text": f"-----BEGIN RSA PRIVATE KEY-----{R}",
                                                           "header": f'{{"Authorization": "Basic {R}"}}'})

    def test_ordinary_text_that_looks_a_little_like_a_key_stays(self) -> None:
        for text in ("sk-learn and sk-image packages: sk-learn-contrib-imbalanced-learn", "sk-learn-0-24-2-release",
                     "https://example.com:8080/a@b", "mail me@example.com", "ssh://git@github.com/x/y.git",
                     "Basic configuration-management-overview", "the authorization header is set",
                     "AKIA is how an AWS key id starts", "hf_hub_download", "xoxo-and-hugs-to-everyone",
                     "BEGIN PRIVATE KEY, without its dashes", "a JWT is header.payload.signature",
                     "github.com/hooks/slack-notifications", "aws_secret_access_key = ${AWS_SECRET}"):
            with self.subTest(text=text):
                self.assertIs(redact.redact(text), text)

    def test_a_short_store_value_is_not_matched(self) -> None:
        self.assertEqual(redact.redact("it is true"), "it is true")     # SHORT_SETTING=true

    def test_a_value_is_matched_as_json_writes_it_too(self) -> None:
        tricky = 'made-up"quoted\\value-123'
        self.store_file.write_text(f"QUOTED={tricky}\n")
        line = json.dumps({"text": f"x {tricky} y"})
        self.assertEqual(json.loads(redact.redact(line))["text"], f"x {R} y")

    def test_the_longer_of_two_overlapping_secrets_goes_whole(self) -> None:
        self.store_file.write_text(f"A={STORE_VALUE}\nB={STORE_VALUE}-and-more\n")
        self.assertEqual(redact.redact(f"[{STORE_VALUE}-and-more]"), f"[{R}]")

    def test_a_value_added_to_the_store_mid_run_is_caught_on_the_next_call(self) -> None:
        later = "made-up-added-later-0042"
        self.assertEqual(redact.redact(later), later)
        self.store_file.write_text(f"{STORE_KEY}={STORE_VALUE}\nLATER={later}\n")
        self.assertEqual(redact.redact(later), R)
        os.environ[AUTH_NAME] = "made-up-new-auth-value-77"           # an auth variable that changed
        self.assertEqual(redact.redact("made-up-new-auth-value-77"), R)
        self.assertEqual(redact.redact(AUTH_VALUE), AUTH_VALUE)        # the old value is no longer a secret

    def test_the_store_is_read_once_per_change_not_once_per_call(self) -> None:
        with mock.patch.object(agent_env, "load_env_entries", wraps=agent_env.load_env_entries) as read:
            self.store_file.write_text(f"{STORE_KEY}={STORE_VALUE}\nOTHER=made-up-other-value-9\n")
            for _ in range(200):
                redact.redact(leaky())
                redact.redact_data({"a": [leaky(), {"b": leaky()}]})
            self.assertEqual(read.call_count, 1)
            self.store_file.write_text(f"{STORE_KEY}={STORE_VALUE}\n")
            redact.redact(leaky())
            self.assertEqual(read.call_count, 2)

    def test_a_dropped_token_is_no_longer_matched(self) -> None:
        redact.drop_token(COMMS)
        self.assertEqual(redact.redact(COMMS), COMMS)

    def test_data_keeps_its_shape_and_is_the_same_object_when_clean(self) -> None:
        clean = {"a": [1, "x", {"b": None}], "c": ("y",)}
        self.assertIs(redact.redact_data(clean), clean)
        dirty = {"a": [1, leaky(), {"b": None}], "c": (leaky(),), "keep": 2.5}
        self.assertEqual(redact.redact_data(dirty), {"a": [1, CLEAN, {"b": None}], "c": (CLEAN,), "keep": 2.5})
        self.assertIn(STORE_VALUE, dirty["a"][1])                        # the caller's value is not changed

    def test_an_unreadable_store_is_said_once_without_any_value(self) -> None:
        with mock.patch.object(agent_env, "ENV_FILE", self.root):           # a folder: reading it fails
            with self.assertLogs("services.cowork_agent.storm.redact", logging.WARNING) as logs:
                self.assertEqual(redact.redact(AUTH_VALUE), R)              # the rest still works
                redact.redact(AUTH_VALUE)
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn(AUTH_VALUE, logs.output[0])

    def test_an_unreadable_store_s_values_as_last_read_are_still_matched(self) -> None:
        self.assertEqual(redact.redact(STORE_VALUE), R)                 # read once
        os.chmod(self.store_file, 0)
        self.addCleanup(os.chmod, self.store_file, 0o600)
        # A new identity: read again, and fail. A distinct mtime, not touch(): on a coarse-clock filesystem
        # (overlayfs) an immediate touch() keeps the same mtime_ns, so the store looked unchanged.
        mtime = self.store_file.stat().st_mtime_ns + 1_000_000_000
        os.utime(self.store_file, ns=(mtime, mtime))
        with self.assertLogs("services.cowork_agent.storm.redact", logging.WARNING) as logs:
            self.assertEqual(redact.redact(f"{STORE_VALUE} {COMMS} {AUTH_VALUE}"), f"{R} {R} {R}")
            redact.redact(STORE_VALUE)
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn(STORE_VALUE, logs.output[0])


class StoredRecordTests(SecretsCase, unittest.IsolatedAsyncioTestCase):
    """Each kind of record storm writes, through the code that writes it."""

    async def asyncSetUp(self) -> None:
        self.store = await Store.open(self.root / "xo.db")
        self.heard: list = []
        self.store.on_commit(self.heard.extend)
        await self.write(lambda w: w.execute(
            "INSERT INTO sessions (id, seq, role, preset, agent, spec, status, created_at, updated_at) "
            "VALUES ('cse_1', 0, 'thread', 'thread', 'any', '{}', 'cold', ?, ?)", (w.now, w.now)))
        self.chat = await self.write(rows.workspace_chat)

    async def asyncTearDown(self) -> None:
        await self.store.close()

    async def write(self, fn):
        return await self.store.write(lambda tx: fn(Writes(tx, now_iso())))

    async def one(self, sql: str, params: tuple = ()):
        return await self.store.read(lambda conn: conn.execute(sql, params).fetchone())

    async def test_events_are_stored_and_heard_redacted(self) -> None:
        await self.write(lambda w: w.append("step.text", {"text": leaky(), "nested": [{"x": leaky()}]},
                                            session_id="cse_1"))
        (data,) = await self.one("SELECT data FROM events WHERE type = 'step.text'")
        self.assertEqual(json.loads(data), {"text": CLEAN, "nested": [{"x": CLEAN}]})
        self.assertEqual(self.heard[-1].data, {"text": CLEAN, "nested": [{"x": CLEAN}]})

    async def test_notices_and_errors(self) -> None:
        ids, ts = Ids("cse_1"), now_iso()
        await self.write(lambda w: records.step(w, ids, c.Notice(session="cse_1", ts=ts, seq=1, code="unknown_wire",
                                                                 message=leaky()), 1))
        await self.write(lambda w: records.step(w, ids, c.Error(session="cse_1", ts=ts, seq=2, code="protocol",
                                                                message=leaky()), 1))
        await self.write(lambda w: records.set_status(w, ids, "cold", 1, {"reason": "start_failed",
                                                                          "error": leaky()}))
        found = await self.store.read(lambda conn: conn.execute(
            "SELECT type, coalesce(json_extract(data, '$.message'), json_extract(data, '$.error')) FROM events "
            "WHERE type IN ('step.notice', 'step.error', 'session') ORDER BY seq").fetchall())
        self.assertEqual(found, [("step.notice", CLEAN), ("step.error", CLEAN), ("session", CLEAN)])

    async def test_messages_of_chats_and_threads(self) -> None:
        stored = await self.write(lambda w: rows.add_message(w, chat_id=self.chat["id"], author_kind="owner",
                                                             text=leaky(), extra={"quote": leaky()}))
        threaded = await self.write(lambda w: rows.add_message(w, chat_id=self.chat["id"], thread_ts="1.0",
                                                               author_kind="agent", text=leaky()))
        self.assertEqual((stored["text"], stored["extra"]), (CLEAN, {"quote": CLEAN}))   # what an envelope quotes
        for kept in (stored, threaded):
            text, extra = await self.one("SELECT text, extra FROM messages WHERE id = ?", (kept["id"],))
            self.assertEqual(text, CLEAN)
            self.assertNotIn(STORE_VALUE, extra)
        (event,) = await self.one("SELECT data FROM events WHERE type = 'message' ORDER BY seq LIMIT 1")
        self.assertEqual(json.loads(event)["text"], CLEAN)

    async def test_hop_notes(self) -> None:
        hop = await self.write(lambda w: rows.add_hop(w, chat_id=self.chat["id"], thread_ts=None, kind="brief",
                                                      from_role="project-coordinator", from_session="cse_1",
                                                      to_role="thread", to_session=None, note=leaky()))
        self.assertEqual(await self.one("SELECT note FROM hops WHERE id = ?", (hop["id"],)), (CLEAN,))

    async def test_thread_titles_and_status(self) -> None:
        await self.write(lambda w: rows.add_thread(w, chat_id=self.chat["id"], ts="1.0", title=leaky(),
                                                   session_id="cse_1", cwd="/w"))
        await self.write(lambda w: rows.update_thread(w, self.chat["id"], "1.0", status_md=leaky()))
        self.assertEqual(await self.one("SELECT title, status_md FROM threads"), (CLEAN, CLEAN))
        (event,) = await self.one("SELECT data FROM events WHERE type = 'thread' ORDER BY seq DESC LIMIT 1")
        self.assertEqual(json.loads(event)["status_md"], CLEAN)

    async def test_review_items_and_their_annotations(self) -> None:
        queue = ReviewQueue()
        item = await self.write(lambda w: queue.open_item(w, ItemSpec(
            kind="approval", title=leaky(), why=leaky(), origin="agent", session_id="cse_1",
            chat_id=self.chat["id"], detail={"command": leaky(), "paths": [leaky()]})))
        await self.write(lambda w: owner._annotate(w, item, by="coordinator", session="cse_1", note=leaky()))
        title, why, detail, annotations = await self.one(
            "SELECT title, why, detail, annotations FROM review_items WHERE id = ?", (item,))
        self.assertEqual((title, why, json.loads(detail)), (CLEAN, CLEAN, {"command": CLEAN, "paths": [CLEAN]}))
        self.assertEqual(json.loads(annotations)[0]["note"], CLEAN)
        (event,) = await self.one("SELECT data FROM events WHERE type = 'review.opened'")
        self.assertEqual(json.loads(event)["title"], CLEAN)

    async def test_run_titles_and_summaries(self) -> None:
        ids = Ids("cse_1")
        info = c.RunInfo(run_id="task_1", parent_run_id=None, spawn_call_id=None, kind="subagent",
                         agent_type=None, title=leaky(), background=True, depth=1)
        await self.write(lambda w: run_records.started(w, ids, info, turn_id=None, epoch=0, native_id="n1"))
        # The secret sits across the stored summary's limit: redacted first, then cut.
        summary = "x" * (run_records.SUMMARY_MAX - 10) + STORE_VALUE
        await self.write(lambda w: run_records.finished(w, ids, c.RunFinished(
            session="cse_1", ts=now_iso(), seq=3, run="task_1", status="completed", summary=summary),
            epoch=0, progress=None))
        title, stored = await self.one("SELECT title, summary FROM runs")
        self.assertEqual(title, CLEAN)
        self.assertEqual(stored, "x" * (run_records.SUMMARY_MAX - 10) + R)
        self.assertNotIn(STORE_VALUE[:6], stored.replace("x", ""))


class LogTests(SecretsCase):
    def setUp(self) -> None:
        super().setUp()
        redact.redact_logs(redact.STORM_LOGGERS)

    def test_storm_loggers_and_their_children_are_redacted(self) -> None:
        for name in ("services.cowork_agent.storm", "services.cowork_agent.storm.engine.engine",
                     "routers.cowork_agent.storm.chats"):
            with self.subTest(logger=name), self.assertLogs(name, logging.INFO) as logs:
                logging.getLogger(name).info("failed with %s", leaky())
            self.assertEqual(logs.records[0].getMessage(), f"failed with {CLEAN}")

    def test_an_exception_s_text_is_redacted(self) -> None:
        logger = logging.getLogger("services.cowork_agent.storm.probe")
        with self.assertLogs(logger, logging.ERROR) as logs:
            try:
                raise RuntimeError(leaky())
            except RuntimeError:
                logger.exception("it broke")
        self.assertIn(CLEAN, logs.output[0])
        self.assertNotIn(STORE_VALUE, logs.output[0])

    def test_a_runtime_package_named_by_the_engine_is_redacted_and_other_loggers_are_not(self) -> None:
        redact.redact_logs(["xo_probe_pkg.made_up_runtime"])
        with self.assertLogs("xo_probe_pkg.made_up_runtime.session", logging.INFO) as logs:
            logging.getLogger("xo_probe_pkg.made_up_runtime.session").info(leaky())
        self.assertEqual(logs.records[0].getMessage(), CLEAN)
        with self.assertLogs("xo_probe_pkg.made_up_runtimes", logging.INFO) as logs:     # a sibling, not a child
            logging.getLogger("xo_probe_pkg.made_up_runtimes").info(leaky())
        self.assertEqual(logs.records[0].getMessage(), leaky())


class RawTurnLogTests(SecretsCase, unittest.IsolatedAsyncioTestCase):
    """The per-turn files on their own: which turn a line goes to, bounds,
    modes, failures."""

    def files(self) -> dict[str, list[str]]:
        folder = turn_logs_dir()
        if not folder.exists():
            return {}
        return {p.stem: p.read_bytes().decode("utf-8", "surrogateescape").splitlines()
                for p in sorted(folder.glob("*.jsonl"))}

    async def test_lines_go_to_their_turn_redacted(self) -> None:
        raw = RawTurnLog("cse_1")
        raw.line(b'{"start": 1}')                            # before the first turn: held for it
        raw.begin("turn_a")
        raw.line(json.dumps({"text": leaky()}).encode())
        raw.line(b'{"after": "a"}')                         # between turns: still turn a's
        raw.hold()                                           # an input on its way to the idle CLI
        raw.line(b'{"answer": "b"}')
        raw.begin("turn_b")
        raw.line(b"not json \xff")                           # kept as it is
        raw.hold()
        raw.line(b'{"last": "words"}')                      # the process ends before another turn
        await raw.close()
        files = self.files()
        self.assertEqual(files["turn_a"], ['{"start": 1}', json.dumps({"text": CLEAN}), '{"after": "a"}'])
        self.assertEqual(files["turn_b"][0], '{"answer": "b"}')
        self.assertEqual((turn_logs_dir() / "turn_b.jsonl").read_bytes().splitlines()[1:],
                         [b"not json \xff", b'{"last": "words"}'])
        folder = turn_logs_dir()
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        for path in folder.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    async def test_codex_diffs_are_stored_block_by_block_and_expand_back_exactly(self) -> None:
        """A repeated cumulative diff keeps each block once per file and expands back byte for byte."""
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
        from raw_turn_expand import expand

        def diff_line(*bodies: str) -> bytes:
            diff = "".join(f"diff --git a/{n} b/{n}\n--- a/{n}\n+++ b/{n}\n{b}" for n, b in bodies)
            return json.dumps({"method": "turn/diff/updated",
                               "params": {"threadId": "t", "turnId": "u", "diff": diff}},
                              separators=(",", ":")).encode()
        big = "+" + "x" * 5000 + "\n"
        growing = [diff_line(("a.py", big)),
                   diff_line(("a.py", big), ("b.py", big)),
                   diff_line(("a.py", big + "+more \u00e9 \"q\" \\ end\n"), ("b.py", big)),
                   diff_line(("a.py", big), ("b.py", big), ("c.py", json.dumps({"t": leaky()}) + "\n"))]
        lines = {
            "turn_a": [b'{"method":"item/started"}', *growing, b'{"xo.raw": "a CLI line that looks like ours"}',
                       b"not json \xff\xfe", diff_line(("small", "+1\n"))],
            "turn_b": [growing[1], growing[1]],                   # a new file defines its blocks again
        }
        raw = RawTurnLog("cse_1", raw_turns.agent_split("codex"))
        for turn, chunk in lines.items():
            raw.begin(turn)
            for line in chunk:
                raw.line(line)
        await raw.close()
        from services.cowork_agent.storm.engine.raw_turns import _redacted
        folder = turn_logs_dir()
        for turn, chunk in lines.items():
            written = (folder / f"{turn}.jsonl").read_bytes()
            expected = b"".join(_redacted(line) + b"\n" for line in chunk)       # as written before
            self.assertIn(b'"xo.raw":"diff"', written)
            self.assertNotIn(leaky().encode(), written)
            expanded, problems = expand(written)
            self.assertEqual(problems, [])
            self.assertEqual(expanded, expected, turn)
        a = (folder / "turn_a.jsonl").read_bytes()
        # a.py, b.py, the changed a.py, c.py: each block once (a.py comes back unchanged in the last diff)
        self.assertEqual(a.count(b'"xo.raw":"block"'), 4)
        self.assertLess(len(a), len(b"".join(_redacted(line) + b"\n" for line in lines["turn_a"])) // 2)
        self.assertEqual((folder / "turn_b.jsonl").read_bytes().count(b'"xo.raw":"block"'), 2)

    async def test_storm_splits_only_what_the_agent_s_adapter_splits(self) -> None:
        """Only the adapter's ``raw_log`` splits lines; without it, or with a lossy split, lines go as they come."""
        self.assertIsNotNone(raw_turns.agent_split("codex"))
        self.assertIsNone(raw_turns.agent_split("claude_code"))
        self.assertIsNone(raw_turns.agent_split(None))
        big = b'{"method":"turn/diff/updated","params":{"diff":"diff --git a/x b/x\\n' + b"+" * 5000 + b'"}}'
        lossy = lambda line: (b"", [line[:10]], b"")                     # noqa: E731 - drops bytes
        for turn, split in (("plain", None), ("lossy", lossy)):
            raw = RawTurnLog("cse_1", split)
            raw.begin(turn)
            raw.line(big)
            await raw.close()
            self.assertEqual((turn_logs_dir() / f"{turn}.jsonl").read_bytes(), raw_turns._redacted(big) + b"\n", turn)

    async def test_a_turn_file_is_appended_never_rewritten(self) -> None:
        for n in (1, 2):
            raw = RawTurnLog(f"cse_{n}")
            raw.begin("turn_same")
            raw.line(f'{{"process": {n}}}'.encode())
            await raw.close()
        self.assertEqual(self.files()["turn_same"], ['{"process": 1}', '{"process": 2}'])

    async def test_a_process_that_ran_no_turn_writes_nothing(self) -> None:
        raw = RawTurnLog("cse_1")
        raw.line(b'{"init": true}')
        await raw.close()
        self.assertEqual(self.files(), {})

    async def test_memory_is_bounded_and_drops_are_counted(self) -> None:
        raw = RawTurnLog("cse_1")
        with mock.patch.object(raw_turns, "QUEUE_BYTES", 100), mock.patch.object(raw_turns, "HELD_BYTES", 50):
            for _ in range(10):
                raw.line(b"h" * 20)                     # held: two fit, then they are dropped
            raw.begin("turn_a")
            for _ in range(10):
                raw.line(b"q" * 30)                     # queued with nothing written yet
            with self.assertLogs("services.cowork_agent.storm.engine.raw_turns", logging.WARNING) as logs:
                await raw.close()
        lines = self.files()["turn_a"]
        self.assertLess(len(lines), 12)
        self.assertEqual(raw.dropped, 20 - len(lines))
        self.assertIn(f"{raw.dropped} raw CLI line(s)", logs.output[0])

    async def test_a_turn_id_that_cannot_name_a_file_is_not_written(self) -> None:
        raw = RawTurnLog("cse_1")
        raw.begin("../escape")
        raw.line(b"x")
        with self.assertLogs("services.cowork_agent.storm.engine.raw_turns", logging.WARNING):
            await raw.close()
        self.assertFalse(any(self.root.rglob("escape*")))

    async def test_a_failed_write_is_logged_once_and_raises_nothing(self) -> None:
        turn_logs_dir().parent.mkdir(parents=True)
        turn_logs_dir().write_text("a file where the folder goes")      # every write fails
        raw = RawTurnLog("cse_1")
        with self.assertLogs("services.cowork_agent.storm.engine.raw_turns", logging.WARNING) as logs:
            raw.begin("turn_a")
            raw.line(b"one")
            await asyncio.sleep(0.05)
            raw.begin("turn_b")
            raw.line(b"two")
            await raw.close()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("can't be written", logs.output[0])


class EngineTests(unittest.IsolatedAsyncioTestCase):
    """The engine on the fake claude: what a real turn leaves on disk and in
    the store."""

    async def asyncSetUp(self) -> None:
        self.kit = Kit()
        self.kit.secrets_file.write_text(f"{STORE_KEY}={STORE_VALUE}\n")

    async def asyncTearDown(self) -> None:
        await self.kit.close()

    def started(self, *after: dict) -> list[dict]:
        return [*claude.initialize(), claude.user_message(), claude.init(SID), *after]

    async def test_a_turn_s_raw_output_is_kept_redacted_in_its_own_file(self) -> None:
        kit = self.kit
        said = f"the key is {STORE_VALUE} and {SHAPES[0]}"
        kit.scenario(self.started(*claude.text_turn(SID, said), claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1, "hello"))
        finished = await kit.recorder.seen("turn.finished", session_id=sid)
        path = kit.state / "engine" / "turns" / f"{finished.turn_id}.jsonl"
        await kit.until(lambda: path.exists() and '"type": "result"' in path.read_text())
        lines = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual(lines[0]["type"], "control_response")          # the CLI's start, held for its first turn
        self.assertTrue(any(line.get("subtype") == "init" for line in lines))
        texts = [b["text"] for line in lines if line.get("type") == "assistant"
                 for b in line["message"]["content"]]
        self.assertEqual(texts, [f"the key is {R} and {R}"])
        self.assertNotIn(STORE_VALUE, path.read_text())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        # What the state log keeps of the same turn is redacted too.
        (step,) = kit.recorder.of("step.text", sid)
        self.assertEqual(step.data["text"], f"the key is {R} and {R}")

    async def test_a_raw_log_that_cannot_be_written_never_fails_the_turn(self) -> None:
        kit = self.kit
        (kit.state / "engine").mkdir(parents=True)
        (kit.state / "engine" / "turns").write_text("not a folder")
        kit.scenario(self.started(*claude.text_turn(SID, "hi"), claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()
        with self.assertLogs("services.cowork_agent.storm.engine.raw_turns", logging.WARNING) as logs:
            await engine.deliver(sid, message(1, "hello"))
            finished = await kit.recorder.seen("turn.finished", session_id=sid)
            await kit.recorder.seen("session", session_id=sid, status="warm", count=2)
            await engine._live[sid].close("test")
        self.assertEqual(finished.data["status"], "finished")
        self.assertEqual(len(logs.output), 1)

    async def test_the_engine_redacts_its_runtimes_credentials_and_their_logs(self) -> None:
        """The runtime's feature list names its credentials (``auth_env``),
        and its package's loggers are redacted like storm's."""
        kit = self.kit
        kit.scenario([])
        os.environ["ANTHROPIC_AUTH_TOKEN"] = AUTH_VALUE          # inside the kit's own env, put back after
        engine = await kit.boot()
        seq = await engine.write(lambda w: w.append("step.notice", {"message": f"gateway {AUTH_VALUE}"}))
        self.assertEqual(kit.rows("SELECT json_extract(data, '$.message') FROM events WHERE seq = ?", (seq,)),
                         [(f"gateway {R}",)])
        runtime_logger = type(kit.engine._runtimes("claude_code")).__module__ + ".session"
        with self.assertLogs(runtime_logger, logging.INFO) as logs:
            logging.getLogger(runtime_logger).info("stderr said %s", STORE_VALUE)
        self.assertEqual(logs.records[0].getMessage(), f"stderr said {R}")

    async def test_a_live_session_s_comms_token_is_redacted_until_its_process_is_gone(self) -> None:
        kit = self.kit
        kit.scenario(self.started(*claude.text_turn(SID, "hi"), claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session(mcp_servers=(c.McpServer(name="xo_comms", transport="http",
                                                         url="http://127.0.0.1:9/mcp", bearer_env=SESSION_TOKEN_ENV),))
        await engine.deliver(sid, message(1, "hello"))
        await kit.recorder.seen("turn.finished", session_id=sid)
        token = kit.runs()[0]["env"][SESSION_TOKEN_ENV]

        async def stored(text: str) -> str:
            seq = await engine.write(lambda w: w.append("step.notice", {"message": text}, session_id=sid))
            return kit.rows("SELECT json_extract(data, '$.message') FROM events WHERE seq = ?", (seq,))[0][0]
        self.assertEqual(await stored(f"Authorization: {token}"), f"Authorization: {R}")
        await engine._live[sid].close("test")
        self.assertEqual(await stored(token), token)          # a dead process's token is no secret of a live one

    async def test_a_token_is_dropped_even_when_its_raw_log_fails_to_close(self) -> None:
        kit = self.kit
        kit.scenario(self.started(*claude.text_turn(SID, "hi"), claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session(mcp_servers=(c.McpServer(name="xo_comms", transport="http",
                                                         url="http://127.0.0.1:9/mcp", bearer_env=SESSION_TOKEN_ENV),))
        await engine.deliver(sid, message(1, "hello"))
        await kit.recorder.seen("turn.finished", session_id=sid)
        token = kit.runs()[0]["env"][SESSION_TOKEN_ENV]
        live = engine._live[sid]
        with mock.patch.object(RawTurnLog, "close", side_effect=OSError("disk gone")):
            await live.session.close()
            with contextlib.suppress(OSError):
                await live._pump
        self.assertTrue(live.closed.is_set())
        self.assertEqual(redact.redact(token), token)



# ── §0.112: the session a message is sent to gets it as typed ────────────────

TYPED = "ghp_" + "Kt9" * 12          # what the person pastes


class WakeScrubTests(unittest.IsolatedAsyncioTestCase):
    """A wake's original text lives in the queue until the wake is done:
    consumed or dropped, it keeps only its ``kept`` text; handed back after a
    crash, it keeps the original (at least once)."""

    async def asyncSetUp(self) -> None:
        self.kit = Kit()

    async def asyncTearDown(self) -> None:
        await self.kit.close()

    def started(self, *after: dict) -> list[dict]:
        return [*claude.initialize(), claude.user_message(), claude.init(SID), *after]

    def wake(self, n: int) -> Wake:
        return Wake(id=f"msg:cmsg_{n}", text=f"use {TYPED} please", kept=f"use {R} please", priority="now",
                    reason="message", origin="person")

    def stored(self, n: int) -> tuple[str, dict]:
        envelope, meta = self.kit.rows("SELECT envelope, meta FROM wakes WHERE id = ?", (f"msg:cmsg_{n}",))[0]
        return envelope, json.loads(meta)

    async def test_the_cli_gets_the_original_and_the_consumed_wake_keeps_the_redacted_text(self) -> None:
        kit = self.kit
        kit.scenario(self.started(*claude.text_turn(SID, "ok"), claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, self.wake(1))
        self.assertEqual(self.stored(1)[0], f"use {TYPED} please")      # queued: the original
        await kit.recorder.seen("turn.finished", session_id=sid)
        (run,) = kit.runs()
        self.assertEqual(run["stdin"][1]["message"]["content"][0]["text"], f"use {TYPED} please")
        envelope, meta = self.stored(1)
        self.assertEqual(envelope, f"use {R} please")
        self.assertNotIn("kept", meta)

    async def test_a_wake_the_runtime_refuses_is_dropped_scrubbed(self) -> None:
        kit = self.kit
        kit.scenario(self.started(*claude.text_turn(SID, "ok"), claude.idle(SID)))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, message(1))
        await kit.recorder.seen("turn.finished", session_id=sid)
        with mock.patch.object(claude_session.ClaudeSession, "send",
                               side_effect=c.RuntimeFailure("unsupported", "no such image type")):
            await engine.deliver(sid, self.wake(2))
            await kit.recorder.seen("session", session_id=sid, reason="input_refused")
        self.assertEqual(self.stored(2)[0], f"use {R} please")

    async def test_a_wake_handed_back_after_a_crash_keeps_the_original(self) -> None:
        kit = self.kit
        kit.scenario(self.started({"exit": 1}))
        engine = await kit.boot()
        sid = await kit.session()
        await engine.deliver(sid, self.wake(1))
        finished = await kit.recorder.seen("turn.finished", session_id=sid)
        self.assertEqual(finished.data["wakes_requeued"], ["msg:cmsg_1"])
        envelope, meta = self.stored(1)
        self.assertIn(f"use {TYPED} please", envelope)                   # after the resume note
        self.assertEqual(meta["kept"], f"use {R} please")

    async def test_a_wake_taken_by_a_turn_that_already_finished_is_consumed_scrubbed(self) -> None:
        kit = self.kit
        kit.scenario([])
        engine = await kit.boot()
        sid = await kit.session()

        def take(w: Writes) -> str:
            w.wake(sid, self.wake(1))
            w.execute("INSERT INTO turns (id, session_id, epoch, origin, status, started_at) "
                      "VALUES ('turn_x', ?, 0, 'person', 'finished', ?)", (sid, w.now))
            return records.take_wakes(w, ["msg:cmsg_1"], "turn_x")[0]
        self.assertEqual(await engine.write(take), "consumed")
        self.assertEqual(self.stored(1)[0], f"use {R} please")

    async def test_a_retired_session_s_crashed_turn_drops_its_wakes_scrubbed(self) -> None:
        """Nothing delivers a retired session's input again (§0.102), so it
        is not handed back with the person's words as typed."""
        kit = self.kit
        kit.scenario([])
        engine = await kit.boot()
        sid = await kit.session()

        def crashed(w: Writes) -> tuple[list[str], list[str]]:
            w.wake(sid, self.wake(1))
            w.execute("INSERT INTO turns (id, session_id, epoch, origin, status, started_at) "
                      "VALUES ('turn_x', ?, 0, 'person', 'failed', ?)", (sid, w.now))
            w.execute("UPDATE wakes SET state = 'taken', turn_id = 'turn_x'")
            w.execute("UPDATE sessions SET retired_at = ? WHERE id = ?", (w.now, sid))
            return hand_back(w.tx, "turn_x", "a note", now=w.now, counts=True)
        self.assertEqual(await engine.write(crashed), ([], []))
        self.assertEqual(kit.rows("SELECT state, envelope FROM wakes"), [("dropped", f"use {R} please")])

    async def test_a_wake_dropped_at_the_redelivery_bound_is_scrubbed(self) -> None:
        kit = self.kit
        kit.scenario([])
        engine = await kit.boot()
        sid = await kit.session()

        def at_the_bound(w: Writes) -> list[str]:
            w.wake(sid, self.wake(1))
            w.execute("INSERT INTO turns (id, session_id, epoch, origin, status, started_at) "
                      "VALUES ('turn_x', ?, 0, 'person', 'failed', ?)", (sid, w.now))
            w.execute("UPDATE wakes SET state = 'taken', turn_id = 'turn_x', redelivery = ?",
                      (MAX_REDELIVERIES,))
            return hand_back(w.tx, "turn_x", "a note", now=w.now, counts=True)[1]
        self.assertEqual(await engine.write(at_the_bound), ["msg:cmsg_1"])
        self.assertEqual(self.stored(1)[0], f"use {R} please")


class TypedTextTests(FlowTestCase):
    """Through the chat routes: the person's words reach the session they
    sent them to as typed; everything stored, relayed or cited is redacted."""

    def inputs(self) -> list[str]:
        """Every user message each session's fake process read, one string a
        process (the runtime's models probe is no session)."""
        return ["\n".join(block.get("text", "") for line in run.get("stdin", []) if line.get("type") == "user"
                          for block in line["message"]["content"] if isinstance(block, dict))
                for run in self.kit.fake.invocations() if run.get("stdin") and claude.PROBE_FLAG not in run["argv"]]

    async def test_the_coordinator_and_the_thread_get_it_as_typed_and_a_relay_quotes_it_redacted(self) -> None:
        await self.boot_roles({
            PC: [*start("pc", bind="MID"),
                 claude.mcp_call("create_task", {"message_id": "$MID", "title": "Deploy",
                                                 "instructions": "Deploy it.", **CHOICE}),
                 *done("pc"), next_input(), claude.mcp_call("no_reply_needed", {"reason": "in the thread"}),
                 *done("pc", 2)],
            TH: [*start("th"), claude.mcp_call("reply", {"text": "Which key?"}), *done("th"),
                 next_input(), claude.mcp_call("reply", {"text": "Deployed."}), *done("th", 2)]})
        ids = await self.chat_ids()
        first = await self.post(ids["demo"], f"Deploy with {TYPED}")
        self.assertEqual(first["text"], f"Deploy with {R}")
        await self.settle(lambda: ("agent", "Which key?") in self.texts(ids["demo"], self.rows(
            "SELECT ts FROM threads")[0][0] if self.rows("SELECT ts FROM threads") else None))
        ts = self.rows("SELECT ts FROM threads")[0][0]
        second_key = "sk-ant-api03-" + "Zq8" * 10
        await self.post(ids["demo"], f"Use {second_key}", thread_ts=ts)
        await self.settle(lambda: ("agent", "Deployed.") in self.texts(ids["demo"], ts))
        await self.settle(lambda: self.rows("SELECT count(*) FROM wakes WHERE id LIKE 'msg:%' AND state = "
                                            "'consumed'")[0][0] == 2)
        coordinator, thread = self.inputs()
        self.assertIn(f"Deploy with {TYPED}", coordinator)               # the session it was sent to
        self.assertNotIn(TYPED, thread)                                  # the brief cites the stored row
        self.assertIn(f"Deploy with {R}", thread)
        self.assertIn(f"Use {second_key}", thread)                      # a message sent to the thread itself
        for (envelope,) in self.rows("SELECT envelope FROM wakes"):
            self.assertNotIn(TYPED, envelope)
            self.assertNotIn(second_key, envelope)
        for (text,) in self.rows("SELECT text FROM messages"):
            self.assertNotIn(TYPED, text)

    async def test_a_decision_model_reads_it_redacted_and_the_coordinator_it_hands_over_to_as_typed(self) -> None:
        await self.boot_roles({PC: [*start("pc"), claude.mcp_call("post_message", {"text": "Hi."}), *done("pc")]})
        await self.http.post("/api/chat/router/models", json={"provider": "jev", "api_key": "k"})
        await self.http.put("/api/chat/router", json={"mode": "decision", "decision_model": "jev"})
        ids = await self.chat_ids()
        asked: list[str] = []

        async def ask(provider, content, questions, *, model, timeout=dm.TIMEOUT_S):
            asked.append(json.dumps(content))
            return dm.Result("jev", {router.INTENT_ID: dm.Answer(router.INTENT_ID, "choice", chosen="chat",
                                                                 probability=0.9, probabilities={"chat": 0.9})})
        with mock.patch.object(dm, "ask", ask):
            await self.post(ids["demo"], f"hello {TYPED}")
            await self.settle(lambda: ("agent", "Hi.") in self.texts(ids["demo"]))
        self.assertTrue(asked)
        self.assertNotIn(TYPED, "".join(asked))
        self.assertIn(R, "".join(asked))
        self.assertIn(f"hello {TYPED}", self.inputs()[0])


# ── review round: answers, relay notes, wakes without kept, review options ─

ANSWER_KEY = "sk-ant-api03-" + "Pw4" * 10      # what the person pastes into an answer
NOTE_KEY = "ghp_" + "Nq2" * 12                   # what a coordinator copies into a brief


def consume(kit: Kit, session_id: str, wake_ids: list[str]):
    """Consume wakes as a turn that already finished does (``take_wakes``)."""
    def take(w: Writes) -> str:
        turn_id = f"turn_{uuid.uuid4().hex[:12]}"
        w.execute("INSERT INTO turns (id, session_id, epoch, origin, status, started_at) "
                  "VALUES (?, ?, 0, 'wake', 'finished', ?)", (turn_id, session_id, w.now))
        return records.take_wakes(w, wake_ids, turn_id)[0]
    return kit.engine.write(take)


class ConversationScrubTests(CommsTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.boot()                       # no process starts: wakes stay queued until a test consumes them

    def wakes_of(self, session_id: str, like: str) -> list[tuple[str, str, str]]:
        return self.rows("SELECT id, state, envelope FROM wakes WHERE session_id = ? AND id LIKE ?", (session_id, like))

    async def test_an_answer_is_stored_redacted_and_reaches_the_asker_as_typed_until_consumed(self) -> None:
        chat = await self.project()
        pc = await self.coordinator(chat)
        asked = await self.call(await self.token(pc), "ask", to="founder",
                                kind="question", title="Which key?", why="Deploy")
        item = asked["review_id"]
        decided = await self.http.post(f"/api/chat/review/{item}/decision", json={
            "decision": "answer", "answer": f"use {ANSWER_KEY}", "note": f"or {ANSWER_KEY}",
            "idempotency_key": "k1"})
        self.assertEqual(decided.status_code, 200, decided.text)
        (decision,) = self.rows("SELECT decision FROM review_items WHERE id = ?", (item,))[0]
        self.assertEqual((json.loads(decision)["answer"], json.loads(decision)["note"]),
                         ({"answer": f"use {R}"}, f"or {R}"))
        again = await self.http.post(f"/api/chat/review/{item}/decision", json={
            "decision": "answer", "answer": f"use {ANSWER_KEY}", "note": f"or {ANSWER_KEY}",
            "idempotency_key": "k1"})
        self.assertEqual(again.status_code, 200, again.text)               # the retry still matches
        [(wake_id, state, envelope)] = self.wakes_of(pc, "review:%")
        self.assertIn(f"use {ANSWER_KEY}", envelope)                       # queued: as typed, for the asker
        await consume(self.kit, pc, [wake_id])
        [(_id, state, envelope)] = self.wakes_of(pc, "review:%")
        self.assertEqual(state, "consumed")
        self.assertNotIn(ANSWER_KEY, envelope)
        self.assertIn(f"use {R}", envelope)

    async def test_an_answer_wake_keeps_exactly_the_stored_answer_even_where_the_envelope_escapes(self) -> None:
        """The envelope escapes ``&``: redacting it as it stands would miss a
        secret holding one, so the answer wake carries its own kept text."""
        amp = "made-up&store-secret-0099"
        self.kit.secrets_file.write_text(f"AMP_SECRET={amp}\n")
        chat = await self.project()
        pc = await self.coordinator(chat)
        asked = await self.call(await self.token(pc), "ask", to="founder",
                                kind="question", title="Which?", why="Deploy")
        decided = await self.http.post(f"/api/chat/review/{asked['review_id']}/decision", json={
            "decision": "answer", "answer": f"use {amp}", "idempotency_key": "k2"})
        self.assertEqual(decided.status_code, 200, decided.text)
        [(wake_id, _state, envelope)] = self.wakes_of(pc, "review:%")
        self.assertIn("use made-up&amp;store-secret-0099", envelope)        # as typed, escaped by the envelope
        await consume(self.kit, pc, [wake_id])
        [(_id, _state, envelope)] = self.wakes_of(pc, "review:%")
        self.assertNotIn("store-secret-0099", envelope)
        self.assertIn(f"use {R}", envelope)

    async def test_a_brief_s_note_reaches_the_thread_redacted(self) -> None:
        chat = await self.project()
        pc = await self.coordinator(chat)
        root = await self.owner_message(chat, "Fix the login page")
        started = await self.call(await self.token(pc), "create_task", message_id=root["id"],
                                  title="Fix login", instructions=f"Fix it; the CI token is {NOTE_KEY}", **CHOICE)
        [(wake_id, _state, envelope)] = self.rows("SELECT id, state, envelope FROM wakes WHERE session_id = ?",
                                                  (started["session_id"],))
        self.assertNotIn(NOTE_KEY, envelope)
        self.assertIn(f"the CI token is {R}", envelope)

    async def test_a_consumed_wake_without_kept_is_redacted(self) -> None:
        chat = await self.project()
        pc = await self.coordinator(chat)
        await self.kit.engine.deliver(pc, Wake(id="system:raw", text=f"note {NOTE_KEY}", origin="system"))
        await consume(self.kit, pc, ["system:raw"])
        self.assertEqual(self.wakes_of(pc, "system:raw")[0][1:], ("consumed", f"note {R}"))

    async def test_a_removed_project_drops_its_queued_wakes_scrubbed(self) -> None:
        chat = await self.project("foo")
        pc = await self.coordinator(chat)
        await self.http.post(f"/api/chat/chats/{chat['id']}/messages",
                             json={"text": f"deploy with {ANSWER_KEY}", "client_id": uuid.uuid4().hex})
        [(wake_id, state, envelope)] = self.wakes_of(pc, "msg:%")
        self.assertEqual(state, "queued")
        self.assertIn(ANSWER_KEY, envelope)
        await project_management.remove_project("foo", "foo")
        self.assertEqual(self.wakes_of(pc, "msg:%")[0][1], "dropped")
        self.assertNotIn(ANSWER_KEY, self.wakes_of(pc, "msg:%")[0][2])
        retired = [e for e in self.kit.recorder.of("session", pc) if e.data.get("reason") == "retired"]
        self.assertEqual(retired[-1].data["wakes_dropped"], [wake_id])


TOKEN_CMD = {"command": "make deploy GH_TOKEN=" + "ghp_" + "Rv7" * 12}


class ReviewItemTests(ReviewTestCase):
    async def test_an_action_carrying_a_secret_is_offered_no_rule_that_keeps_it_and_its_wake_is_scrubbed(self) -> None:
        kit = self.kit
        token = TOKEN_CMD["command"].split("=")[1]
        kit.scenario(self.started(claude.tool_call(SID, "t1", "Bash", TOKEN_CMD),
                                  claude.can_use_tool("p1", "Bash", TOKEN_CMD, tool_use_id="t1"), kit.once_asked(),
                                  {"exit": 1}))
        engine = await self.boot()
        sid = await self.thread_session()
        await engine.deliver(sid, message(1, "deploy"))
        await kit.asked(sid)
        await kit.recorder.seen("session", session_id=sid, status="parked")
        item = (await self.client.get("/api/chat/review", params={"session": sid})).json()["items"][0]
        # The thread's and the exact rules would keep the token: withheld. The
        # prefix rule (`make deploy …`) keeps none of it.
        self.assertEqual([o["id"] for o in item["options"]], ["once", "rule:project:prefix", "deny"])
        self.assertEqual(item["options"][0]["why"], items.SECRET_NO_RULE)
        self.assertNotIn("only be allowed once", item["options"][0]["why"])      # a prefix rule is offered
        self.assertNotIn(token, json.dumps(item))
        (native,) = kit.rows("SELECT native FROM review_items WHERE id = ?", (item["id"],))[0]
        self.assertNotIn(token, native)
        kit.scenario(self.started(*claude.text_turn(SID, "ok"), claude.idle(SID)))
        decided = await self.decide(item["id"], decision="deny", note=f"use {ANSWER_KEY} instead")
        self.assertEqual(decided.status_code, 200, decided.text)
        self.assertEqual(decided.json()["decision"]["note"], f"use {R} instead")
        kit.clock.advance(2)                                              # past the crash's backoff
        await kit.recorder.seen("turn.finished", session_id=sid, count=2)  # the next process's turn
        self.assertTrue(any(f"Their note: use {ANSWER_KEY} instead" in t for t in self.user_texts()))
        await kit.until(lambda: kit.rows("SELECT state FROM wakes WHERE id LIKE 'review:%'") == [("consumed",)])
        (envelope,) = kit.rows("SELECT envelope FROM wakes WHERE id LIKE 'review:%'")[0]
        self.assertEqual(envelope, f"The person denied `make deploy GH_TOKEN={R}`. Their note: use {R} instead")
        self.assertEqual(kit.rows("SELECT count(*) FROM rules"), [(0,)])


class ReviewRoundUnitTests(SecretsCase):
    def test_a_handoff_s_memory_index_is_redacted_before_it_is_escaped(self) -> None:
        tricky = 'made-up&store<value>"0042'
        self.store_file.write_text(f"TRICKY={tricky}\n")
        facts = {"goals": (), "tasks": (), "asks": (), "items": (), "threads": (), "timers": (), "founder": ()}
        handoff = envelopes.handoff(predecessor="cse_old", reason="upgrade", note=None, note_at=None, messages=(),
                                    facts=facts,
                                    chat={"id": "chat_1", "kind": "project", "project": "demo"},
                                    memory_index=f"- deploy key: {tricky}", now="now")
        self.assertIn(f"- deploy key: {R}", handoff)
        self.assertNotIn("store&lt;value", handoff)

    def test_upper_case_bearer(self) -> None:
        self.assertEqual(redact.redact("BEARER " + "Ab3." * 8), f"BEARER {R}")

    def test_a_runtime_s_logs_are_covered_by_its_whole_package(self) -> None:
        from services.cowork_agent.adapters.claude_code.runtime.session import ClaudeSession
        from services.cowork_agent.storm.engine.engine import runtime_package
        self.assertEqual(runtime_package(object.__new__(ClaudeSession)),
                         "services.cowork_agent.adapters.claude_code.runtime")

    def test_storm_logs_are_redacted_from_import_on(self) -> None:
        """Boot recovery logs before any engine starts."""
        code = ("import logging, sys\n"
                "logging.basicConfig(stream=sys.stdout, format='%(message)s', level=logging.INFO)\n"
                "import services.cowork_agent.storm.store\n"
                "logging.getLogger('services.cowork_agent.storm.store.recovery').info('recovered %s', sys.argv[1])\n")
        out = subprocess.run([sys.executable, "-c", code, BEARER], capture_output=True, text=True, check=True,
                             cwd=Path(__file__).resolve().parents[1]).stdout
        self.assertEqual(out.strip(), f"recovered Bearer {R}")


if __name__ == "__main__":
    unittest.main()
