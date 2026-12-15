"""OpenCode's lifecycle: where its CLI is, its login check and its device sign-in (commands are in its manifest)."""

from __future__ import annotations

import hashlib
import os
import re

from services.cowork_agent.adapters.cli_status import locate
from services.cowork_agent.adapters.opencode import model_servers
from services.runtime_lifecycle.contract import LifecycleSpec, SignIn

from .logins import active_logins, saved_logins

PATH_ENV = "OPENCODE_CLI_PATH"
BINARIES = ("~/.opencode/bin/opencode", "~/.bun/bin/opencode", "opencode")
_LINK = re.compile(r"https://[^\s\"'<>\x00-\x1f]+")
_OFF = {"", "0", "false", "no", "off"}
_OWN_NAME = re.compile(r"opencode(?: \d+)?", re.IGNORECASE)
#: OpenCode's logout takes one login by id (a picker otherwise): each saved login is removed in turn
SIGN_OUT = 'while [ "$#" -gt 1 ]; do "$0" --standalone auth logout "$1" "$2" || exit 1; shift 2; done'


def find_binary() -> str:
    return locate(PATH_ENV, BINARIES) or BINARIES[0]


def _free_models_off() -> bool:
    return os.environ.get("OPENCODE_DISABLE_FREE_MODELS", "").strip().lower() not in _OFF


def _opencode_login():
    return next((login for login in active_logins() if login.integration == "opencode"), None)


def landed() -> bool:
    return _opencode_login() is not None


def account() -> str | None:
    login = _opencode_login()
    return "opencode:" + hashlib.sha256(login.id.encode()).hexdigest()[:16] if login else None


def workspace() -> str | None:
    # OpenCode labels its account login with the Console workspace; its own name means there was none (or a key)
    login = _opencode_login()
    label = login.label if login else None
    return label if label and not _OWN_NAME.fullmatch(label) else None


def logged_in() -> bool:
    return not _free_models_off() or bool(active_logins()) or bool(model_servers.configured())


def command(action: str) -> dict | None:
    # sign out: every saved login (local model servers are XO's own and stay); none saved, no action
    logins = saved_logins() if action == "sign_out" else []
    if not logins:
        return None
    return {"command": ["sh", "-c", SIGN_OUT, "{binary}", *(part for login in logins for part in (login.integration, login.id))]}


def auth_url(line: str) -> str | None:
    found = _LINK.search(line)
    return found.group(0) if found else None


SPEC = LifecycleSpec(title="OpenCode", binary=find_binary, logged_in=logged_in, account=account, workspace=workspace,
                     command=command,
                     sign_in=SignIn(style="device_code",
                                    argv=("--standalone", "auth", "login", "opencode", "--method", "device"),
                                    auth_url=auth_url, landed=landed, relogin=True))
