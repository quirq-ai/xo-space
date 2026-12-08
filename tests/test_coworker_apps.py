"""Existing app registration is read-only, root-scoped and separate from Made."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers.cowork_agent.coworker import coworker_routers
from services.coworker import apps


class AppsCatalogTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "projects"
        self.root.mkdir()
        self.project = self.root / "fabric-chat"
        self.project.mkdir()
        (self.project / "README.md").write_text("# Existing application\n", encoding="utf-8")
        self.original = self.base / "original-checkout"
        self.original.mkdir()
        self.state = self.base / "state"
        self.registry = self.state / "settings" / apps.REGISTRY_NAME
        env = patch.dict(os.environ, {"XO_PROJECTS_ROOT": str(self.root), "QUIRQ_STATE_ROOT": str(self.state)})
        env.start()
        self.addCleanup(env.stop)
        server = FastAPI()
        for router in coworker_routers:
            server.include_router(router)
        self.client = TestClient(server, base_url="http://127.0.0.1:8000")
        self.addCleanup(self.client.close)

    def entry(self, **changes):
        return {"workspace_root": str(self.root), "id": "fabric-chat-aster", "project": "fabric-chat",
                "title": "Fabric Chat · Aster", "description": "Existing local company application.",
                "repo_url": "https://github.com/quirq-ai/fabric-chat",
                "app_url": "http://127.0.0.1:8080/", "source_checkout": str(self.original),
                "source_entry": "README.md", **changes}

    def write(self, entries):
        self.registry.parent.mkdir(parents=True, exist_ok=True)
        self.registry.write_text(json.dumps({"version": 1, "apps": entries}), encoding="utf-8")

    def test_missing_registry_creates_nothing(self):
        self.assertEqual(apps.listing(), [])
        self.assertFalse(self.state.exists())
        self.assertEqual(sorted(p.name for p in self.project.iterdir()), ["README.md"])

    def test_route_returns_real_registration_metadata_without_claiming_health_or_made_work(self):
        self.write([self.entry()])
        before = {str(p.relative_to(self.base)): p.read_bytes() for p in self.base.rglob("*") if p.is_file()}
        response = self.client.get("/api/coworker/apps")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"apps": [{
            "id": "fabric-chat-aster", "project": "fabric-chat", "title": "Fabric Chat · Aster",
            "description": "Existing local company application.",
            "repo_url": "https://github.com/quirq-ai/fabric-chat", "app_url": "http://127.0.0.1:8080/",
            "source_checkout": str(self.original.resolve()), "source_entry": "README.md",
            "availability": "registered", "kind": "app",
        }]})
        after = {str(p.relative_to(self.base)): p.read_bytes() for p in self.base.rglob("*") if p.is_file()}
        self.assertEqual(after, before)
        self.assertFalse((self.state / "engine").exists())

    def test_multiple_apps_for_one_project_and_source_only_projects(self):
        self.write([self.entry(), self.entry(id="fabric-chat-quirq", title="Fabric Chat · Quirq",
                                           app_url="http://127.0.0.1:8081/"),
                    self.entry(id="project-source", title="Source checkout", app_url=None)])
        found = apps.listing()
        self.assertEqual([a["id"] for a in found], ["fabric-chat-aster", "fabric-chat-quirq", "project-source"])
        self.assertEqual((found[-1]["availability"], found[-1]["kind"], found[-1]["app_url"]),
                         ("source", "source", None))

    def test_only_existing_direct_projects_of_current_resolved_root_are_listed(self):
        other = self.base / "another-root"
        other.mkdir()
        (self.root / "nested" / "child").mkdir(parents=True)
        self.write([self.entry(id="old", workspace_root=str(other)),
                    self.entry(id="missing", project="missing"),
                    self.entry(id="nested", project="nested/child"),
                    self.entry(id="traversal", project="../original-checkout"),
                    self.entry(id="absolute", project=str(self.original)),
                    self.entry(id="private", project=".spacehub"),
                    self.entry(workspace_root=str(self.root / ".." / self.root.name))])
        self.assertEqual([a["id"] for a in apps.listing()], ["fabric-chat-aster"])
        os.environ["XO_PROJECTS_ROOT"] = str(other)
        self.assertEqual(apps.listing(), [])

    def test_source_entry_is_an_existing_visible_file_inside_its_project(self):
        (self.project / ".env").write_text("not a public source entry", encoding="utf-8")
        for source in ("../original-checkout", str(self.original), ".env", "missing.md", "../projects/fabric-chat/README.md"):
            with self.subTest(source=source):
                self.write([self.entry(source_entry=source, source_checkout="relative-checkout")])
                found = apps.listing()[0]
                self.assertIsNone(found["source_entry"])
                self.assertIsNone(found["source_checkout"])

    def test_links_cannot_carry_credentials_queries_fragments_or_unsafe_schemes(self):
        for url in ("javascript:alert(1)", "file:///secret", "//host/app", "http://user:secret@localhost:8080/",
                    "http://localhost:8080/?token=secret", "http://localhost:8080/#token", "http://localhost:99999/",
                    "http://localhost:8080/\nmalformed", "http://localhost\\evil/app"):
            with self.subTest(url=url):
                self.write([self.entry(app_url=url)])
                self.assertIsNone(apps.listing()[0]["app_url"])
                self.write([self.entry(repo_url=url)])
                self.assertEqual(apps.listing(), [])

    def test_symlinked_project_and_source_cannot_escape_current_root(self):
        outside = self.base / "outside"
        outside.mkdir()
        file = outside / "private.txt"
        file.write_text("not an artifact", encoding="utf-8")
        try:
            (self.root / "linked-project").symlink_to(outside, target_is_directory=True)
            (self.project / "linked.txt").symlink_to(file)
        except OSError as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        self.write([self.entry(project="linked-project"), self.entry(id="source-link", source_entry="linked.txt")])
        found = apps.listing()
        self.assertEqual([a["id"] for a in found], ["source-link"])
        self.assertIsNone(found[0]["source_entry"])

    def test_invalid_or_duplicate_metadata_and_broken_registry_fail_closed(self):
        self.write([self.entry(), self.entry(title="duplicate"), self.entry(id="bad id"), self.entry(id="bad-title", title="")])
        self.assertEqual(len(apps.listing()), 1)
        for text in ("not json", "[]", '{"apps":{}}', "x" * (apps.MAX_BYTES + 1)):
            self.registry.write_text(text, encoding="utf-8")
            self.assertEqual(apps.listing(), [])

    def test_read_host_guard_is_preserved_and_no_mutation_route_is_added(self):
        self.write([self.entry()])
        response = self.client.get("/api/coworker/apps", headers={"Host": "attacker.example"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.post("/api/coworker/apps", json={}).status_code, 405)


if __name__ == "__main__":
    unittest.main()
