"""The previewer's version picker: the /file-history + /file?commit= backend.

These tests drive services.cowork_agent.file_history against real git
repositories under a throwaway XO_PROJECTS_ROOT — the parsing is only worth
trusting against actual ``git log --follow`` / ``git show`` output.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Test Author",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test Author",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    # A developer's own gitconfig (commit.gpgsign, hooks) must not reach the fixture.
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True
    )


@unittest.skipIf(shutil.which("git") is None, "git is not installed")
class RepoFixture(unittest.TestCase):
    """A throwaway XO_PROJECTS_ROOT to build real git repos in."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._old_root = os.environ.get("XO_PROJECTS_ROOT")
        os.environ["XO_PROJECTS_ROOT"] = str(self.root)

    def tearDown(self) -> None:
        if self._old_root is None:
            os.environ.pop("XO_PROJECTS_ROOT", None)
        else:
            os.environ["XO_PROJECTS_ROOT"] = self._old_root
        self._tmp.cleanup()

    def make_project(self, name: str, *, repo: bool) -> Path:
        project = self.root / name
        project.mkdir()
        if repo:
            git(project, "init", "-q")
        return project

    def commit_file(self, project: Path, name: str, content: str, msg: str) -> str:
        (project / name).write_text(content, encoding="utf-8")
        git(project, "add", name)
        git(project, "commit", "-q", "-m", msg)
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=project, env=GIT_ENV,
            check=True, capture_output=True, text=True,
        )
        return proc.stdout.strip()


class FileGitHistoryTests(RepoFixture):
    def test_commits_come_back_newest_first_with_counts(self) -> None:
        from services.cowork_agent.file_history import file_git_history

        project = self.make_project("demo", repo=True)
        self.commit_file(project, "notes.md", "one\n", "first: add notes")
        self.commit_file(
            project, "notes.md", "one\ntwo\nthree\n", "second: grow notes"
        )

        out = file_git_history("demo", "notes.md")
        self.assertIsNotNone(out)
        self.assertTrue(out["is_repo"])
        self.assertEqual(
            [c["subject"] for c in out["items"]],
            ["second: grow notes", "first: add notes"],
        )
        newest = out["items"][0]
        self.assertEqual(newest["author"], "Test Author")
        self.assertEqual(newest["additions"], 2)
        self.assertEqual(newest["deletions"], 0)
        self.assertEqual(newest["short_hash"], newest["hash"][:9])
        self.assertTrue(newest["date"])  # ISO author date

    def test_follow_survives_a_rename(self) -> None:
        from services.cowork_agent.file_history import file_git_history

        project = self.make_project("demo", repo=True)
        self.commit_file(project, "old.md", "body\n", "add old")
        git(project, "mv", "old.md", "new.md")
        git(project, "commit", "-q", "-m", "rename to new")

        out = file_git_history("demo", "new.md")
        self.assertEqual(
            [c["subject"] for c in out["items"]],
            ["rename to new", "add old"],
        )

    def test_history_items_carry_the_path_at_each_commit(self) -> None:
        from services.cowork_agent.file_history import file_git_history

        project = self.make_project("demo", repo=True)
        self.commit_file(project, "old.md", "body\n", "add old")
        git(project, "mv", "old.md", "new.md")
        (project / "new.md").write_text("body\nmore\n", encoding="utf-8")
        git(project, "add", "new.md")
        git(project, "commit", "-q", "-m", "rename and grow")

        out = file_git_history("demo", "new.md")
        by_subject = {c["subject"]: c for c in out["items"]}
        self.assertEqual(by_subject["rename and grow"]["path"], "new.md")
        self.assertEqual(by_subject["add old"]["path"], "old.md")

    def test_projects_without_a_repo_report_is_repo_false(self) -> None:
        from services.cowork_agent.file_history import file_git_history

        project = self.make_project("plain", repo=False)
        (project / "readme.md").write_text("hello\n", encoding="utf-8")

        out = file_git_history("plain", "readme.md")
        self.assertIsNotNone(out)
        self.assertFalse(out["is_repo"])
        self.assertEqual(out["items"], [])

    def test_a_repo_enclosing_the_project_root_does_not_leak(self) -> None:
        # The projects root itself is a repo, the project is not: rev-parse
        # walks up and finds the outer repo, whose history was never part of
        # the project's address space. That must read as "no repository".
        from services.cowork_agent.file_history import file_git_history

        git(self.root, "init", "-q")
        project = self.make_project("inner", repo=False)
        (project / "file.md").write_text("x\n", encoding="utf-8")

        out = file_git_history("inner", "file.md")
        self.assertFalse(out["is_repo"])
        self.assertEqual(out["items"], [])

    def test_a_file_folders_deep_has_its_history(self) -> None:
        # git looks for the repository up to the project, not only up to the
        # file's own folder's parent.
        from services.cowork_agent.file_history import file_git_history, read_file_at_commit

        project = self.make_project("demo", repo=True)
        (project / "src" / "deep").mkdir(parents=True)
        first = self.commit_file(project, "src/deep/notes.md", "one\n", "first")
        self.commit_file(project, "src/deep/notes.md", "one\ntwo\n", "second")

        out = file_git_history("demo", "src/deep/notes.md")
        self.assertTrue(out["is_repo"])
        self.assertEqual([i["subject"] for i in out["items"]], ["second", "first"])
        self.assertEqual(read_file_at_commit("demo", "src/deep/notes.md", first)["content"], "one\n")

    def test_untracked_file_in_a_repo_has_no_commits(self) -> None:
        from services.cowork_agent.file_history import file_git_history

        project = self.make_project("demo", repo=True)
        (project / "loose.md").write_text("x\n", encoding="utf-8")

        out = file_git_history("demo", "loose.md")
        self.assertTrue(out["is_repo"])
        self.assertEqual(out["items"], [])

    def test_missing_file_is_none_and_traversal_raises(self) -> None:
        from services.cowork_agent.file_history import file_git_history

        self.make_project("demo", repo=True)
        self.assertIsNone(file_git_history("demo", "absent.md"))
        with self.assertRaises(ValueError):
            file_git_history("demo", "../demo/notes.md")

    def test_limit_caps_the_log(self) -> None:
        from services.cowork_agent.file_history import file_git_history

        project = self.make_project("demo", repo=True)
        for i in range(4):
            self.commit_file(project, "notes.md", f"rev {i}\n", f"rev {i}")

        out = file_git_history("demo", "notes.md", limit=2)
        self.assertEqual(len(out["items"]), 2)
        self.assertEqual(out["items"][0]["subject"], "rev 3")


