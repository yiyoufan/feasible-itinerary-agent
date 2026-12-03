import json
import os
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from fia.contracts import RequestError
from fia.llm.parley import ParleyParser, ParleySettings


class ParleySetupTests(unittest.TestCase):
    def test_env_file_and_process_overrides_keep_secrets_local(self) -> None:
        file_contents = (
            "# Local config\n"
            "PARLEY_BASE_URL=https://parley.api.mit.edu/v1\n"
            "PARLEY_API_KEY='file-key'\n"
            "PARLEY_MODEL=file-model\n"
        )
        with (
            patch.dict(os.environ, {"PARLEY_MODEL": "process-model"}, clear=True),
            patch.object(Path, "read_text", return_value=file_contents),
        ):
            settings = ParleySettings.from_environment(Path(".env"))
            self.assertNotIn("PARLEY_API_KEY", os.environ)

        self.assertEqual(settings.base_url, "https://parley.api.mit.edu/v1")
        self.assertEqual(settings.api_key, "file-key")
        self.assertEqual(settings.model, "process-model")
        self.assertNotIn("file-key", repr(settings))

    def test_missing_settings_identify_the_variable_by_name(self) -> None:
        with (
            patch.dict(os.environ, {"PARLEY_BASE_URL": "https://parley.api.mit.edu/v1"}, clear=True),
            patch.object(Path, "read_text", return_value="PARLEY_API_KEY=\nPARLEY_MODEL=some-model"),
            self.assertRaisesRegex(ValueError, r"Set PARLEY_API_KEY in \.env"),
        ):
            ParleySettings.from_environment(Path(".env"))


class ParleyChatCompletionsTests(unittest.TestCase):
    settings = ParleySettings("https://parley.api.mit.edu/v1/", "test-key", "openai/test-model")

    def test_uses_documented_endpoint_messages_and_selected_model(self) -> None:
        text = "We got held up at breakfast for half an hour."
        output = json.dumps({"minutes": 30, "evidence": "half an hour"})
        envelope = {"choices": [{"message": {"content": output}}]}
        with patch("fia.llm.parley._HTTP.open", return_value=BytesIO(json.dumps(envelope).encode())) as send:
            event = ParleyParser(self.settings).delay_event(text)

        self.assertEqual(event.minutes, 30)
        send.assert_called_once()
        request = send.call_args.args[0]
        body = json.loads(request.data)
        self.assertEqual(request.full_url, "https://parley.api.mit.edu/v1/chat/completions")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(body["model"], "openai/test-model")
        system, user = body["messages"]
        self.assertEqual(system["role"], "system")
        self.assertIn("# Delay extraction", system["content"])
        self.assertEqual(user, {"role": "user", "content": json.dumps({"text": text})})
        self.assertGreater(send.call_args.kwargs["timeout"], 0)

    def test_converts_auth_rejection_to_a_safe_error(self) -> None:
        response = BytesIO(b"provider details with test-key")
        error = HTTPError(self.settings.base_url, 401, "Unauthorized", None, response)
        with (
            patch("fia.llm.parley._HTTP.open", side_effect=error),
            self.assertRaisesRegex(RequestError, "Parley rejected the API key") as result,
        ):
            ParleyParser(self.settings).wishlist_entries("Tile Museum")
        self.assertNotIn("test-key", str(result.exception))
        self.assertTrue(response.closed)

    def test_reports_timeouts_and_malformed_completions(self) -> None:
        parser = ParleyParser(self.settings)
        with (
            patch("fia.llm.parley._HTTP.open", side_effect=URLError(TimeoutError())),
            self.assertRaisesRegex(RequestError, "Parley took too long"),
        ):
            parser.wishlist_entries("Tile Museum")

        for payload in (b"{}", b'{"choices":[{"message":{"content":"not JSON"}}]}'):
            with (
                self.subTest(payload=payload),
                patch("fia.llm.parley._HTTP.open", return_value=BytesIO(payload)),
                self.assertRaisesRegex(RequestError, "invalid JSON completion"),
            ):
                parser.wishlist_entries("Tile Museum")
