"""What a chat's threads made: what they shared or submitted (but code)
becomes Made items, never what a turn wrote, a reply linked or a branch;
the person pins and removes them, a gone file says when, and what a thread
handed over is copied under .xo/made/ before its worktree goes."""

from __future__ import annotations

import json
import shutil
import unittest
from pathlib import Path
from unittest import mock

import httpx

from services.cowork_agent.storm import made
from services.cowork_agent.storm.engine import Writes
from services.cowork_agent.storm.made import Made
from services.cowork_agent.storm.worktrees import state, trees
from tests.storm_comms_kit import CHOICE, CommsTestCase
from tests.storm_worktrees_kit import sh
from tests.test_storm_thread_git import commit
from tests.test_storm_worktrees_engine import CHAT, TS, Case, app


class LinkTests(unittest.TestCase):
    def test_markdown_and_bare_links_once_each(self) -> None:
        text = ("Opened [PR #37](https://github.com/o/r/pull/37). See https://example.com/docs, and "
                "https://github.com/o/r/pull/37 again; not ftp://x or example.com.")
        self.assertEqual(made.links(text), [("https://github.com/o/r/pull/37", "PR #37"),
                                            ("https://example.com/docs", "https://example.com/docs")])


class MadeTests(CommsTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.boot()
        self.made = Made()
        self.made.start(self.kit.engine)
        self.addAsyncCleanup(self.made.stop)
        self.chat = await self.project()
        self.pc = await self.coordinator(self.chat)
        self.pc_token = await self.token(self.pc)
        root = await self.owner_message(self.chat, "Write docs")
        started = await self.call(self.pc_token, "create_task", message_id=root["id"], title="Docs",
                                  instructions="x", **CHOICE)
        self.ts, self.sid = root["id"], started["session_id"]
        self.thread_token = await self.token(self.sid)
        self.url = f"/api/chat/chats/{self.chat['id']}/made"
        self.folder = self.kit.projects / "demo"

    async def settled(self) -> None:
        await self.kit.until(lambda: not self.made._tasks)

    async def listed(self, **params) -> list[dict]:
        await self.settled()
        answer = await self.http.get(self.url, params=params)
        self.assertEqual(answer.status_code, 200, answer.text)
        return answer.json()["made"]

    async def turn(self, steps: list[tuple[str, dict]]) -> str:
        """A turn of the thread's session whose stored steps are ``steps``, ended."""
        turn_id = f"turn_{len(self.rows('SELECT id FROM turns'))}"

        def write(w: Writes) -> None:
            w.execute("INSERT INTO turns (id, session_id, epoch, origin, status, started_at) VALUES "
                      "(?, ?, 0, 'person', 'running', ?)", (turn_id, self.sid, w.now))
            for type_, data in steps:
                w.append(type_, data, chat_id=self.chat["id"], session_id=self.sid, thread_ts=self.ts,
                         turn_id=turn_id)
        await self.kit.engine.write(write)
        return turn_id

    async def end(self, turn_id: str) -> None:
        def write(w: Writes) -> None:
            w.execute("UPDATE turns SET status = 'finished', ended_at = ? WHERE id = ?", (w.now, turn_id))
            w.append("turn.finished", {}, chat_id=self.chat["id"], session_id=self.sid, thread_ts=self.ts,
                     turn_id=turn_id)
        await self.kit.engine.write(write)

    async def test_a_shared_file_and_an_image_are_made_and_served_by_project_path(self) -> None:
        (self.folder / "notes.md").write_text("# Notes")
        (self.folder / "chart.png").write_bytes(b"\x89PNG")
        await self.call(self.thread_token, "share_files", paths=["notes.md", "chart.png"])
        items = {i["name"]: i for i in await self.listed()}
        self.assertEqual(set(items), {"notes.md", "chart.png"})
        notes, chart = items["notes.md"], items["chart.png"]
        self.assertEqual({k: notes[k] for k in ("kind", "source", "mime", "bytes", "thread_ts", "exists", "where",
                                                "project_id", "relative_path", "pinned", "url")},
                         {"kind": "file", "source": "share", "mime": "text/markdown", "bytes": 7, "thread_ts": self.ts,
                          "exists": True, "where": "made", "project_id": "demo", "relative_path": "notes.md",
                          "pinned": False, "url": None})
        self.assertEqual((chart["kind"], chart["mime"]), ("image", "image/png"))
        (event,) = [json.loads(d) for (d,) in self.rows("SELECT data FROM events WHERE type = 'made'")]
        self.assertEqual({i["name"] for i in event["items"]}, {"notes.md", "chart.png"})
        (self.folder / "notes.md").unlink()
        gone = {i["name"]: i for i in await self.listed()}["notes.md"]
        self.assertEqual((gone["exists"], gone["gone_at"] is not None), (False, True))
        (self.folder / "notes.md").write_text("# Back")
        self.assertIsNone({i["name"]: i for i in await self.listed()}["notes.md"]["gone_at"])
        removed = await self.http.delete(f"{self.url}/{notes['id']}")
        self.assertEqual(removed.json(), {"removed": notes["id"]})
        self.assertEqual([i["name"] for i in await self.listed()], ["chart.png"])
        self.assertEqual((await self.http.delete(f"{self.url}/{notes['id']}")).status_code, 404)

    async def test_shared_links_and_a_results_files_and_links_but_never_code(self) -> None:
        (self.folder / "app.py").write_text("print(1)\n")
        (self.folder / "site.html").write_text("<p>hi</p>")
        shared = await self.call(self.thread_token, "share_files", paths=["app.py"],
                                 links=[{"url": "https://demo.example/", "title": "The demo"}])
        self.assertEqual(shared["links"], [{"url": "https://demo.example/", "title": "The demo"}])
        (event,) = [json.loads(d) for (d,) in self.rows("SELECT data FROM events WHERE type = 'share'")]
        self.assertEqual(([f["made_id"] for f in event["files"]], event["links"][0]["made_id"]),
                         ([None], made.link_id(self.chat["id"], "https://demo.example/")))
        await self.call(self.thread_token, "submit_result", summary="Done.", artifacts=[
            {"path": "site.html"}, {"path": "app.py"}, {"url": "https://docs.example/r", "title": "Report"}])
        items = {i["name"]: i for i in await self.listed()}
        self.assertEqual({n: (i["kind"], i["source"]) for n, i in items.items()},
                         {"The demo": ("link", "share"), "site.html": ("file", "result"),
                          "Report": ("link", "result")})
        await self.kit.engine.write(lambda w: made.record_deploy(w, self.chat["id"], "https://app.example/", "app"))
        self.assertEqual({(i["name"], i["source"]) for i in await self.listed() if i["kind"] == "link"},
                         {("The demo", "share"), ("Report", "result"), ("app", "deploy")})
        self.assertIn("http(s) URL", await self.refused(self.thread_token, "share_files", links=[{"url": "ftp://x"}]))

    async def test_writes_reply_links_and_branches_are_not_made(self) -> None:
        (self.folder / "report.md").write_text("# R")
        turn_id = await self.turn([
            ("step.tool", {"call_id": "c1", "tool": "Write", "kind": "create_file", "title": "Write",
                           "target": str(self.folder / "report.md")}),
            ("step.tool_done", {"call_id": "c1", "status": "ok", "size": 3}),
        ])
        hooked = []
        self.made.after_turn.append(lambda event, wrote, message_id: _note(hooked, wrote, message_id))
        reply = await self.call(self.thread_token, "reply", text="See [docs](https://example.com/app).")
        await self.end(turn_id)
        git = {"branch": "xo/thread-abc123", "branch_exists": True, "commits": 2, "merged": False}
        await self.kit.engine.write(lambda w: w.append("thread.git", {"ts": self.ts, "git": git},
                                                       chat_id=self.chat["id"], thread_ts=self.ts))
        self.assertEqual(await self.listed(), [])
        await self.kit.until(lambda: hooked)
        self.assertEqual(hooked, [([self.folder / "report.md"], reply["message_id"])])      # file versions still hear

    async def test_old_results_and_their_summarys_links_are_backfilled_once(self) -> None:
        (self.folder / "old.md").write_text("old")
        link = made.link_id(self.chat["id"], "https://book.example/")

        def old(w: Writes) -> None:
            for id_, url in ((link, "https://book.example/"), ("made_local", "http://localhost:3000/")):
                w.execute("INSERT INTO made (id, seq, chat_id, thread_ts, kind, source, url, name, created_at, "
                          "updated_at) VALUES (?, 1, ?, ?, 'link', 'reply', ?, ?, 't', 't')",
                          (id_, self.chat["id"], self.ts, url, url))
        await self.kit.engine.write(old)
        await self.call(self.thread_token, "submit_result", summary="Live at https://book.example/ and "
                        "http://localhost:3000/.", artifacts=[{"path": "old.md"}])
        await self.kit.engine.write(lambda w: w.execute("DELETE FROM made WHERE source = 'result'"))
        await self.kit.engine.write(lambda w: w.execute("UPDATE made SET source = 'reply' WHERE id = ?", (link,)))
        for _ in range(2):
            again = Made()
            again.start(self.kit.engine)
            await self.kit.until(lambda: not again._tasks)
            await again.stop()
        self.made.start(self.kit.engine)
        self.assertEqual(sorted((i["name"], i["source"]) for i in await self.listed()),
                         [("https://book.example/", "result"), ("old.md", "result")])

    async def test_the_person_pins_and_lists_pinned_and_pages(self) -> None:
        for name in ("a.md", "b.md", "c.md"):
            (self.folder / name).write_text(name)
            await self.call(self.thread_token, "share_files", paths=[name])
            self.kit.clock.advance(1)
        listed = await self.listed()
        self.assertEqual([i["name"] for i in listed], ["c.md", "b.md", "a.md"])
        pinned = await self.http.put(f"{self.url}/{listed[2]['id']}/pin")
        self.assertEqual((pinned.status_code, pinned.json()["pinned"]), (200, True))
        self.assertEqual([i["name"] for i in await self.listed(pinned="true")], ["a.md"])
        page = (await self.http.get(self.url, params={"limit": 2})).json()
        self.assertEqual([i["name"] for i in page["made"]], ["c.md", "b.md"])
        rest = (await self.http.get(self.url, params={"before": page["next_before"]})).json()["made"]
        self.assertEqual([i["name"] for i in rest], ["a.md"])
        self.assertEqual([i["name"] for i in await self.listed(since=listed[1]["updated_at"])], ["c.md", "b.md"])
        unpinned = await self.http.delete(f"{self.url}/{listed[2]['id']}/pin")
        self.assertFalse(unpinned.json()["pinned"])
        missing = await self.http.put(f"{self.url}/made_nope/pin")
        self.assertEqual((missing.status_code, missing.json()["detail"]["code"]), (404, "made_not_found"))
        bad = await self.http.get(self.url, params={"since": "soon"})
        self.assertEqual((bad.status_code, bad.json()["detail"]["code"]), (400, "bad_since"))


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class CopyOnRemovalTests(Case):
    async def test_what_a_thread_shared_is_copied_before_its_worktree_goes(self) -> None:
        gh = mock.patch.object(state, "gh_available", return_value=False)
        gh.start()
        self.addCleanup(gh.stop)
        self.made = Made()
        await self.boot()
        self.made.start(self.engine)
        self.addAsyncCleanup(self.made.stop)
        self.trees.before_removal.append(self.made.before_removal)
        sid = await self.thread()
        await self.run_turn(sid, 1)
        await self.release(sid)
        tree = trees.tree_path(self.project, TS)
        (tree / "out").mkdir()
        (tree / "out" / "report.md").write_text("# Report")
        (tree / "kept.md").write_text("in git")
        commit(tree, "kept.md")
        sh(self.project, "merge", "-q", "--no-ff", "-m", "Merge", self.row()["branch"])
        await self.engine.write(lambda w: w.append("share", {"files": [
            {"path": "out/report.md", "name": "report.md", "type": "text/markdown", "bytes": 8}],
            "folder": str(tree)}, chat_id=CHAT, thread_ts=TS, session_id=sid))
        await self.engine.write(lambda w: w.execute(       # written, never shared (pinned): not copied
            "INSERT INTO made (id, seq, chat_id, thread_ts, kind, source, path, name, created_at, updated_at, "
            "pinned_at) VALUES ('made_kept', 1, ?, ?, 'file', 'write', ?, 'kept.md', ?, ?, ?)",
            (CHAT, TS, str(tree / "kept.md"), w.now, w.now, w.now)))
        await self.kit.until(lambda: not self.made._tasks)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url="http://127.0.0.1") as http:
            refused = await http.delete(f"/api/chat/worktrees/{CHAT}/{TS}")
            confirm = refused.json()["detail"]["confirm"]           # out/report.md is untracked
            self.assertFalse((self.project / ".xo" / "made").exists())     # nothing copied for a refusal
            done = await http.delete(f"/api/chat/worktrees/{CHAT}/{TS}", params={"confirm": confirm})
            self.assertEqual(done.status_code, 200, done.text)
            self.assertFalse(tree.exists())
            copy = self.project / ".xo" / "made" / f"thread-{TS}" / "out" / "report.md"
            self.assertEqual(copy.read_text(), "# Report")
            self.assertEqual((self.project / ".xo" / "made" / ".gitignore").read_text().splitlines()[-1], "*")
            self.assertNotIn(".xo/made", self.sh_status())
        items = {i["name"]: i for i in await self.made.listing({"id": CHAT})}      # no chats service here
        report, kept = items["report.md"], items["kept.md"]
        self.assertEqual((report["exists"], report["where"], report["relative_path"]),
                         (True, "copy", f".xo/made/thread-{TS}/out/report.md"))
        self.assertEqual((kept["exists"], kept["where"], kept["relative_path"]), (True, "project", "kept.md"))

    def sh_status(self) -> str:
        return sh(self.project, "status", "--porcelain", "--untracked-files=all")


async def _note(into: list, wrote, message_id) -> None:
    into.append(([path for path, _kind in wrote], message_id))


if __name__ == "__main__":
    unittest.main()
