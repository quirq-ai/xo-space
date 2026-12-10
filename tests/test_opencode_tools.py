"""OpenCode's tool calls as XO's permission requests."""

from __future__ import annotations

import pytest

from services.cowork_agent.adapters.opencode.runtime import tools

CWD = "/work"


def evaluate(tool, input=None, *, session="ses_root", **extra):
    return {"op": "evaluate", "id": 1, "session": session, "call": "c1", "action": tool, "resources": [],
            "tool": tool, "input": input, "effect": "ask", **extra}


def ask(tool, input=None, servers=(), **extra):
    return tools.request(evaluate(tool, input, **extra), root="ses_root", cwd=CWD, servers=servers)


@pytest.mark.parametrize("tool, args, kind", [
    ("shell", {"command": "ls"}, "command"), ("read", {"filePath": "a.py"}, "read"),
    ("glob", {"pattern": "*.py"}, "list"), ("grep", {"pattern": "x"}, "search"),
    ("write", {"filePath": "a.py", "content": "x"}, "create_file"),
    ("edit", {"filePath": "a.py", "oldString": "a", "newString": "b"}, "edit_file"),
    ("webfetch", {"url": "https://example.com"}, "web_fetch"), ("websearch", {"query": "xo"}, "web_search"),
    ("subagent", {"prompt": "go"}, "subagent"), ("question", {"questions": []}, "ask"),
    ("skill", {"name": "x"}, "other"), ("execute", {"code": "1"}, "other"), ("generate_image", {}, "other"),
])
def test_tool_kinds(tool, args, kind):
    assert ask(tool, args).kind == kind


def test_shell_carries_its_command():
    req = ask("shell", {"command": "git status"})
    assert (req.command, req.tool, req.cwd) == ("git status", "shell", CWD)


def test_paths_are_absolute_inside_the_folder():
    assert ask("read", {"filePath": "src/a.py"}).paths == ("/work/src/a.py",)


def test_web_calls_carry_url_or_query():
    assert ask("webfetch", {"url": "https://x.dev"}).url == "https://x.dev"
    assert ask("websearch", {"query": "xo"}).url == "xo"


def test_mcp_tool_matches_the_longest_server_name():
    req = ask("github_enterprise_list_repos", {"org": "x"}, servers=("github", "github_enterprise"))
    assert (req.kind, req.mcp) == ("mcp", ("github_enterprise", "list_repos"))


def test_a_tool_of_no_server_is_other():
    assert ask("github_list", {}, servers=("gitlab",)).kind == "other"


def test_child_session_is_the_run():
    assert ask("shell", {"command": "ls"}, session="ses_child").run == "ses_child"
    assert ask("shell", {"command": "ls"}).run is None


def test_writes_and_edits_carry_a_content_digest():
    one = ask("write", {"filePath": "a.py", "content": "x"})
    same = ask("write", {"filePath": "a.py", "content": "x"})
    other = ask("write", {"filePath": "a.py", "content": "y"})
    assert one.content_sha256 and one.content_sha256 == same.content_sha256 != other.content_sha256
    assert ask("edit", {"filePath": "a.py", "oldString": "a", "newString": "b"}).content_sha256
    assert ask("read", {"filePath": "a.py"}).content_sha256 is None


def test_a_call_without_its_input_is_other_and_goes_to_the_person():
    assert ask("shell", None).kind == "other"
    assert ask("edit", None).kind == "other"
    assert ask("shell", {"command": 5}).kind == "other"


def test_a_shell_workdir_is_the_cwd_and_named_in_the_summary():
    req = ask("shell", {"command": "rm -rf src", "workdir": "/other"})
    assert (req.cwd, req.summary) == ("/other", "run `rm -rf src` in `/other`")
    assert ask("shell", {"command": "ls", "workdir": "sub"}).cwd == "/work/sub"
    assert ask("shell", {"command": "ls", "workdir": 5}).cwd == CWD


def test_an_external_directory_call_adds_its_resources_to_the_paths():
    req = ask("shell", {"command": "ls"}, action="external_directory", resources=["/etc/x", "rel"])
    assert req.paths == ("/etc/x", "/work/rel")
    assert ask("shell", {"command": "ls"}).paths == ()
