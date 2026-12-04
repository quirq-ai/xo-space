"""Skills from a GitHub repo: preview (a faked shallow clone, no network),
then install from that same clone (``skill_sources``)."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from services import git_clone
from services.cowork_agent import skill_installer, skill_inventory, skill_sources
from services.cowork_agent.skill_inventory import Runtime
from services.errors import ServiceError
from utils.commands import CommandResult


def write_skill(root: Path, folder: str) -> Path:
    path = root / folder
    path.mkdir(parents=True, exist_ok=True)
    (path / "SKILL.md").write_text(f"---\nname: {folder}\ndescription: Does {folder}.\n---\n")
    return path


class ParseRepoTests(unittest.TestCase):
    def test_short_names_and_github_urls(self) -> None:
        self.assertEqual(skill_sources.parse_repo("owner/repo"), ("owner/repo", None, None))
        self.assertEqual(skill_sources.parse_repo("https://github.com/owner/repo.git"), ("owner/repo", None, None))
        self.assertEqual(skill_sources.parse_repo("https://github.com/o/r/tree/main/skills/x"), ("o/r", "main", "skills/x"))
        self.assertEqual(skill_sources.parse_repo("o/r", "v1"), ("o/r", "v1", None))

    def test_anything_else_is_refused(self) -> None:
        for repo, ref in (("https://gitlab.com/o/r", None), ("http://github.com/o/r", None), ("o/r/x", None),
                          ("file:///etc", None), ("o/r", "--upload-pack=x"), ("o/r", "a/../b"),
                          ("https://github.com/o/r/tree/main/../..", None), ("o/..", None)):
            with self.subTest(repo=repo, ref=ref), self.assertRaises(ServiceError) as refused:
                skill_sources.parse_repo(repo, ref)
            self.assertEqual(refused.exception.code, "invalid_repo")


class _Sandbox(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.project = self.home / "project"
        self.project.mkdir()
        env = patch.dict(os.environ, {"HOME": str(self.home), "QUIRQ_STATE_ROOT": str(self.home / ".quirq")})
        env.start()
        self.addCleanup(env.stop)
        self.runtimes = [Runtime("one", "One", True, lambda p: [*([(p / ".one", "project")] if p else []),
                                                                (self.home / ".one" / "skills", "user")])]
        for target, name, value in ((skill_inventory, "runtimes", self.runtimes),
                                    (skill_installer, "GLOBAL_SKILLS_DIR", self.home / ".agents" / "skills"),
                                    (skill_installer, "all_agents", [])):
            patcher = patch.object(target, name, return_value=value) if callable(getattr(target, name)) \
                else patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.argv: list[str] = []

    def fake_clone(self, build, ok: bool = True):
        async def run_git_clone(argv, *, cwd, env, **_kw):
            self.argv, self.env = argv, env
            if ok:
                build(Path(argv[-1]))
                return git_clone.GitCloneResult(returncode=0, stderr_tail=[])
            return git_clone.GitCloneResult(returncode=128, stderr_tail=["remote: Repository not found."])
        return patch.multiple(
            skill_sources.git_clone, run_git_clone=run_git_clone,
            clone_options=AsyncMock(return_value=(["-c", "core.hooksPath=/dev/null"], {}, [])))

    def preview(self, build, repo: str = "owner/repo", ok: bool = True) -> dict:
        head = AsyncMock(return_value=CommandResult(argv=[], returncode=0, output="abc123\n", duration_seconds=0))
        with self.fake_clone(build, ok), patch.object(skill_sources, "git", head):
            return asyncio.run(skill_sources.preview(repo))


def two_skills(clone: Path) -> None:
    write_skill(clone / "skills", "alpha")
    beta = write_skill(clone / "skills", "beta")
    (beta / "run.sh").write_text("echo hi\n")
    write_skill(clone / "a" / "b" / "c", "too-deep")
    (clone / ".git").mkdir(parents=True, exist_ok=True)


class PreviewTests(_Sandbox):
    def test_a_preview_lists_the_repos_skills_pinned_to_a_commit(self) -> None:
        out = self.preview(two_skills)
        self.assertEqual((out["repo"], out["commit"]), ("owner/repo", "abc123"))
        self.assertEqual([(s["name"], s["path"], s["has_scripts"]) for s in out["skills"]],
                         [("alpha", "skills/alpha", False), ("beta", "skills/beta", True)])
        self.assertIn("--depth", self.argv)
        self.assertIn("--no-recurse-submodules", self.argv)
        self.assertEqual(self.argv[-2], "https://github.com/owner/repo.git")
        self.assertEqual(self.env["GIT_LFS_SKIP_SMUDGE"], "1")

    def test_a_failed_clone_or_a_repo_without_skills_leaves_nothing_behind(self) -> None:
        with self.assertRaises(ServiceError) as failed:
            self.preview(two_skills, ok=False)
        self.assertEqual((failed.exception.code, failed.exception.status), ("repo_not_found_or_private", 404))
        with self.assertRaises(ServiceError) as empty:
            self.preview(lambda clone: (clone / "README.md").parent.mkdir(parents=True))
        self.assertEqual(empty.exception.code, "no_skills")
        self.assertEqual(list(skill_sources.previews_dir().iterdir()), [])

    def test_a_skill_linking_outside_itself_is_flagged(self) -> None:
        def build(clone: Path) -> None:
            bad = write_skill(clone, "bad")
            (bad / "secret").symlink_to("/etc/passwd")
        skill = self.preview(build)["skills"][0]
        self.assertEqual([p["code"] for p in skill["problems"]], ["unsafe_link"])


class InstallTests(_Sandbox):
    def install(self, preview_id: str, names: list[str], project: Path | None = None, replace: bool = False) -> dict:
        return asyncio.run(skill_sources.install(preview_id, names, project, replace))

    def test_install_copies_from_the_preview_links_and_records_the_source(self) -> None:
        preview = self.preview(two_skills)
        out = self.install(preview["preview_id"], ["beta"], self.project)
        target = self.project / ".agents" / "skills" / "beta"
        self.assertTrue((target / "run.sh").is_file())
        self.assertEqual(out["installed"], [{"name": "beta", "path": ".agents/skills/beta", "links": {"one": "linked"}}])
        self.assertTrue((self.project / ".one" / "beta").is_symlink())
        row = skill_inventory.listing("p", self.project)["skills"][0]
        self.assertEqual((row["name"], row["source"]), ("beta", {"repo": "owner/repo", "commit": "abc123"}))
        with self.assertRaises(ServiceError) as gone:      # a preview is used once
            self.install(preview["preview_id"], ["alpha"], self.project)
        self.assertEqual(gone.exception.code, "preview_expired")

    def test_an_existing_skill_is_replaced_only_when_asked(self) -> None:
        first = self.preview(two_skills)
        self.install(first["preview_id"], ["alpha"])
        self.assertTrue((self.home / ".agents" / "skills" / "alpha" / "SKILL.md").is_file())
        second = self.preview(two_skills)
        with self.assertRaises(ServiceError) as exists:
            self.install(second["preview_id"], ["alpha"])
        self.assertEqual((exists.exception.code, exists.exception.status), ("skill_exists", 409))
        self.assertEqual(self.install(second["preview_id"], ["alpha"], replace=True)["installed"][0]["name"], "alpha")

    def test_unknown_names_and_expired_previews_are_refused(self) -> None:
        preview = self.preview(two_skills)
        with self.assertRaises(ServiceError) as unknown:
            self.install(preview["preview_id"], ["too-deep"])
        self.assertEqual(unknown.exception.code, "unknown_skill")
        meta = skill_sources.previews_dir() / preview["preview_id"] / "preview.json"
        data = json.loads(meta.read_text())
        meta.write_text(json.dumps({**data, "expires_at": time.time() - 1}))
        with self.assertRaises(ServiceError) as expired:
            self.install(preview["preview_id"], ["alpha"])
        self.assertEqual(expired.exception.code, "preview_expired")
        for bad in ("../x", ""):
            with self.subTest(bad=bad), self.assertRaises(ServiceError):
                self.install(bad, ["alpha"])


if __name__ == "__main__":
    unittest.main()
