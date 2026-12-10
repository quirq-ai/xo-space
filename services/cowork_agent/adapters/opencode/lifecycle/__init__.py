"""OpenCode's lifecycle: where its CLI is, its login check and its device sign-in (commands are in its manifest)."""

from __future__ import annotations

import os
import re

from services.cowork_agent.adapters.cli_status import locate
from services.cowork_agent.adapters.opencode import model_servers
from services.runtime_lifecycle.contract import LifecycleSpec, SignIn

from .logins import active_logins

PATH_ENV = "OPENCODE_CLI_PATH"
BINARIES = ("~/.opencode/bin/opencode", "~/.bun/bin/opencode", "opencode")
_LINK = re.compile(r"https://[^\s\"'<>\x00-\x1f]+")
_OFF = {"", "0", "false", "no", "off"}
_OWN_NAME = re.compile(r"opencode(?: \d+)?", re.IGNORECASE)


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
    return login.label if login else None


def workspace() -> str | None:
    # OpenCode labels its account login with the Console workspace; its own name means there was none (or a key)
    label = account()
    return label if label and not _OWN_NAME.fullmatch(label) else None


def logged_in() -> bool:
    return not _free_models_off() or bool(active_logins()) or bool(model_servers.saved())


def auth_url(line: str) -> str | None:
    found = _LINK.search(line)
    return found.group(0) if found else None


SPEC = LifecycleSpec(title="OpenCode", binary=find_binary, logged_in=logged_in, account=account, workspace=workspace,
                     sign_in=SignIn(style="device_code",
                                    argv=("--standalone", "auth", "login", "opencode", "--method", "device"),
                                    auth_url=auth_url, landed=landed, relogin=True))
