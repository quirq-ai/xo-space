"""agy's sign-in, ``agy login --no-browser`` (agy 1.5.28+): it prints ``Open
this URL in a browser to sign in with Google:`` and a Google OAuth URL, then
reads the pasted authorization code (or the full callback URL) from stdin. A
rejected code prints ``token exchange failed: … "invalid_grant" …`` and exits
1. It runs over a login already there too, so "Sign in again" refreshes or
switches the account: ``relogin``, success being its exit 0 with
``agy login --status`` saying it is signed in. (``agy acp --login``, the
older sign-in, refuses while agy 1.6 holds a unified Google session.)"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

from services.cowork_agent.adapters.antigravity.lifecycle.login import own_login
from services.runtime_lifecycle.contract import SignIn

_AUTH_URL = re.compile(r"https://[^\s\"'<>\x00-\x1f]*/o/oauth2/[^\s\"'<>\x00-\x1f]+")
_AUTH_URL_FALLBACK = re.compile(r"https://[^\s\"'<>\x00-\x1f]+redirect_uri=[^\s\"'<>\x00-\x1f]+")


def auth_url(line: str) -> str | None:
    found = _AUTH_URL.search(line) or _AUTH_URL_FALLBACK.search(line)
    if not found:
        return None
    raw = found.group(0)
    second = raw.find("https://", len("https://"))      # a redraw concatenated onto the link
    return raw[:second] if second != -1 else raw


def code(pasted: str) -> str:
    """The bare ``code`` from a raw code, a landing-page URL or ``code=…&state=…``;
    agy holds the PKCE verifier and state itself."""
    value = (pasted or "").strip()
    if value.startswith(("http://", "https://")):
        return (parse_qs(urlparse(value).query).get("code") or [value])[0]
    if "code=" in value:
        return (parse_qs(value).get("code") or [value])[0]
    return value


SIGN_IN = SignIn(style="paste_code", argv=("login", "--no-browser"), auth_url=auth_url, code=code, landed=own_login,
                 relogin=True, env={"AGY_CLI_DISABLE_AUTO_UPDATE": "true"})        # agy reads "true"; it ignores "1"
