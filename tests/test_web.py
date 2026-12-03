import json
import unittest
from http.client import HTTPConnection
from threading import Thread
from unittest.mock import patch

from fia.web import DemoHandler, DemoServer


class WebFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        quiet = patch.object(DemoHandler, "log_message")
        quiet.start()
        cls.addClassCleanup(quiet.stop)
        cls.server = DemoServer(0)
        cls.addClassCleanup(cls.server.server_close)
        cls.worker = Thread(target=cls.server.serve_forever, daemon=True)
        cls.worker.start()
        cls.addClassCleanup(cls.worker.join, 5)
        cls.addClassCleanup(cls.server.shutdown)

    def request(self, path, payload=None, cookie=None):
        headers = {"Cookie": cookie} if cookie else {}
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            if payload is None:
                connection.request("GET", path, headers=headers)
            else:
                headers["Content-Type"] = "application/json"
                connection.request("POST", path, json.dumps(payload), headers)
            response = connection.getresponse()
            response_headers = dict(response.getheaders())
            content = response.read().decode("utf-8")
            if response_headers["Content-Type"] == "application/json":
                content = json.loads(content)
            return response.status, response_headers, content
        finally:
            connection.close()

    def test_website_flow_uses_session_scoped_approval(self) -> None:
        status, _, page = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn('id="plan-form"', page)
        self.assertEqual(self.request("/style.css")[0], 200)
        self.assertEqual(self.request("/app.js")[0], 200)

        status, headers, session = self.request("/api/session")
        self.assertEqual(status, 200)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        fixture = session["state"]["fixture"]
        status, _, proposal = self.request("/api/plan", {
            "wishlist": fixture["wishlist"], "must_do": fixture["must_do"],
        }, cookie)
        self.assertEqual(status, 200)
        self.assertIsNone(proposal["state"]["approved"])
        draft = proposal["state"]["draft"]
        self.assertEqual(len(draft["itinerary"]["stops"]), 5)

        status, _, premature = self.request("/api/repair", {"message": fixture["delay"]}, cookie)
        self.assertEqual(status, 409)
        self.assertEqual(premature["state"]["draft"]["id"], draft["id"])
        self.assertEqual(self.request("/api/approve", {"draft_id": draft["id"]})[0], 409)

        status, _, result = self.request("/api/approve", {"draft_id": draft["id"]}, cookie)
        self.assertEqual(status, 200)
        original = result["state"]["approved"]
        self.assertIsNone(result["state"]["draft"])

        status, _, result = self.request("/api/repair", {"message": fixture["delay"]}, cookie)
        self.assertEqual(status, 200)
        self.assertEqual(result["state"]["approved"], original)
        repair = result["state"]["draft"]
        self.assertEqual(len(repair["itinerary"]["changes"]), 2)

        status, _, result = self.request("/api/approve", {"draft_id": repair["id"]}, cookie)
        self.assertEqual(status, 200)
        self.assertEqual(result["state"]["approved"], repair["itinerary"])
        self.assertIsNone(result["state"]["draft"])
