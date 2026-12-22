from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


class SpaceWikiTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_overview_preserves_local_navigation_and_legacy_help_requests(self) -> None:
        """Existing help requests find a section without replacing the
        overview, including requests received before mount or while hidden."""
        script = r"""
          import fs from 'node:fs';
          import vm from 'node:vm';
          import assert from 'node:assert/strict';

          const listeners=new Map(),clicks=new Map(),nodes=new Map(),opened=[];
          let focused=null,renders=0,markup='';
          const main={scrollTop:0,getBoundingClientRect:()=>({top:100})};
          const root={
            set innerHTML(value){
              markup=value;renders++;
              for(const [index,match] of [...value.matchAll(/id="([^"]+)"/g)].entries()){
                const id=match[1],classes=new Set(),top=200+index*50;
                nodes.set(id,{id,
                  classList:{add:x=>classes.add(x),remove:x=>classes.delete(x),contains:x=>classes.has(x)},
                  getBoundingClientRect:()=>({top:top-main.scrollTop}),
                  focus:options=>{focused={id,preventScroll:options?.preventScroll};}
                });
              }
            },
            get innerHTML(){return markup;},
            addEventListener:(name,fn)=>clicks.set(name,fn),
            contains:node=>node.owner===root,
            querySelector:selector=>selector==='.wiki-main'?main:nodes.get(selector.slice(1)),
            querySelectorAll:selector=>selector==='.is-highlighted'
              ? [...nodes.values()].filter(node=>node.classList.contains('is-highlighted')):[]
          };
          const context={addEventListener:(name,fn)=>listeners.set(name,fn)};
          // No network boundary is provided: mounting this local overview
          // must not depend on downloading the detailed manual.
          vm.runInNewContext(fs.readFileSync(process.argv[1],'utf8')
            .replace('export default','globalThis.view ='),context);
          const view=context.view,emit=id=>listeners.get('space:wiki-page')({detail:id});

          emit('first-run');
          await view.mount(root,{switchTo:id=>opened.push(id)});
          assert.equal(focused,null,'wait until the Wiki pane is visible');
          const overview=root.innerHTML;
          assert.equal((overview.match(/data-wiki-topic=/g)||[]).length,9);
          view.show();
          assert.equal(focused.id,'wiki-quickstart');
          assert.equal(focused.preventScroll,true);
          assert.ok(main.scrollTop>0);

          emit('tab-quirq');
          assert.equal(focused.id,'wiki-observability');
          assert.equal(nodes.get('wiki-quickstart').classList.contains('is-highlighted'),false);
          assert.equal(nodes.get('wiki-observability').classList.contains('is-highlighted'),true);
          assert.equal(root.innerHTML,overview,'help navigation preserves every overview section');
          assert.equal(renders,1);

          for(const invalid of ['missing','toString','__proto__'])emit(invalid);
          assert.equal(focused.id,'wiki-observability');
          view.hide();
          emit('spacewalk');
          assert.equal(focused.id,'wiki-observability','hidden Wiki must not steal focus');
          view.show();
          assert.equal(focused.id,'wiki-agents');
          main.scrollTop=41;
          view.hide();view.show();
          assert.equal(main.scrollTop,41,'ordinary return preserves scroll');

          // Follow real rendered local-action targets through ctx.switchTo.
          // Setup actions select their section directly, including after a reload.
          for(const target of ['sharing','setup/workspace','setup/connectors','project-manage']){
            assert.ok(overview.includes('data-open-tab="'+target+'"'));
            const button={owner:root,dataset:{openTab:target}};
            clicks.get('click')({target:{closest:()=>button}});
          }
          assert.deepEqual(opened,['sharing','setup/workspace','setup/connectors','project-manage']);
          clicks.get('click')({target:{closest:()=>null}});
          clicks.get('click')({target:{closest:()=>({dataset:{openTab:'secrets'}})}});
          assert.deepEqual(opened,['sharing','setup/workspace','setup/connectors','project-manage']);
        """
        result = subprocess.run(
            [shutil.which("node"), "--input-type=module", "-e", script,
             str(ROOT / "space_ui/js/views/wiki.js")],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_dashboard_todos_are_ui_state_not_graph_data(self) -> None:
        """Clicking a Dashboard project shows its todos on the map and in the
        panel — without ever putting them in the graph model.

        The model is built once from the dataset and read as a snapshot by
        LEAVES-derived counts, the timeline's lanes and axis, search and the
        re-root walk. A todo pushed in there would invent a timeline lane and
        inflate "N projects". The assertions below are the machine-checkable
        half of that rule: after the model is built, nothing may push a node
        or edge or add a byId key.
        """
        atlas = (
            ROOT / "space_ui" / "js" / "views" / "atlas.js"
        ).read_text(encoding="utf-8")

        # wired: fetch, lifecycle, both surfaces
        self.assertIn("/api/xo-projects/", atlas)
        self.assertIn("/todos", atlas)
        self.assertIn("syncSats(n)", atlas)      # follows the selection
        self.assertIn("clearSats()", atlas)      # and leaves with it
        self.assertIn('id="panel-todos"', atlas)  # the list
        self.assertIn("drawSatDots", atlas)       # the map
        # dashboard only: in space.json a leaf is a file, not a project
        self.assertIn("bootDataset==='dashboard'", atlas)

        after_model = atlas.split("const byId=new Map(", 1)[1]
        for mutation in ("NODES.push(", "EDGES.push(", "byId.set(", "byId.delete("):
            self.assertNotIn(
                mutation,
                after_model,
                f"{mutation} after the model is built: graph data must come "
                "from the dataset, not from a view interaction",
            )

    def test_previewer_renders_untrusted_files_safely(self) -> None:
        """Opening a file shows it in the floating window without navigating,
        and without giving a file on disk the run of this document.

        Workspace files are agent output, not trusted content, and this page
        holds the user's session. Markdown goes through the escape-first
        renderer; HTML renders in a sandboxed iframe WITHOUT
        allow-same-origin — an opaque origin: no cookies, no storage, no
        parent access, and the API's CORS allowlist refuses it. allow-scripts
        is deliberately granted (scroll-reveal reports and app index pages
        are blank without it); the origin line, not the script line, is the
        one that protects the session, and this test pins exactly that.
        """
        preview = (
            ROOT / "space_ui" / "js" / "core" / "preview.js"
        ).read_text(encoding="utf-8")
        app = (ROOT / "space_ui" / "js" / "app.js").read_text(encoding="utf-8")
        index = (ROOT / "space_ui" / "index.html").read_text(encoding="utf-8")

        self.assertIn("initPreview", app)
        self.assertIn('id="preview"', index)
        self.assertIn('href="css/preview.css?v=', index)
        # markdown through the escape-first renderer, never raw
        self.assertIn("mdToHtml", preview)
        # HTML only ever inside a sandbox that withholds the origin: scripts
        # may run, but never as this app. The attribute is pinned whole so a
        # grant can only be added by rewriting this contract.
        self.assertIn(
            'sandbox="allow-scripts allow-popups allow-popups-to-escape-sandbox"',
            preview,
        )
        self.assertIn("srcdoc=", preview)
        # every surface opens it through the event, so no view imports another
        for view in ("tree", "projects", "atlas"):
            source = (
                ROOT / "space_ui" / "js" / "views" / f"{view}.js"
            ).read_text(encoding="utf-8")
            self.assertIn("space:preview-file", source)
            self.assertNotIn("core/preview.js", source)

    def test_file_preview_reads_are_bounded_and_scoped_to_the_project(self) -> None:
        """The preview read addresses a file by project + relative path and
        refuses any path, or link, that leads out of the project."""
        from services.cowork_agent.project_layout import read_project_file

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "demo"
            project.mkdir()
            (project / "notes.md").write_text("inside\n", encoding="utf-8")
            (root / "secret.txt").write_text("outside\n", encoding="utf-8")
            (project / "link.md").symlink_to(root / "secret.txt")
            with patch.dict(os.environ, {"XO_PROJECTS_ROOT": str(root)}):
                self.assertEqual(read_project_file("demo", "notes.md", max_bytes=100)["content"], "inside\n")
                short = read_project_file("demo", "notes.md", max_bytes=3)
                self.assertEqual((short["content"], short["truncated"]), ("ins", True))
                for bad in ("../secret.txt", "a/../../secret.txt", "/etc/passwd", "link.md", "", "a\x00b"):
                    with self.subTest(bad=bad), self.assertRaises(ValueError):
                        read_project_file("demo", bad, max_bytes=100)

    def test_cache_bust_chain_is_intact(self) -> None:
        """index.html's app.js stamp must be at least as new as every view stamp.

        Starlette's StaticFiles mount (routers/space.py) sends no Cache-Control,
        so browsers apply heuristic freshness to these module URLs. app.js is
        versioned only by the script tag in index.html: a browser holding the
        cached app.js keeps importing the OLD per-view URLs, which silently
        defeats every per-view bump. Pinning literals here instead just turns
        unrelated tests red on the next legitimate bump.
        """
        app = (ROOT / "space_ui" / "js" / "app.js").read_text(encoding="utf-8")
        index = (ROOT / "space_ui" / "index.html").read_text(encoding="utf-8")

        view_stamps = re.findall(r"\?v=(\d{8})-[a-z0-9]+", app)
        self.assertTrue(view_stamps, "app.js carries no ?v= stamps")
        shell = re.search(r"js/app\.js\?v=(\d{8})-[a-z0-9]+", index)
        self.assertIsNotNone(shell, "index.html does not version js/app.js")
        self.assertGreaterEqual(
            shell.group(1),
            max(view_stamps),
            "bump the app.js stamp in index.html whenever a view stamp moves",
        )


if __name__ == "__main__":
    unittest.main()
