"""Is agy signed in, and as whom: asked of agy itself, ``agy login --status``
(agy 1.5.28+), as Grok Build's login is asked of ``grok models``.

agy answers ``Signed in as <email> (<how>, project: …).`` and exits 0, or
says ``not signed in`` and exits 1. Any other failure (it couldn't reach
Google to verify the login, it didn't start, it timed out) says nothing
about the login and is asked again after ``kept_check.RETRY_AFTER_S``. The
answer is kept until agy's binary or the files its sign-ins write move
(``kept_check.KeptLogin``): agy 1.6 keeps a Google sign-in as a "unified"
session, older ones as a consumer login, each in its own file. They are
stat'd for the key only; their contents are agy's.

* ``logged_in``: agy says so, or a gateway key or ADC is configured (billed per use).
* ``login_fingerprint``: a digest of agy's answer and the key variables. A
  session compares it at each turn boundary; a change means the person
  connected, disconnected or switched accounts, and the engine recycles it.
  None while agy gives no answer, so a network blip recycles nothing.
* ``account_fingerprint``: a stable, non-secret label of the account, so the
  engine keys its pool by agent × account.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Mapping

from services.cowork_agent.adapters.env_whitelist import base_env
from services.cowork_agent.adapters.kept_check import KeptLogin
from utils.commands import CommandResult, run_sync

#: The variables that carry agy's credentials when set (``auth_env``): storm
#: redacts their values from what it stores.
AUTH_VARS = ("GEMINI_API_KEY", "AGY_LLM_GATEWAY_API_KEY")
#: The variables that log agy in ahead of its own sign-in: a gateway key or Google Cloud credentials, billed per use.
KEY_LOGIN_VARS = ("AGY_ADC_AUTH", "AGY_LLM_GATEWAY_API_KEY")
#: The variables naming the Google Cloud project a Google Cloud sign-in uses (agy's own login reads them).
PROJECT_VARS = ("GOOGLE_CLOUD_QUOTA_PROJECT", "GOOGLE_CLOUD_LOCATION")
STATUS = ("login", "--status")
PROBE_TIMEOUT_S = 10
#: The files agy's sign-ins write, in its state folder: agy 1.6's unified Google session, and the older consumer login.
TOKEN_FILES = ("antigravity-oauth-token-unified", "antigravity-oauth-token")
_SIGNED_IN = re.compile(r"^Signed in\b(?: as (\S+@\S+))?", re.MULTILINE)


def token_files(environ: Mapping[str, str] | None = None) -> tuple[Path, ...]:
    environ = os.environ if environ is None else environ
    home = Path(environ.get("HOME") or str(Path.home())) / ".gemini" / "antigravity-cli"
    return tuple(home / name for name in TOKEN_FILES)


def _binary() -> str:
    from services.cowork_agent.adapters.antigravity.lifecycle import find_binary     # it imports this module
    return find_binary()


def _probe() -> CommandResult | None:
    """``agy login --status`` in the whitelisted env, without the key variables: its own sign-in."""
    env = {**base_env(names=PROJECT_VARS), "AGY_CLI_DISABLE_AUTO_UPDATE": "true", "NO_COLOR": "1"}
    for name in KEY_LOGIN_VARS:        # the secrets store may hold one; ADC would answer "Signed in"
        env.pop(name, None)
    try:
        return run_sync([_binary(), *STATUS], timeout=PROBE_TIMEOUT_S, env=env, separate_stderr=True,
                        log_output=False)
    except OSError:
        return None


def authenticated(result: CommandResult | None) -> bool:
    return result is not None and result.ok and _SIGNED_IN.search(result.output) is not None


def decided(result: CommandResult | None) -> bool:
    """Signed in, or agy saying it isn't; only then is the answer kept until its files move."""
    return authenticated(result) or (result is not None and result.returncode == 1
                                     and "not signed in" in (result.stderr or "") + result.output)


_login = KeptLogin[CommandResult](
    binary=_binary, env=lambda: os.environ, variables=("HOME",), files=token_files, lapsed=lambda env: None,
    probe=_probe, authenticated=authenticated, decided=decided)
login_result, forget_login = _login.result, _login.forget


def own_login() -> bool:
    """agy's own Google login, which a sign-in lands (a key or ADC doesn't count)."""
    return authenticated(login_result())


def api_key_login(environ: Mapping[str, str] | None = None) -> bool:
    """Whether agy runs on a key or cloud credentials (billed per use), not its own sign-in."""
    environ = os.environ if environ is None else environ
    return any(environ.get(var) for var in KEY_LOGIN_VARS)


def logged_in() -> bool:
    return api_key_login() or own_login()


def _said_email() -> str | None:
    result = login_result()
    found = _SIGNED_IN.search(result.output) if authenticated(result) else None
    return found.group(1) if found and found.group(1) else None


def signed_in_email() -> str | None:
    """The email of agy's own Google login; None when a key or ADC runs it."""
    return None if api_key_login() else _said_email()


def account_fingerprint() -> str | None:
    """A label of the account that is no credential: a digest of the email
    (or of the key in use), None when agy isn't signed in."""
    email = _said_email()
    if email:
        return "agy:" + hashlib.sha256(email.encode()).hexdigest()[:16]
    for key in AUTH_VARS:
        if os.environ.get(key):
            return "agy-key:" + hashlib.sha256(os.environ[key].encode()).hexdigest()[:16]
    return None


def login_fingerprint() -> str | None:
    result = login_result()
    if not decided(result):
        return None
    said = result.output.strip() if authenticated(result) else "signed out"
    keys = "\0".join(hashlib.sha256(os.environ[k].encode()).hexdigest() if os.environ.get(k) else ""
                     for k in (*AUTH_VARS, "AGY_ADC_AUTH"))
    return hashlib.sha256(f"{said}\0{keys}".encode()).hexdigest()
