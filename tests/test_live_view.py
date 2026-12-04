"""Live browser view: the checks that gate a viewer, and the upstream it opens.

No database and no network. The authorization paths under test all reject
before the first query, and the upstream builder is pure. Relaying frames
end to end needs a real run and a real AIService, which belongs in the
integration suite rather than here.
"""
import base64
import unittest

import httpx
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import main
from app.core.auth_config import AuthSettings
from app.services import live_view

ORIGIN = "http://localhost:3000"
RUN = "/projects/p1/environments/e1/runs/r1/live"


def make_settings():
    return AuthSettings(
        supabase_url="https://example.supabase.co",
        publishable_key="synthetic-publishable-key",
        flow_encryption_key=base64.urlsafe_b64encode(b"k" * 32).decode(),
        development=True,
        frontend_origins=(ORIGIN,),
        backend_origin="http://localhost:8000",
    )


class LiveViewAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.supabase_calls = []

        def handler(request):
            self.supabase_calls.append(request)
            return httpx.Response(401, json={"message": "invalid token"})

        main.app.state.auth_settings = make_settings()
        main.app.state.supabase_transport = httpx.MockTransport(handler)
        self.client = TestClient(main.app, base_url="http://localhost:8000")

    def connect(self, headers):
        with self.assertRaises(WebSocketDisconnect) as caught:
            with self.client.websocket_connect(RUN, headers=headers):
                pass
        return caught.exception.code

    def test_untrusted_origin_is_rejected_before_the_session_is_checked(self):
        code = self.connect({"Origin": "https://evil.example", "Cookie": "bs_access=anything"})
        self.assertEqual(code, 4403)
        # The origin gate must short-circuit; a cross-site page must not be
        # able to make the backend spend a Supabase verification on its behalf.
        self.assertEqual(self.supabase_calls, [])

    def test_missing_origin_is_rejected(self):
        self.assertEqual(self.connect({}), 4403)

    def test_trusted_origin_without_a_session_cookie_is_rejected(self):
        code = self.connect({"Origin": ORIGIN})
        self.assertEqual(code, 4401)
        # No cookie means no token to verify, so Supabase is still never called.
        self.assertEqual(self.supabase_calls, [])

    def test_trusted_origin_with_a_rejected_token_is_unauthorized(self):
        code = self.connect({"Origin": ORIGIN, "Cookie": "bs_access=stale"})
        self.assertEqual(code, 4401)
        self.assertEqual(len(self.supabase_calls), 1)
        self.assertEqual(self.supabase_calls[0].url.path, "/auth/v1/user")


class UpstreamTargetTests(unittest.TestCase):
    """The viewer never learns the AIService origin, token or affinity cookie."""

    def upstream(self, url, token="service-token", cookie=None):
        settings = live_view.get_settings()
        previous = (settings.ai_service_url, settings.ai_service_token)
        settings.ai_service_url, settings.ai_service_token = url, token
        try:
            return live_view._upstream("r1", cookie)
        finally:
            settings.ai_service_url, settings.ai_service_token = previous

    def test_https_service_becomes_a_wss_url_carrying_the_service_token(self):
        url, headers = self.upstream("https://aiservice.example.run.app/")
        self.assertEqual(url, "wss://aiservice.example.run.app/v1/live/r1")
        self.assertEqual(headers["Authorization"], "Bearer service-token")
        self.assertNotIn("Cookie", headers)

    def test_http_service_becomes_a_ws_url(self):
        url, _ = self.upstream("http://localhost:9000")
        self.assertEqual(url, "ws://localhost:9000/v1/live/r1")

    def test_affinity_cookie_is_forwarded_when_one_was_stored(self):
        _, headers = self.upstream("https://aiservice.example.run.app", cookie="GCLB=abc123")
        self.assertEqual(headers["Cookie"], "GCLB=abc123")

    def test_unconfigured_service_is_reported_as_unavailable(self):
        with self.assertRaises(live_view._Rejected) as caught:
            self.upstream("")
        self.assertEqual(caught.exception.code, 1013)


if __name__ == "__main__":
    unittest.main()
