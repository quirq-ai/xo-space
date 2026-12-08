"""Changes remains readable when the platform cannot safely supply edit hashes."""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services.project_files import changes, edits
from services.project_files.address import version_of
from utils.commands import run_sync


def change(path="file.txt", *, status="modified", mode="100644"):
    return changes.Change(status=status, path=path, old_path=None, old_mode="100644", new_mode=mode,
                          old_blob="0" * 40, new_blob="1" * 40)


class OptionalVersionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.file = self.folder / "file.txt"
        self.file.write_bytes(b"current bytes\n")

    def test_without_nofollow_neither_hash_helper_opens_even_an_ordinary_file(self):
        with patch.object(os, "O_NOFOLLOW", None, create=True), patch.object(os, "open") as opened:
            self.assertIsNone(changes._version(self.folder, change()))
            self.assertIsNone(edits._current_version(self.file))
        opened.assert_not_called()

    def test_symlink_target_is_never_read_to_supply_a_version(self):
        target = self.folder / "outside-secret.txt"
        target.write_bytes(b"must not read this target")
        link = self.folder / "link.txt"
        try:
            link.symlink_to(target)
        except OSError as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        with patch.object(os, "read") as read:
            self.assertIsNone(changes._version(self.folder, change("link.txt")))
            self.assertIsNone(edits._current_version(link))
        read.assert_not_called()
        # Even when a listing raced and still calls it an ordinary file,
        # unsupported no-follow must not be replaced by a following open.
        with patch.object(os, "O_NOFOLLOW", None, create=True), patch.object(os, "open") as opened:
            self.assertIsNone(changes._version(self.folder, change("link.txt")))
            self.assertIsNone(edits._current_version(link))
        opened.assert_not_called()

    @unittest.skipUnless(getattr(os, "O_NOFOLLOW", None), "safe no-follow opens unavailable")
    def test_supported_platform_keeps_regular_file_hashes(self):
        expected = version_of(self.file.read_bytes())
        self.assertEqual(changes._version(self.folder, change()), expected)
        self.assertEqual(edits._current_version(self.file), expected)

    def test_deleted_link_and_submodule_changes_never_open_files(self):
        with patch.object(os, "open") as opened:
            for item in (change(status="deleted"), change(mode=changes.SYMLINK),
                         change(mode=changes.GITLINK), change(mode=changes.ABSENT)):
                self.assertIsNone(changes._version(self.folder, item))
        opened.assert_not_called()


@unittest.skipUnless(shutil.which("git"), "Git is unavailable")
class ChangesPortableCloneTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.projects = self.base / "projects"
        self.projects.mkdir()
        self.seed = self.base / "seed"
        self.seed.mkdir()
        empty_config = self.base / "gitconfig"
        empty_config.write_text("", encoding="utf-8")
        env = patch.dict(os.environ, {"XO_PROJECTS_ROOT": str(self.projects),
                                     "QUIRQ_STATE_ROOT": str(self.base / "state"),
                                     "GIT_CONFIG_GLOBAL": str(empty_config), "GIT_CONFIG_NOSYSTEM": "1",
                                     "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.test",
                                     "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.test"})
        env.start()
        self.addCleanup(env.stop)
        self.git(self.seed, "init", "-q", "-b", "main")
        (self.seed / "file.txt").write_bytes(b"original\n")
        self.git(self.seed, "add", "file.txt")
        self.git(self.seed, "commit", "-q", "-m", "initial")
        self.project = self.projects / "demo"
        self.git(self.projects, "clone", "-q", "--no-hardlinks", str(self.seed), str(self.project))
        # Local Space metadata must remain outside the clone's change list.
        exclude = self.project / ".git" / "info" / "exclude"
        with exclude.open("a", encoding="utf-8") as handle:
            handle.write("\n.xo/\n")
        metadata = self.project / ".xo"
        metadata.mkdir()
        (metadata / "project.json").write_text('{"local":true}', encoding="utf-8")

    def git(self, cwd, *args):
        result = run_sync(["git", "-c", "core.autocrlf=false", *args], cwd=cwd, timeout=20,
                          log_output=False)
        self.assertTrue(result.ok, result.output)
        return result.output

    async def test_fresh_clone_and_real_changes_work_without_optional_edit_hashes(self):
        with patch.object(os, "O_NOFOLLOW", None, create=True):
            clean = await changes.changes("demo")
            self.assertEqual(clean["files"], [])
            (self.project / "file.txt").write_bytes(b"updated\n")
            (self.project / "new.txt").write_bytes(b"new file\n")
            changed = await changes.changes("demo")
        found = {item["path"]: item for item in changed["files"]}
        self.assertEqual(set(found), {"file.txt", "new.txt"})
        self.assertIsNone(found["file.txt"]["version"])
        self.assertIsNone(found["new.txt"]["version"])
        self.assertIn("+updated", found["file.txt"]["patch"])
        self.assertIn("+new file", found["new.txt"]["patch"])
        self.assertEqual(self.git(self.project, "status", "--porcelain").splitlines(),
                         [" M file.txt", "?? new.txt"])


if __name__ == "__main__":
    unittest.main()