class ReadFileAtCommitTests(RepoFixture):
    def test_content_is_the_file_as_that_commit_left_it(self) -> None:
        from services.cowork_agent.file_history import read_file_at_commit

        project = self.make_project("demo", repo=True)
        first = self.commit_file(project, "notes.md", "one\n", "first")
        self.commit_file(project, "notes.md", "one\ntwo\n", "second")

        out = read_file_at_commit("demo", "notes.md", first)
        self.assertTrue(out["is_repo"])
        self.assertEqual(out["content"], "one\n")
        self.assertEqual(out["name"], "notes.md")
        self.assertFalse(out["truncated"])

    def test_commit_path_reaches_a_pre_rename_version(self) -> None:
        from services.cowork_agent.file_history import read_file_at_commit

        project = self.make_project("demo", repo=True)
        first = self.commit_file(project, "old.md", "body\n", "add old")
        git(project, "mv", "old.md", "new.md")
        git(project, "commit", "-q", "-m", "rename")

        out = read_file_at_commit("demo", "new.md", first, commit_path="old.md")
        self.assertEqual(out["content"], "body\n")
        self.assertEqual(out["name"], "old.md")

    def test_unknown_commit_reports_no_content_not_an_error(self) -> None:
        from services.cowork_agent.file_history import read_file_at_commit

        project = self.make_project("demo", repo=True)
        self.commit_file(project, "notes.md", "x\n", "only")

        out = read_file_at_commit("demo", "notes.md", "deadbeef")
        self.assertTrue(out["is_repo"])
        self.assertIsNone(out["content"])

    def test_non_repo_project_reports_is_repo_false(self) -> None:
        from services.cowork_agent.file_history import read_file_at_commit

        project = self.make_project("plain", repo=False)
        (project / "a.md").write_text("x\n", encoding="utf-8")

        out = read_file_at_commit("plain", "a.md", "abcd1234")
        self.assertFalse(out["is_repo"])
        self.assertIsNone(out["content"])

    def test_malformed_commit_and_commit_path_raise(self) -> None:
        from services.cowork_agent.file_history import read_file_at_commit

        project = self.make_project("demo", repo=True)
        head = self.commit_file(project, "notes.md", "x\n", "only")

        for bad_commit in ("", "HEAD", "main", "abc$", "--all"):
            with self.assertRaises(ValueError):
                read_file_at_commit("demo", "notes.md", bad_commit)
        for bad_path in ("", "/etc/passwd", "../notes.md", "-oops", "a//b"):
            with self.assertRaises(ValueError):
                read_file_at_commit("demo", "notes.md", head, commit_path=bad_path)

    def test_oversized_version_is_truncated(self) -> None:
        from services.cowork_agent.file_history import read_file_at_commit

        project = self.make_project("demo", repo=True)
        body = "".join(f"line {i}\n" for i in range(200))
        head = self.commit_file(project, "big.md", body, "big")

        out = read_file_at_commit("demo", "big.md", head, max_chars=100)
        self.assertTrue(out["truncated"])
        self.assertEqual(out["content"], body[:100])


if __name__ == "__main__":
    unittest.main()
