"""Settings > Updates (``services/coworker/updates``): checking the installed
xo-space and xo-coworker against a branch, starting the runner, and reading
its progress. GitHub and the spawn are faked in the route tests; the file
comparison runs for real against a local repository; the runner runs on
throwaway installs and ports, never the live ones."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from services.git_safe import GitFailed
from utils.commands import CommandResult

SPACE_OLD, SPACE_NEW = "a" * 40, "b" * 40
COWORK_OLD = "c" * 40


class UpdateRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        from routers.cowork_agent.coworker import coworker_routers
        from services.coworker import updates

        self.updates = updates
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"QUIRQ_STATE_ROOT": str(self.base / "state")})
        env.start()
        self.addCleanup(env.stop)
        self.space_dir, self.coworker_dir = self.base / "opt" / "xo-space", self.base / "opt" / "frontend"
        self.space_dir.mkdir(parents=True)
        self.coworker_dir.mkdir(parents=True)
        for patch in (mock.patch.object(updates, "SPACE_DIR", self.space_dir),
                      mock.patch.object(updates, "COWORKER_DIR", self.coworker_dir),
                      mock.patch.object(updates, "ls_remote_heads", side_effect=self.fake_heads),
                      mock.patch.object(updates, "files_differ_from", side_effect=self.fake_differ)):
            patch.start()
            self.addCleanup(patch.stop)
        self.heads = {
            updates.SPACE_REPO: {"main": SPACE_NEW, "release/2026-12-01": "d" * 40},
            updates.COWORKER_REPO: {"main": COWORK_OLD},
        }
        #: What each install folder lacks of the branch it is compared with.
        self.changed = {self.space_dir: ["server.py", "services/new.py"], self.coworker_dir: []}
        self.compared: list[tuple[str, str, Path]] = []
        self.spawned: list[tuple[list[str], dict]] = []
        spawn = mock.patch.object(updates, "spawn_detached", side_effect=self.fake_spawn)
        spawn.start()
        self.addCleanup(spawn.stop)
        app = FastAPI()
        for router in coworker_routers:
            app.include_router(router)
        self.client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 12345))

    async def fake_heads(self, url: str) -> dict[str, str]:
        if self.heads is None:
            raise GitFailed("read the remote's branches",
                            CommandResult(argv=["git"], returncode=128, output="Could not resolve host: github.com",
                                          duration_seconds=0.1))
        return self.heads[url]

    async def fake_differ(self, url: str, branch: str, folder: Path) -> tuple[str, list[str]]:
        if self.heads is None:
            raise GitFailed("fetch", CommandResult(argv=["git"], returncode=128, output="Could not resolve host",
                                                   duration_seconds=0.1))
        self.compared.append((url, branch, folder))
        return self.heads[url][branch], self.changed[folder]

    def fake_spawn(self, argv, *, cwd=None, env=None) -> CommandResult:
        self.spawned.append((list(argv), dict(env or {})))
        return CommandResult(argv=list(argv), returncode=0, output="", duration_seconds=0.0)

    def runs(self) -> Path:
        return self.base / "state" / "updates" / "runs"

    def hold_lock(self):
        self.runs().mkdir(parents=True, exist_ok=True)
        fd = os.open(self.runs() / "lock", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.addCleanup(os.close, fd)

    def write_run(self, run_id: str, state: dict | None) -> None:
        folder = self.runs() / run_id
        folder.mkdir(parents=True)
        if state is not None:
            (folder / "state.json").write_text(json.dumps(state))

    # --- status ----------------------------------------------------------------

    def test_status_measures_each_install_against_the_branch_head(self) -> None:
        r = self.client.get("/api/coworker/updates/status")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["space"], {"branch": "main", "latest": SPACE_NEW, "changed_files": 2,
                                         "update_available": True, "branches": ["main", "release/2026-12-01"]})
        self.assertEqual(body["coworker"], {"branch": "main", "latest": COWORK_OLD, "changed_files": 0,
                                            "update_available": False, "branches": ["main"]})
        self.assertTrue(body["update_available"])
        self.assertFalse(body["running"])
        self.assertEqual(sorted(self.compared, key=str), sorted([
            (self.updates.SPACE_REPO, "main", self.space_dir),
            (self.updates.COWORKER_REPO, "main", self.coworker_dir)], key=str))

    def test_an_install_that_holds_the_branch_is_up_to_date(self) -> None:
        self.changed[self.space_dir] = []
        body = self.client.get("/api/coworker/updates/status").json()
        self.assertFalse(body["space"]["update_available"])
        self.assertFalse(body["update_available"])

    def test_status_of_another_branch(self) -> None:
        body = self.client.get("/api/coworker/updates/status",
                               params={"space_branch": "release/2026-12-01"}).json()
        self.assertEqual(body["space"]["latest"], "d" * 40)
        self.assertEqual(body["space"]["branch"], "release/2026-12-01")
        self.assertIn((self.updates.SPACE_REPO, "release/2026-12-01", self.space_dir), self.compared)

    def test_status_of_a_branch_that_does_not_exist(self) -> None:
        body = self.client.get("/api/coworker/updates/status", params={"coworker_branch": "nope"}).json()
        self.assertEqual((body["coworker"]["latest"], body["coworker"]["changed_files"]), (None, 0))
        self.assertFalse(body["coworker"]["update_available"])
        self.assertNotIn(self.updates.COWORKER_REPO, [url for url, _, _ in self.compared])

    def test_status_when_github_cannot_be_reached(self) -> None:
        self.heads = None
        r = self.client.get("/api/coworker/updates/status")
        self.assertEqual(r.status_code, 502)
        self.assertEqual(r.json()["detail"]["code"], "github_unreachable")

    def test_status_reports_a_running_update(self) -> None:
        self.hold_lock()
        self.assertTrue(self.client.get("/api/coworker/updates/status").json()["running"])

    # --- apply -----------------------------------------------------------------

    def test_apply_starts_the_runner_in_its_own_run_folder(self) -> None:
        r = self.client.post("/api/coworker/updates/apply",
                             json={"space_branch": "release/2026-12-01", "coworker_branch": "main"})
        self.assertEqual(r.status_code, 202, r.text)
        run_id = r.json()["run_id"]
        self.assertRegex(run_id, r"^\d{8}T\d{6}Z-[0-9a-f]{6}$")
        [(argv, env)] = self.spawned
        self.assertEqual(argv, ["bash", str(self.updates.RUNNER), str(self.runs() / run_id),
                                "release/2026-12-01", "main"])
        self.assertTrue(self.runs().is_dir())
        self.assertEqual(env["XO_UPDATE_SPACE_REPO"], self.updates.SPACE_REPO)
        self.assertEqual(env["XO_UPDATE_COWORK_REPO"], self.updates.COWORKER_REPO)
        self.assertNotIn("XO_UPDATE_BUILD_INFO", env)
        self.assertEqual(env["XO_UPDATE_SPACE_DIR"], str(self.space_dir))
        self.assertEqual(env["XO_UPDATE_COWORK_DIR"], str(self.coworker_dir))

    def test_apply_defaults_to_main(self) -> None:
        self.assertEqual(self.client.post("/api/coworker/updates/apply", json={}).status_code, 202)
        self.assertEqual(self.spawned[0][0][-2:], ["main", "main"])

    def test_apply_passes_reinstall_to_the_runner_only_when_asked(self) -> None:
        for sent, tail in (({"reinstall": True}, ["main", "main", "reinstall"]),
                           ({"reinstall": False}, ["main", "main"])):
            with self.subTest(sent=sent):
                self.spawned.clear()
                r = self.client.post("/api/coworker/updates/apply", json=sent)
                self.assertEqual((r.status_code, list(r.json())), (202, ["run_id"]))
                self.assertEqual(self.spawned[0][0][3:], tail)

    def test_apply_refuses_a_reinstall_that_is_not_a_boolean(self) -> None:
        r = self.client.post("/api/coworker/updates/apply", json={"reinstall": "again"})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(self.spawned, [])

    def test_apply_refuses_a_branch_the_repo_does_not_have(self) -> None:
        r = self.client.post("/api/coworker/updates/apply", json={"coworker_branch": "--upload-pack=x"})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["detail"]["code"], "unknown_branch")
        self.assertEqual(self.spawned, [])

    def test_apply_refuses_while_an_update_runs(self) -> None:
        self.hold_lock()
        r = self.client.post("/api/coworker/updates/apply", json={})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["detail"]["code"], "update_running")
        self.assertEqual(self.spawned, [])

    def test_apply_refuses_a_cross_site_request(self) -> None:
        r = self.client.post("/api/coworker/updates/apply", json={}, headers={"Origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.spawned, [])

    def test_apply_refuses_a_remote_peer(self) -> None:
        client = TestClient(self.client.app, base_url="http://localhost", client=("10.0.0.9", 12345))
        self.assertEqual(client.post("/api/coworker/updates/apply", json={}).status_code, 403)
        self.assertEqual(self.spawned, [])

    def test_apply_refuses_unknown_fields(self) -> None:
        self.assertEqual(self.client.post("/api/coworker/updates/apply", json={"branch": "main"}).status_code, 422)

    def test_apply_when_github_cannot_be_reached(self) -> None:
        self.heads = None
        self.assertEqual(self.client.post("/api/coworker/updates/apply", json={}).status_code, 502)
        self.assertEqual(self.spawned, [])

    def test_apply_reports_a_spawn_that_failed(self) -> None:
        with mock.patch.object(self.updates, "spawn_detached", return_value=CommandResult(
                argv=["bash"], returncode=-1, output="bash not found in PATH", duration_seconds=0.0)):
            r = self.client.post("/api/coworker/updates/apply", json={})
        self.assertEqual(r.status_code, 500)
        self.assertEqual(r.json()["detail"]["code"], "update_not_started")

    def test_apply_keeps_only_the_latest_runs(self) -> None:
        for i in range(12):
            self.write_run(f"20261201T0000{i:02d}Z-000000", {"phase": "ok", "message": "Updated", "at": "x"})
        self.client.post("/api/coworker/updates/apply", json={})
        # The runner creates the new run's folder; the fake spawn doesn't, so room is left for it.
        kept = sorted(p.name for p in self.runs().iterdir() if p.is_dir())
        self.assertEqual(len(kept), self.updates.KEEP_RUNS - 1)
        self.assertEqual(kept[-1], "20261201T000011Z-000000")

    # --- runs/latest -------------------------------------------------------------

    def test_latest_run_when_there_is_none(self) -> None:
        r = self.client.get("/api/coworker/updates/runs/latest")
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["detail"]["code"], "no_update_runs")

    def test_latest_run_reads_the_newest_runs_state(self) -> None:
        self.write_run("20261201T000000Z-000000", {"phase": "failed", "message": "old", "at": "x"})
        self.write_run("20261204T000000Z-000000", {"phase": "ok", "message": "Updated", "at": "y"})
        self.assertEqual(self.client.get("/api/coworker/updates/runs/latest").json(), {
            "run_id": "20261204T000000Z-000000", "phase": "ok", "message": "Updated", "at": "y"})

    def test_a_run_that_has_not_written_its_state_yet_is_starting(self) -> None:
        self.write_run("20261204T000000Z-000000", None)
        body = self.client.get("/api/coworker/updates/runs/latest").json()
        self.assertEqual(body["phase"], "starting")

    def test_a_running_phase_with_the_lock_held_is_in_progress(self) -> None:
        self.write_run("20261204T000000Z-000000", {"phase": "backend", "message": "Updating", "at": "y"})
        self.hold_lock()
        self.assertEqual(self.client.get("/api/coworker/updates/runs/latest").json()["phase"], "backend")

    def test_a_running_phase_without_the_lock_stopped_unexpectedly(self) -> None:
        self.write_run("20261204T000000Z-000000", {"phase": "backend", "message": "Updating", "at": "y"})
        body = self.client.get("/api/coworker/updates/runs/latest").json()
        self.assertEqual(body["phase"], "failed")
        self.assertIn("stopped", body["message"])
        self.assertIn("Restart the space", body["message"])


class RunnerScriptTests(unittest.TestCase):
    def test_runner_is_valid_bash_and_executable(self) -> None:
        from services.coworker.updates import RUNNER

        self.assertTrue(os.access(RUNNER, os.X_OK))
        subprocess.run(["bash", "-n", str(RUNNER)], check=True)

    def test_runner_defaults_match_the_service(self) -> None:
        """Run by hand, the runner updates the same repos and folders the service names."""
        from services.coworker import updates

        text = updates.RUNNER.read_text()
        self.assertIn(f"XO_UPDATE_SPACE_REPO:-{updates.SPACE_REPO}}}", text)
        self.assertIn(f"XO_UPDATE_COWORK_REPO:-{updates.COWORKER_REPO}}}", text)
        self.assertIn(f"XO_UPDATE_SPACE_DIR:-{updates.SPACE_DIR}}}", text)
        self.assertIn(f"XO_UPDATE_COWORK_DIR:-{updates.COWORKER_DIR}}}", text)

    def test_runner_records_nothing_about_an_install(self) -> None:
        """What an install runs is measured from its files, never written down beside them or in /opt."""
        from services.coworker import updates

        text = updates.RUNNER.read_text()
        for gone in ("BUILD_INFO", ".xo-install", "RECORD"):
            self.assertNotIn(gone, text)

    @unittest.skipUnless(shutil.which("flock"), "flock is not installed")
    def test_a_second_runner_leaves_no_run_folder(self) -> None:
        from services.coworker.updates import RUNNER

        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp)
            fd = os.open(runs / "lock", os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                done = subprocess.run(["bash", str(RUNNER), str(runs / "r2"), "main", "main"],
                                      capture_output=True, text=True, timeout=30)
            finally:
                os.close(fd)
            self.assertEqual(done.returncode, 3)
            self.assertIn("already running", done.stderr)
            self.assertFalse((runs / "r2").exists())


#: Serves the published build named in dist/current, as xo-coworker's serve.py does.
_SERVER = """import http.server, os, pathlib
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        here = pathlib.Path(__file__).parent
        if (here / "dist").is_dir():
            self.send_header("x-xo-ui-version", (here / "dist/current").read_text().split()[0])
        self.end_headers()
    do_HEAD = do_GET
    def log_message(self, *args): pass
