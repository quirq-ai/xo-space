"""A project's skills as its runtimes load them, linking a skill into each
runtime, and catalog installs into a project (``GET
/api/xo-projects/{project_id}/skills``, ``skill_installer``,
``skill_catalog``)."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from routers.cowork_agent.skills import router
from services.cowork_agent import skill_catalog, skill_installer, skill_inventory
from services.cowork_agent.skill_inventory import Runtime
from utils.commands import CommandResult


def write_skill(root: Path, folder: str, text: str | None = None) -> Path:
    path = root / folder
    path.mkdir(parents=True, exist_ok=True)
    (path / "SKILL.md").write_text(text if text is not None else
                                   f"---\nname: {folder}\ndescription: Does {folder}.\n---\nBody\n")
    return path


class _Sandbox(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.home = base / "home"
        self.project = self.home / "projects" / "demo"
        self.project.mkdir(parents=True)
        env = patch.dict(os.environ, {"HOME": str(self.home), "QUIRQ_STATE_ROOT": str(self.home / ".quirq"),
                                      "XO_PROJECTS_ROOT": str(self.home / "projects")})
        env.start()
        self.addCleanup(env.stop)
        self.one = self.home / ".one"
        self.two = self.home / ".two"
        # "one" reads .one-skills in the project and ~/.one/skills; "two" is
        # a runtime with no skill_roots, read at <home>/skills only.
        self.runtimes = [
            Runtime("one", "One", True, lambda p: [*([(p / ".one-skills", "project")] if p else []),
                                                     (self.one / "skills", "user")]),
            Runtime("two", "two", False, lambda _p: [(self.two / "skills", "user")]),
        ]
        found = patch.object(skill_inventory, "runtimes", return_value=self.runtimes)
        found.start()
        self.addCleanup(found.stop)

    def listing(self) -> dict:
        return skill_inventory.listing("demo", self.project)


class ListingTests(_Sandbox):
    def test_rows_merge_by_name_and_level_and_list_each_runtime_once(self) -> None:
        write_skill(self.one / "skills", "shared")
        write_skill(self.two / "skills", "shared")
        write_skill(self.project / ".one-skills", "local")
        write_skill(self.one / "skills", ".hidden")
        out = self.listing()
        self.assertEqual(out["runtimes"], [{"id": "one", "label": "One", "project_skills": True},
                                           {"id": "two", "label": "two", "project_skills": False}])
        self.assertEqual([(r["name"], r["level"]) for r in out["skills"]], [("local", "project"), ("shared", "user")])
        local, shared = out["skills"]
        self.assertEqual(local["seen_by"], [{"runtime": "one", "path": ".one-skills/local/SKILL.md"}])
        self.assertEqual(shared["seen_by"], [{"runtime": "one", "path": "~/.one/skills/shared/SKILL.md"},
                                             {"runtime": "two", "path": "~/.two/skills/shared/SKILL.md"}])
        self.assertEqual((shared["description"], shared["source"], shared["problems"]), ("Does shared.", None, []))
        self.assertEqual((out["problems"], out["truncated"]), ([], False))

    def test_bad_skills_are_listed_with_their_problems(self) -> None:
        root = self.one / "skills"
        write_skill(root, "plain", "no front matter here\n")
        write_skill(root, "renamed", "---\nname: other\n---\n")
        write_skill(root, "broken-yaml", "---\nname: [unclosed\n---\n")
        (root / "gone").symlink_to(self.home / "nowhere")
        out = self.listing()
        codes = {r["name"]: [p["code"] for p in r["problems"]] for r in out["skills"]}
        self.assertEqual(codes, {"broken-yaml": ["bad_front_matter"], "other": ["no_description", "name_mismatch"],
                                 "plain": ["bad_front_matter"]})
        self.assertEqual([(p["code"], p["root"]) for p in out["problems"]], [("broken_link", "~/.one/skills")])

    def test_bounds_mark_the_listing_truncated(self) -> None:
        for i in range(3):
            write_skill(self.one / "skills", f"s{i}")
        with patch.object(skill_inventory, "MAX_PER_ROOT", 2):
            out = self.listing()
        self.assertEqual([r["name"] for r in out["skills"]], ["s0", "s1"])
        self.assertTrue(out["truncated"])

    def test_an_oversized_skill_file_reads_its_start(self) -> None:
        write_skill(self.one / "skills", "big", "---\nname: big\ndescription: Big.\n---\n" + "x" * 70_000)
        row = self.listing()["skills"][0]
        self.assertEqual((row["description"], [p["code"] for p in row["problems"]]), ("Big.", ["too_large"]))

    def test_source_is_shown_for_a_skill_installed_from_github(self) -> None:
        folder = write_skill(self.one / "skills", "fetched")
        skill_inventory.sources_file().parent.mkdir(parents=True)
        skill_inventory.sources_file().write_text(
            '{"%s": {"repo": "o/r", "commit": "abc", "installed_at": "t"}}' % os.path.realpath(folder))
        self.assertEqual(self.listing()["skills"][0]["source"], {"repo": "o/r", "commit": "abc"})


class RuntimesTests(unittest.TestCase):
    def test_installed_runtimes_with_and_without_the_capability(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "a").mkdir()
            (home / "b").mkdir()
            manifests = [SimpleNamespace(name="a", home_dir=home / "a"), SimpleNamespace(name="b", home_dir=home / "b"),
                         SimpleNamespace(name="c", home_dir=home / "c")]
            module = SimpleNamespace(LABEL="Runtime A", roots=lambda p: [(p / ".a", "project")])
            with patch.object(skill_inventory, "all_agents", return_value=manifests), \
                 patch.object(skill_inventory, "try_load_capability",
                              side_effect=lambda cap, agent: module if agent == "a" else None):
                found = skill_inventory.runtimes()
        self.assertEqual([(r.id, r.label, r.project_skills) for r in found], [("a", "Runtime A", True), ("b", "b", False)])
        self.assertEqual(found[1].roots(None), [(home / "b" / "skills", "user")])

    def test_the_shipped_adapters_name_their_folders(self) -> None:
        from services.cowork_agent.adapters.claude_code import skill_roots as claude
        from services.cowork_agent.adapters.codex import skill_roots as codex

        project = Path("/p")
        self.assertEqual(claude.roots(project)[0], (project / ".claude" / "skills", "project"))
        self.assertEqual(codex.roots(project)[0], (project / ".agents" / "skills", "project"))
        self.assertIn((Path.home() / ".agents" / "skills", "user"), codex.roots(None))
        self.assertEqual({level for _root, level in codex.roots(None)}, {"user", "system"})

    def test_antigravity_and_grok_name_their_folders(self) -> None:
        from services.cowork_agent.adapters.antigravity import skill_roots as agy
        from services.cowork_agent.adapters.grok_build import skill_roots as grok

        project = Path("/p")
        self.assertEqual(agy.roots(project)[:2], [(project / ".agents" / "skills", "project"),
                                                  (project / ".agent" / "skills", "project")])
        self.assertIn((Path.home() / ".gemini" / "config" / "skills", "user"), agy.roots(None))
        self.assertEqual(grok.roots(project)[:2], [(project / ".grok" / "skills", "project"),
                                                   (project / ".claude" / "skills", "project")])
        with patch.dict(os.environ, {"GROK_HOME": "/g"}):
            self.assertEqual(grok.roots(None), [(Path("/g/skills"), "user")])


class RouteTests(_Sandbox):
    def request(self, method: str, url: str, **kw) -> httpx.Response:
        app = FastAPI()
        app.include_router(router)

        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
                return await client.request(method, url, **kw)
        return asyncio.run(go())

    def test_the_route_lists_a_project_and_404s_an_unknown_one(self) -> None:
        write_skill(self.project / ".one-skills", "local")
        ok = self.request("GET", "/api/xo-projects/demo/skills")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual((ok.json()["project"], ok.json()["skills"][0]["name"]), ("demo", "local"))
        missing = self.request("GET", "/api/xo-projects/nope/skills")
        self.assertEqual((missing.status_code, missing.json()["detail"]["code"]), (404, "project_not_found"))

    def test_install_takes_one_source(self) -> None:
        for body in ({}, {"name": "x", "preview_id": "y", "skills": ["a"]}, {"preview_id": "y"}):
            with self.subTest(body=body):
                self.assertEqual(self.request("POST", "/api/skills/install", json=body).status_code, 422)

    def test_a_global_only_catalog_entry_refuses_a_project(self) -> None:
        entry = skill_catalog._normalize({"name": "g", "command": ["true"]})
        with patch.object(skill_catalog, "load_catalog", return_value={"g": entry}):
            response = self.request("POST", "/api/skills/install", json={"name": "g", "project": "demo"})
        self.assertEqual((response.status_code, response.json()["detail"]["code"]), (409, "scope_unsupported"))


class LinkTests(_Sandbox):
    def test_a_project_skill_is_linked_into_each_runtime_that_has_a_project_folder(self) -> None:
        write_skill(self.project / ".agents" / "skills", "tool")
        outcomes = skill_installer.link_project_skill(self.project, "tool")
        self.assertEqual(outcomes, {"one": "linked", "two": "not_linked"})
        link = self.project / ".one-skills" / "tool"
        self.assertEqual(os.readlink(link), "../.agents/skills/tool")
        self.assertEqual(skill_installer.link_project_skill(self.project, "tool")["one"], "already_installed")
        row = next(r for r in self.listing()["skills"] if r["name"] == "tool")
        self.assertEqual(row["seen_by"], [{"runtime": "one", "path": ".one-skills/tool/SKILL.md"}])

    def test_another_skill_of_the_same_name_is_a_conflict(self) -> None:
        write_skill(self.project / ".agents" / "skills", "tool")
        write_skill(self.project / ".one-skills", "tool")
        self.assertEqual(skill_installer.link_project_skill(self.project, "tool")["one"], "conflict")

    def test_a_runtime_reading_the_copy_itself_needs_no_link(self) -> None:
        self.runtimes[0] = Runtime("one", "One", True, lambda p: [(p / ".agents" / "skills", "project")])
        write_skill(self.project / ".agents" / "skills", "tool")
        self.assertEqual(skill_installer.link_project_skill(self.project, "tool")["one"], "already_installed")

    def test_a_runtime_that_already_sees_the_link_made_for_another_gets_none(self) -> None:
        self.runtimes[1] = Runtime("two", "Two", True, lambda p: [(p / ".two-skills", "project"),
                                                                  (p / ".one-skills", "project")])
        write_skill(self.project / ".agents" / "skills", "tool")
        self.assertEqual(skill_installer.link_project_skill(self.project, "tool"),
                         {"one": "linked", "two": "already_installed"})
        self.assertFalse((self.project / ".two-skills").exists())

    def test_a_global_skill_is_linked_only_where_the_runtime_does_not_read_the_shared_folder(self) -> None:
        shared = self.home / ".agents" / "skills"
        write_skill(shared, "tool")
        self.one.mkdir()
        self.two.mkdir()
        self.runtimes.append(Runtime("three", "Three", True, lambda _p: [(shared, "user")]))
        (self.home / ".three").mkdir()
        manifests = [SimpleNamespace(name=n, home_dir=self.home / f".{n}") for n in ("one", "two", "three", "four")]
        with patch.object(skill_installer, "GLOBAL_SKILLS_DIR", shared), \
             patch.object(skill_installer, "all_agents", return_value=manifests):
            outcomes = skill_installer.link_global_skill("tool")
        self.assertEqual(outcomes, {"one": "linked", "two": "linked", "three": "already_installed", "four": "no_home"})
        self.assertEqual(os.readlink(self.one / "skills" / "tool"), "../../.agents/skills/tool")

    def test_copy_refuses_a_link_out_of_the_skill_and_replaces_only_when_asked(self) -> None:
        source = write_skill(self.home / "src", "tool")
        (source / "inner").symlink_to("SKILL.md")
        target = self.project / ".agents" / "skills" / "tool"
        skill_installer.copy_skill(source, target, replace=False)
        self.assertTrue((target / "inner").is_symlink())
        with self.assertRaises(FileExistsError):
            skill_installer.copy_skill(source, target, replace=False)
        skill_installer.copy_skill(source, target, replace=True)
        (source / "escape").symlink_to(self.home)
        with self.assertRaises(skill_installer.SkillCopyRefused) as refused:
            skill_installer.copy_skill(source, target, replace=True)
        self.assertEqual(refused.exception.code, "unsafe_link")
        self.assertFalse((target / "escape").exists())


class CatalogScopeTests(_Sandbox):
    def test_entries_declare_scopes_and_skills(self) -> None:
        entry = skill_catalog._normalize({"name": "x", "command": ["true"]})
        self.assertEqual((entry["scopes"], entry["skills"]), (["global"], []))
        both = skill_catalog._normalize({"name": "x", "command": ["true"], "scopes": ["global", "project"],
                                         "skills": ["a"]})
        self.assertEqual((both["scopes"], both["skills"]), (["global", "project"], ["a"]))
        for bad in ({"scopes": []}, {"scopes": ["team"]}, {"skills": ["../a"]}, {"skills": "a"}):
            with self.subTest(bad=bad):
                self.assertIsNone(skill_catalog._normalize({"name": "x", "command": ["true"], **bad}))

    def test_a_project_install_runs_in_the_project_without_the_global_flag_and_links(self) -> None:
        entry = skill_catalog._normalize({"name": "x", "command": ["npx", "skills", "add", "o/r", "{scope_flag}"],
                                          "scopes": ["global", "project"], "skills": ["a"]})
        seen = []

        async def fake_run_spec(spec, **kw):
            seen.append((spec.argv, spec.cwd))
            return CommandResult(argv=spec.argv, returncode=0, output="", duration_seconds=0.0)

        with patch.object(skill_catalog, "load_catalog", return_value={"x": entry}), \
             patch.object(skill_catalog, "run_spec", new=fake_run_spec), \
             patch.object(skill_installer, "link_project_skill", return_value={"one": "linked"}) as project_link, \
             patch.object(skill_installer, "link_global_skill", return_value={"one": "failed"}):
            local = asyncio.run(skill_catalog.install("x", project=self.project))
            machine = asyncio.run(skill_catalog.install("x"))
        self.assertEqual(seen, [(["npx", "skills", "add", "o/r"], str(self.project)),
                                (["npx", "skills", "add", "o/r", "-g"], None)])
        project_link.assert_called_once_with(self.project, "a")
        self.assertEqual((local["links"], machine["links"]), ({"one": "linked"}, {"one": "failed"}))


if __name__ == "__main__":
    unittest.main()
