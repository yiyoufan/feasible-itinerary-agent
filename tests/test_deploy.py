"""Public deployment behaviour: hostnames, HTTPS origins, secure cookies, usage limits."""

import json
import unittest
from http.client import HTTPConnection
from threading import Thread
from unittest.mock import patch

from fia.web import DemoHandler, DemoServer, UsageLimiter

PUBLIC = "demo.example.com"
PLAN = {"wishlist": "Try the viewpoint"}


class PublicSiteTests(unittest.TestCase):
    def start(self, **kwargs) -> None:
        quiet = patch.object(DemoHandler, "log_message")
        quiet.start()
        self.addCleanup(quiet.stop)
        self.server = DemoServer(0, **kwargs)
        self.addCleanup(self.server.server_close)
        worker = Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 5)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, headers=None, payload=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            headers = dict(headers or {})
            body = None
            if payload is not None:
                body = json.dumps(payload)
                headers["Content-Type"] = "application/json"
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode("utf-8")
        finally:
            connection.close()

    def test_public_host_is_served_and_others_refused(self) -> None:
        self.start(public_hosts=(PUBLIC,))
        self.assertEqual(self.call("GET", "/", {"Host": PUBLIC})[0], 200)
        self.assertEqual(self.call("GET", "/", {"Host": PUBLIC + ":443"})[0], 200)
        self.assertEqual(self.call("GET", "/", {"Host": "evil.example.net"})[0], 403)
        self.assertEqual(self.call("GET", "/", {"Host": PUBLIC + ":8080"})[0], 403)

    def test_local_only_by_default(self) -> None:
        self.start()
        self.assertEqual(self.call("GET", "/", {"Host": PUBLIC})[0], 403)
        self.assertEqual(self.call("GET", "/", {"Host": f"127.0.0.1:{self.server.server_port}"})[0], 200)

    def test_health_check_answers_any_host(self) -> None:
        self.start(public_hosts=(PUBLIC,))
        status, _, body = self.call("GET", "/healthz", {"Host": "10.0.0.7:10000"})
        self.assertEqual((status, body), (200, "ok"))

    def test_https_origin_accepted_http_origin_refused(self) -> None:
        self.start(public_hosts=(PUBLIC,))
        ok = self.call("POST", "/api/plan", {"Host": PUBLIC, "Origin": f"https://{PUBLIC}"}, PLAN)
        self.assertNotIn(ok[0], (403, 429))  # reached the app (which may still reject the trip itself)
        bad = self.call("POST", "/api/plan", {"Host": PUBLIC, "Origin": f"http://{PUBLIC}"}, PLAN)
        self.assertEqual(bad[0], 403)
        cross = self.call("POST", "/api/plan", {"Host": PUBLIC, "Origin": "https://evil.example.net"}, PLAN)
        self.assertEqual(cross[0], 403)

    def test_cookie_is_secure_behind_https(self) -> None:
        self.start(public_hosts=(PUBLIC,))
        _, public_headers, _ = self.call("GET", "/api/session", {"Host": PUBLIC, "X-Forwarded-Proto": "https"})
        self.assertIn("Secure", public_headers["Set-Cookie"])
        _, local_headers, _ = self.call("GET", "/api/session", {"Host": f"127.0.0.1:{self.server.server_port}"})
        self.assertNotIn("Secure", local_headers["Set-Cookie"])

    def test_usage_limit_returns_429_per_visitor(self) -> None:
        self.start(public_hosts=(PUBLIC,), limiter=UsageLimiter(per_client_hour=1))
        first = {"Host": PUBLIC, "X-Forwarded-For": "203.0.113.5"}
        self.assertNotIn(self.call("POST", "/api/plan", first, PLAN)[0], (403, 429))
        status, _, body = self.call("POST", "/api/plan", first, PLAN)
        self.assertEqual(status, 429)
        self.assertIn("hourly limit", json.loads(body)["message"])
        other = {"Host": PUBLIC, "X-Forwarded-For": "198.51.100.9"}
        self.assertNotIn(self.call("POST", "/api/plan", other, PLAN)[0], (403, 429))

    def test_revisions_count_toward_the_limit(self) -> None:
        self.start(public_hosts=(PUBLIC,), limiter=UsageLimiter(per_client_hour=1))
        headers = {"Host": PUBLIC}
        body = {"message": "Make day 2 a nature day", "date": "", "version_id": None}
        self.assertNotEqual(self.call("POST", "/api/revise", headers, body)[0], 429)
        self.assertEqual(self.call("POST", "/api/revise", headers, body)[0], 429)

    def test_pages_are_not_limited(self) -> None:
        self.start(public_hosts=(PUBLIC,), limiter=UsageLimiter(per_client_hour=1, per_day=1))
        for _ in range(3):
            self.assertEqual(self.call("GET", "/", {"Host": PUBLIC})[0], 200)


class UsageLimiterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 0.0

    def limiter(self, **kwargs) -> UsageLimiter:
        return UsageLimiter(clock=lambda: self.now, **kwargs)

    def test_off_by_default(self) -> None:
        limiter = self.limiter()
        self.assertTrue(all(limiter.allow("a") is None for _ in range(1000)))

    def test_hourly_window_rolls(self) -> None:
        limiter = self.limiter(per_client_hour=2)
        self.assertIsNone(limiter.allow("a"))
        self.assertIsNone(limiter.allow("a"))
        self.assertIsNotNone(limiter.allow("a"))
        self.now = 3_600
        self.assertIsNone(limiter.allow("a"))

    def test_daily_cap_covers_every_visitor(self) -> None:
        limiter = self.limiter(per_day=3)
        for client in ("a", "b", "c"):
            self.assertIsNone(limiter.allow(client))
        self.assertIn("today's usage limit", limiter.allow("d"))
        self.now = 86_400
        self.assertIsNone(limiter.allow("d"))


if __name__ == "__main__":
    unittest.main()
