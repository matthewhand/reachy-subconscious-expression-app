"""Check that Haru diagnostics omit provider-supplied private details."""
import json
import unittest

from reachy_subconscious_expression_app.conversation.haru_client import HaruClient


class HaruLogPrivacy(unittest.IsolatedAsyncioTestCase):
    async def test_connect_exception_body_is_not_logged(self):
        async def connect(*_args, **_kwargs):
            raise RuntimeError("fixture-private-diagnostic")

        client = HaruClient("ws://127.0.0.1:9/v1/dialogue", connect=connect)
        with self.assertLogs("haru_client", level="WARNING") as records:
            self.assertFalse(await client.start())
        self.assertEqual(client.last_error, "connect failed: RuntimeError")
        self.assertNotIn("fixture-private-diagnostic", str(records.output))

    async def test_provider_error_fields_and_unparsed_payload_are_omitted(self):
        client = HaruClient("ws://127.0.0.1:9/v1/dialogue")
        with self.assertLogs("haru_client", level="WARNING") as records:
            msg = {"type": "error", "error": {"code": "private-code", "message": "private-message"}}
            self.assertEqual(client._on_text(json.dumps(msg))["code"], "provider_error")
            self.assertEqual(client._on_text('{"type":"error","error":["private-shape"]}')["code"], "provider_error")
            self.assertEqual(client._on_text('{"type":"error","error":{"param":"conversation_in_progress"}}')["code"], "busy")
        self.assertEqual(client._on_text("private-malformed")["type"], "unparsed")
        self.assertNotIn("private-", str(records.output))
        self.assertNotIn("private-", str(client.trace.events))
