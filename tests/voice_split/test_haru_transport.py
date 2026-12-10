"""Verify the Haru connector keeps the selected destination and bounded I/O."""

import unittest
from unittest.mock import AsyncMock, patch

from reachy_subconscious_expression_app.conversation import haru_client


class HaruTransport(unittest.IsolatedAsyncioTestCase):
    async def test_builtin_connection_options(self):
        url = "ws://127.0.0.1:9/v1/dialogue"
        connect = AsyncMock(side_effect=OSError)
        with (
            patch.object(haru_client, "_HaruConnect", connect),
            patch.object(haru_client, "_SUPPORTS_PROXY_OPTION", True),
        ):
            self.assertFalse(await haru_client.HaruClient(url).start())
        connect.assert_awaited_once_with(
            url, max_size=131072, compression=None, open_timeout=5.0,
            close_timeout=0.5, ping_interval=None, proxy=None,
        )

    async def test_explicitly_injected_connector_keeps_its_own_proxy_policy(self):
        url = "ws://127.0.0.1:9/v1/dialogue"
        connect = AsyncMock(side_effect=OSError)
        self.assertFalse(await haru_client.HaruClient(url, connect=connect).start())
        self.assertNotIn("proxy", connect.await_args.kwargs)

    def test_does_not_follow_a_rejected_handshake(self):
        failure = RuntimeError("handshake rejected")
        self.assertIs(haru_client._HaruConnect.process_redirect(None, failure), failure)