http.server.HTTPServer(("127.0.0.1", int(os.environ["PORT"])), H).serve_forever()
"""
#: xo-coworker's tools/build/publish.py, reduced to what the runner relies on: a build already there is kept.
_PUBLISH = """import pathlib, sys
stage, version = pathlib.Path(sys.argv[1]), sys.argv[2]
if not (stage.parent / version).exists():
    stage.rename(stage.parent / version)
(stage.parent / "current").write_text(version + "\\n")
"""
_BUILD = "0123456789ab"


@unittest.skipUnless(all(map(shutil.which, ("git", "rsync", "ss", "jq", "flock", "curl", "pgrep"))),
                     "a tool the runner uses is not installed")
class ReinstallTests(unittest.TestCase):
    """The real runner on throwaway installs that already hold the branch, with
    their own ports; only the download, npm and pip are stand-ins."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.space, self.cowork = self.base / "space", self.base / "cowork"
        self.build = self.cowork / "dist" / _BUILD
        self.addCleanup(self.stop_servers)
        self.origin("space", {"server.py": _SERVER, "requirements.txt": ""})
        self.origin("cowork", {"serve.py": _SERVER, "tools/build/publish.py": _PUBLISH, ".gitignore": "dist/\n"})
        self.tool("git", f'for a; do case $a in https://*) set -- "${{@/#https:\\/\\/test/{self.base}/origin}}";; esac; done\n'
                         f'GIT_ALLOW_PROTOCOL=file exec {shutil.which("git")} "$@"')
        self.tool("npm", f'[ "$1" = run ] || exit 0\n[ ! -e {self.base}/build-fails ] || exit 1\n'
                         f'mkdir -p dist/{_BUILD}/js && echo good > dist/{_BUILD}/js/app.js && '
                         f'echo page > dist/{_BUILD}/index.html && echo {{}} > dist/{_BUILD}/.build.json && '
                         f'echo {_BUILD} > dist/current')
        python = self.space / "venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text('#!/bin/bash\n[ "$1" = -m ] || exec /usr/bin/env python3 "$@"\n')
        python.chmod(0o755)
        with socket.socket() as a, socket.socket() as b:
            a.bind(("127.0.0.1", 0))
            b.bind(("127.0.0.1", 0))
            self.ports = [a.getsockname()[1], b.getsockname()[1]]
        self.assertEqual(self.run_update()["message"], "Updated")
        self.pids = self.serving_pids()

    def origin(self, name: str, files: dict[str, str]) -> None:
        folder = self.base / "origin" / name
        for path, text in files.items():
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_text(text)
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(folder)]
        for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "one"]):
            subprocess.run(git + args, check=True, capture_output=True)

    def tool(self, name: str, body: str) -> None:
        path = self.base / "bin" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"#!/bin/bash\n{body}\n")
        path.chmod(0o755)

    def run_update(self, *extra: str) -> dict:
        run = self.base / "runs" / secrets.token_hex(4)
        env = {**os.environ, "HOME": str(self.base), "PATH": f"{self.base}/bin:{os.environ['PATH']}",
               "XO_UPDATE_SPACE_REPO": "https://test/space", "XO_UPDATE_COWORK_REPO": "https://test/cowork",
               "XO_UPDATE_SPACE_DIR": str(self.space), "XO_UPDATE_COWORK_DIR": str(self.cowork),
               "XO_UPDATE_SPACE_PORT": str(self.ports[0]), "XO_UPDATE_COWORK_PORT": str(self.ports[1]),
               "XO_UPDATE_LOG_DIR": str(self.base)}
        from services.coworker.updates import RUNNER

        subprocess.run(["bash", str(RUNNER), str(run), "main", "main", *extra], env=env, timeout=90)
        self.log = (run / "log").read_text()
        return json.loads((run / "state.json").read_text())

    def serving_pids(self) -> list[str]:
        return [(self.base / name).read_text().strip() for name in ("xo-space.pid", "xo-cowork-frontend.pid")]

    def stop_servers(self) -> None:
        for name in ("xo-space.pid", "xo-cowork-frontend.pid"):
            path = self.base / name
            if path.exists() and path.read_text().strip():
                os.kill(int(path.read_text()), signal.SIGKILL)

    def test_without_the_flag_nothing_is_installed_again(self) -> None:
        self.assertEqual(self.run_update()["message"], "Already up to date")
        self.assertEqual(self.serving_pids(), self.pids)

    def test_reinstall_restarts_both_and_refreshes_the_build(self) -> None:
        (self.build / "js" / "app.js").write_text("damaged")
        (self.build / "index.html").unlink()
        (self.build / "js" / "stray.js").write_text("left over")
        state = self.run_update("reinstall")
        self.assertEqual((state["phase"], state["message"]), ("ok", "Updated"), self.log)
        self.assertEqual((self.build / "js" / "app.js").read_text(), "good\n")
        self.assertTrue((self.build / "index.html").is_file())
        self.assertFalse((self.build / "js" / "stray.js").exists())
        self.assertEqual(sorted(p.name for p in (self.cowork / "dist").iterdir()), [_BUILD, "current"])
        for old, new in zip(self.pids, self.serving_pids()):
            self.assertNotEqual(old, new)

    def test_a_reinstall_that_cannot_build_changes_nothing(self) -> None:
        (self.base / "build-fails").touch()
        state = self.run_update("reinstall")
        self.assertEqual(state["phase"], "failed")
        self.assertIn("nothing was changed", state["message"])
        self.assertEqual(self.serving_pids(), self.pids)

    def test_a_reinstall_that_cannot_replace_the_build_leaves_it_whole(self) -> None:
        before = {p: p.read_bytes() for p in (self.cowork / "dist").rglob("*") if p.is_file()}
        self.tool("rsync", f'case "$*" in *--delete-after*) exit 20;; esac\nexec {shutil.which("rsync")} "$@"')
        state = self.run_update("reinstall")
        self.assertEqual(state["phase"], "failed")
        self.assertIn("replacing the frontend build failed", state["message"])
        self.assertEqual({p: p.read_bytes() for p in (self.cowork / "dist").rglob("*") if p.is_file()}, before)
        self.assertEqual(self.serving_pids()[1], self.pids[1])


