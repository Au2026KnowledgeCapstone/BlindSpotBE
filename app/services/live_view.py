"""View-only relay of the owning AI worker's live browser screencast.

Frames are CDP screencast JPEGs produced by AIService and are never stored;
this module only authorizes a viewer and pumps messages one way.
"""
import logging
from urllib.parse import urlsplit, urlunsplit

import websockets
from sqlalchemy import select

from app.core.auth import AuthenticatedUser, current_auth_user
from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.deps import _resolve
from app.core.errors import ServiceError
from app.models.integration import Dispatch
from app.services.analysis import cipher, get_run
from starlette.requests import Request as StarletteRequest

logger = logging.getLogger(__name__)

# A screencast frame is a whole JPEG, so the upstream limit is per-message.
MAX_FRAME_BYTES = 8 * 1024 * 1024


class _Rejected(Exception):
    """The viewer is not allowed to watch, or there is nothing to watch."""

    def __init__(self, code: int, reason: str):
        self.code, self.reason = code, reason


class _Finished(Exception):
    """The run is no longer live; tell the viewer so it stops reconnecting."""


async def _authenticate(websocket) -> AuthenticatedUser:
    if websocket.headers.get("origin") not in websocket.app.state.auth_settings.trusted_origins:
        raise _Rejected(4403, "Origin not allowed")
    # Session verification is written against Request, which asserts an "http"
    # scope. Present the handshake as the GET it already was rather than
    # duplicating the Supabase check for websockets.
    scope = dict(websocket.scope)
    scope["type"] = "http"
    scope["method"] = "GET"
    scope["scheme"] = "https" if websocket.scope.get("scheme") == "wss" else "http"
    try:
        identity = await current_auth_user(StarletteRequest(scope))
    except Exception:
        raise _Rejected(4401, "Authentication required") from None
    return AuthenticatedUser(user_id=str(identity.id), email=identity.email or "")


def _affinity_cookie(pid: str, eid: str, runid: str, user: AuthenticatedUser) -> str | None:
    """Membership and liveness check, plus the cookie pinning us to the right instance."""
    with SessionLocal() as db:
        try:
            run = get_run(db, _resolve(db, pid, user), eid, runid)
            dispatch = db.scalar(select(Dispatch).where(Dispatch.run_id == run.id))
        except ServiceError as exc:
            raise _Rejected(4404 if exc.status_code == 404 else 4403, "Run not available") from None
        if run.status != "running" or dispatch is None or dispatch.status != "accepted":
            raise _Finished()
        if not dispatch.live_affinity_cookie:
            return None
        return cipher().decrypt(dispatch.live_affinity_cookie.encode()).decode()


def _upstream(runid: str, affinity_cookie: str | None) -> tuple[str, dict[str, str]]:
    settings = get_settings()
    if not settings.ai_service_url:
        raise _Rejected(1013, "Live view is unavailable")
    parsed = urlsplit(settings.ai_service_url.rstrip("/"))
    url = urlunsplit(("wss" if parsed.scheme == "https" else "ws", parsed.netloc,
                      "/v1/live/" + runid, "", ""))
    headers = {"Authorization": "Bearer " + (settings.ai_service_token or "")}
    if affinity_cookie:
        # Cloud Run session affinity: reach the instance holding this run's browser.
        headers["Cookie"] = affinity_cookie
    return url, headers


async def relay(websocket, pid: str, eid: str, runid: str) -> None:
    """Authorize a project member, then forward the owning worker's frames."""
    try:
        user = await _authenticate(websocket)
        url, headers = _upstream(runid, _affinity_cookie(pid, eid, runid, user))
    except _Finished:
        await websocket.accept()
        await websocket.send_json({"type": "state", "state": "finished"})
        await websocket.close(code=1000)
        return
    except _Rejected as exc:
        await websocket.close(code=exc.code, reason=exc.reason)
        return

    try:
        await websocket.accept()
        async with websockets.connect(url, additional_headers=headers, max_size=MAX_FRAME_BYTES,
                                      open_timeout=10, ping_interval=20, ping_timeout=20,
                                      proxy=None) as upstream:
            async for message in upstream:
                await websocket.send_text(message)
    except Exception as exc:
        # Never surface the upstream URL or token to the viewer.
        logger.warning("Live view relay ended", extra={"run_id": runid, "error_type": type(exc).__name__})
        try:
            await websocket.close(code=1013, reason="Live view connection was interrupted")
        except Exception:
            pass
    finally:
        try:
            await websocket.close()
        except Exception:
            pass
