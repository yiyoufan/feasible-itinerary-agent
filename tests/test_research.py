import json
import unittest
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import quote

from fia.live import research
from fia.live.research import Destination, Source


CITY = Destination("Guadalajara", "Mexico", 20.6767, -103.3475, "America/Mexico_City", Source("test", "https://example.test"))
OVERPASS_HTML = b"<?xml version='1.0'?><html><body>runtime error: open64</body></html>"


def _json(value: dict) -> bytes:
    return json.dumps(value).encode()


def _http_error(code: int) -> HTTPError:
    return HTTPError("https://example.test", code, "error", {}, BytesIO())


class OfficialLinkTests(unittest.TestCase):
    def test_marked_dead_wiki_link_is_not_rendered_as_an_official_site(self) -> None:
        url = "https://example.test/finish-line"
        for annotation in ("{{dead link|December 2020}}", quote("{{dead link|December 2020}}", safe="")):
            self.assertIsNone(research.public_url(url + annotation))
        self.assertEqual(research.public_url(url + "?q=finish%20line"), url + "?q=finish%20line")


@patch("fia.live.research.time.sleep")
class ProviderRetryTests(unittest.TestCase):
    def test_transient_failures_are_retried_then_succeed(self, sleep) -> None:
        for error in (URLError(TimeoutError("handshake timed out")), _http_error(503), _http_error(429), ConnectionResetError()):
            with self.subTest(error=type(error).__name__), patch("fia.live.research._fetch", side_effect=[error, _json({"ok": 1})]) as fetch:
                body, _ = research._get("https://example.test/api", {"q": "x"})
                self.assertEqual(body, {"ok": 1})
                self.assertEqual(fetch.call_count, 2)

    def test_client_errors_are_not_retried(self, sleep) -> None:
        with patch("fia.live.research._fetch", side_effect=_http_error(404)) as fetch:
            with self.assertRaises(HTTPError):
                research._get("https://example.test/api", {})
        self.assertEqual(fetch.call_count, 1)

    def test_retries_stop_after_the_limit(self, sleep) -> None:
        with patch("fia.live.research._fetch", side_effect=URLError("down")) as fetch:
            with self.assertRaises(URLError):
                research._get("https://example.test/api", {})
        self.assertEqual(fetch.call_count, len(research._RETRY_DELAYS) + 1)


@patch("fia.live.research.time.sleep")
class OverpassMirrorTests(unittest.TestCase):
    def test_skips_mirrors_that_fail_or_return_html(self, sleep) -> None:
        answers = {
            research._OVERPASS_MIRRORS[0]: ConnectionResetError(),
            research._OVERPASS_MIRRORS[1]: OVERPASS_HTML,
            research._OVERPASS_MIRRORS[2]: _json({"elements": [{"type": "node", "id": 1}]}),
        }
        seen = []

        def fetch(url, timeout):
            mirror = url.split("?")[0]
            seen.append(mirror)
            answer = answers[mirror]
            if isinstance(answer, Exception):
                raise answer
            return answer

        with patch("fia.live.research._fetch", side_effect=fetch):
            body = research._overpass("[out:json];node(1);out;", timeout=1)
        self.assertEqual(body["elements"], [{"type": "node", "id": 1}])
        self.assertEqual(seen, list(research._OVERPASS_MIRRORS))

    def test_falls_back_to_photon_when_every_mirror_fails(self, sleep) -> None:
        feature = {
            "properties": {"name": "Museo Regional de Guadalajara", "osm_type": "N", "osm_id": 42},
            "geometry": {"coordinates": [-103.344, 20.677]},
        }

        def fetch(url, timeout):
            if url.startswith(research._PHOTON):
                return _json({"features": [feature] if "tourism%3Amuseum" in url else []})
            return OVERPASS_HTML

        gaps = []
        with patch("fia.live.research._fetch", side_effect=fetch):
            places = research._map_places_with_fallback(CITY, False, gaps)
        self.assertEqual([(p.name, p.category, p.id) for p in places], [("Museo Regional de Guadalajara", "attraction", "osm:node/42")])
        self.assertIn("Photon", gaps[0])


if __name__ == "__main__":
    unittest.main()