class LsRemoteHeadsTests(unittest.TestCase):
    def test_parses_branches(self) -> None:
        from services.git_safe import parse_heads

        out = f"{SPACE_NEW}\trefs/heads/main\n{'d' * 40}\trefs/heads/release/2026-12-01\n"
        self.assertEqual(parse_heads(out), {"main": SPACE_NEW, "release/2026-12-01": "d" * 40})

    def test_refuses_anything_but_https(self) -> None:
        from services.git_safe import ls_remote_heads

        for url in ("file:///tmp/x", "ssh://git@github.com/a/b", "git@github.com:a/b", "http://github.com/a/b",
                    "-uhttps://x"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                asyncio.run(ls_remote_heads(url))

    def test_runs_hardened(self) -> None:
        from services import git_safe

        seen = {}

        async def fake_run(argv, **kwargs):
            seen.update(argv=argv, **kwargs)
            return CommandResult(argv=argv, returncode=0, output=f"{SPACE_NEW}\trefs/heads/main\n",
                                 duration_seconds=0.0)

        with mock.patch.object(git_safe, "run", side_effect=fake_run):
            heads = asyncio.run(git_safe.ls_remote_heads("https://github.com/quirq-ai/xo-space.git"))
        self.assertEqual(heads, {"main": SPACE_NEW})
        self.assertEqual(seen["argv"][-4:], ["ls-remote", "--heads", "--", "https://github.com/quirq-ai/xo-space.git"])
        self.assertIn("core.hooksPath=/dev/null", seen["argv"])
        env = seen["env"]
        self.assertEqual((env["GIT_ALLOW_PROTOCOL"], env["GIT_CONFIG_GLOBAL"], env["GIT_CONFIG_NOSYSTEM"]),
                         ("https", os.devnull, "1"))
        self.assertTrue(seen["timeout"])

    def test_a_failing_remote_raises_git_failed(self) -> None:
        from services import git_safe

        async def fake_run(argv, **kwargs):
            return CommandResult(argv=argv, returncode=128, output="fatal: unable to access", duration_seconds=0.0)

        with mock.patch.object(git_safe, "run", side_effect=fake_run), self.assertRaises(GitFailed):
            asyncio.run(git_safe.ls_remote_heads("https://github.com/quirq-ai/xo-space.git"))


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class FilesDifferTests(unittest.TestCase):
    """``git_safe.differences`` against a real local commit."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        src = self.base / "src"
        (src / "pkg").mkdir(parents=True)
        (src / "server.py").write_text("print('v2')\n")
        (src / "pkg" / "mod.py").write_text("x = 1\n")
        (src / "run.sh").write_text("#!/bin/sh\n")
        (src / "run.sh").chmod(0o755)
        (src / ".gitignore").write_text("venv/\n")
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(src)]
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "v2"]):
            subprocess.run(git + args, check=True, capture_output=True)
        self.repo = src / ".git"
        self.commit = subprocess.run(git + ["rev-parse", "HEAD"], check=True, capture_output=True,
                                     text=True).stdout.strip()
        self.install = self.base / "install"
        shutil.copytree(src, self.install, ignore=shutil.ignore_patterns(".git"))

    def differences(self) -> list[str]:
        from services.git_safe import differences

        return asyncio.run(differences(self.repo, self.commit, self.install, self.base / "index"))

    def test_an_exact_copy_has_no_differences(self) -> None:
        self.assertEqual(self.differences(), [])

    def test_files_the_commit_does_not_track_do_not_count(self) -> None:
        (self.install / "venv").mkdir()
        (self.install / "venv" / "python").write_text("binary")
        (self.install / "notes.txt").write_text("local")
        self.assertEqual(self.differences(), [])

    def test_changed_missing_and_mode_changed_files_differ(self) -> None:
        (self.install / "server.py").write_text("print('v1')\n")
        (self.install / "pkg" / "mod.py").unlink()
        (self.install / "run.sh").chmod(0o644)
        self.assertEqual(sorted(self.differences()), ["pkg/mod.py", "run.sh", "server.py"])

    def test_same_size_and_time_but_other_content_differs(self) -> None:
        """A fresh index has no stat data to trust, so content is always hashed."""
        path = self.install / "server.py"
        stat = path.stat()
        path.write_text("print('v9')\n")
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertEqual(self.differences(), ["server.py"])

    def test_refuses_anything_but_https(self) -> None:
        from services.git_safe import files_differ_from

        for url in ("file:///tmp/x", "ssh://git@github.com/a/b", "-uhttps://x"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                asyncio.run(files_differ_from(url, "main", self.install))

    def test_fetches_only_trees_hardened_and_raises_when_it_cannot(self) -> None:
        from services import git_safe

        seen = []

        async def fake_run(argv, **kwargs):
            seen.append((argv, kwargs["env"]))
            ok = "fetch" not in argv
            return CommandResult(argv=argv, returncode=0 if ok else 128, output="" if ok else "fatal: unable",
                                 duration_seconds=0.0)

        with mock.patch.object(git_safe, "run", side_effect=fake_run), self.assertRaises(GitFailed):
            asyncio.run(git_safe.files_differ_from("https://github.com/quirq-ai/xo-space.git", "main", self.install))
        argv, env = seen[-1]
        self.assertIn("--filter=blob:none", argv)
        self.assertEqual(argv[-3:], ["--", "https://github.com/quirq-ai/xo-space.git", "refs/heads/main"])
        self.assertIn("core.hooksPath=/dev/null", argv)
        self.assertEqual((env["GIT_ALLOW_PROTOCOL"], env["GIT_CONFIG_GLOBAL"], env["GIT_CONFIG_NOSYSTEM"]),
                         ("https", os.devnull, "1"))


if __name__ == "__main__":
    unittest.main()
