"""Voice sessions for the coworker UI's voice mode.

The browser talks to the quirq inference gateway's realtime API directly over a
WebSocket, which cannot carry an Authorization header. So Space, which holds the
person's XO API key, asks the gateway for a single-use client secret (valid for
60 s) and hands the browser only that. The key itself never leaves Space.

``XO_VOICE_API_BASE`` is the gateway's OpenAI-style base URL (ending in ``/v1``);
without it voice mode is off.
"""

from __future__ import annotations

import os

import httpx

from services.errors import ServiceError

VOICE_MODEL = "qwen4-35b-a3b"
TIMEOUT = httpx.Timeout(10.0, connect=5.0)


class VoiceUnavailable(ServiceError):
    """Voice mode cannot start: not configured, not signed in, or the gateway refused."""


def base_url() -> str | None:
    return (os.getenv("XO_VOICE_API_BASE", "") or "").strip().rstrip("/") or None


def api_key() -> str | None:
    """The person's XO API key, as Space uses it for every XO call. Lazy import:
    routers.auth owns the token state and pulls in the FastAPI app."""
    try:
        from routers.auth.auth import get_auth_token
        return get_auth_token() or None
    except Exception:  # noqa: BLE001 — no auth module == not signed in
        return None


def socket_url(base: str) -> str:
    return ("ws" + base[4:] if base.startswith("http") else base) + "/realtime"


def session_body() -> dict:
    return {
        "model": VOICE_MODEL,
        "reasoning_effort": "none",
        "voice": "af_heart",
        "max_tokens": 400,
        "turn_detection": {"type": "server_vad"},
    }


def refusal(status: int, text: str) -> VoiceUnavailable:
    if status in (401, 403):
        return VoiceUnavailable(
            "voice_key_refused",
            "The voice service did not accept your XO API key. Voice needs XO_API_KEY to be a key "
            "with the inference scope.",
            status=403,
        )
    if status == 429:
        return VoiceUnavailable("voice_busy", "Too many voice sessions just now. Try again in a minute.", status=429)
    return VoiceUnavailable("voice_failed", f"The voice service answered {status}: {text[:200]}", status=502)


async def mint_session(client: httpx.AsyncClient | None = None) -> dict:
    """{url, client_secret, expires_at} for one voice call, or VoiceUnavailable."""
    base = base_url()
    if not base:
        raise VoiceUnavailable("voice_not_configured",
                               "Voice mode is off: set XO_VOICE_API_BASE in Space's .env.", status=503)
    key = api_key()
    if not key:
        raise VoiceUnavailable("voice_not_signed_in",
                               "Voice mode needs your XO API key: set XO_API_KEY in Space's .env.", status=401)
    own = client is None
    client = client or httpx.AsyncClient(timeout=TIMEOUT)
    try:
        resp = await client.post(f"{base}/realtime/sessions", json=session_body(),
                                 headers={"Authorization": f"Bearer {key}"})
    except httpx.HTTPError as exc:
        raise VoiceUnavailable("voice_unreachable", f"Could not reach the voice service ({type(exc).__name__}).",
                               status=502) from exc
    finally:
        if own:
            await client.aclose()
    if resp.status_code != 200:
        raise refusal(resp.status_code, resp.text)
    try:
        secret = resp.json()["client_secret"]
        return {"url": socket_url(base), "client_secret": secret["value"], "expires_at": secret["expires_at"]}
    except (ValueError, KeyError, TypeError) as exc:
        raise VoiceUnavailable("voice_failed", "The voice service sent an unexpected answer.", status=502) from exc
