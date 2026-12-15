"""opencontext-core 1.5.0 keeps the server between Lambda invocations.

Before it, the adapter shut the plugin down after every request, so each
warm invocation built a new EBirdPlugin and a new HTTP client. These tests
drive the real Lambda handler with this repo's plugin and pin what the
plugin now relies on: one plugin and one client per container, and the old
behaviour still available through config.
"""

import json
import unittest
from typing import Any, Dict, List

import server.http_handler as http_handler
from plugins.ebird import plugin as plugin_module
from server.adapters import aws_lambda
from server.adapters.aws_lambda import lambda_handler
from tests.support import HTTPHandlerIsolation


class _Context:
    aws_request_id = "req-1"
    function_name = "fn"
    memory_limit_in_mb = 512


def _event(request_id: int) -> Dict[str, Any]:
    return {
        "httpMethod": "POST",
        "path": "/mcp",
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "tools/call",
                "params": {
                    "name": "ebird__get_recent_observations",
                    "arguments": {"regionCode": "US-AK"},
                },
            }
        ),
    }


class LambdaReuseTests(HTTPHandlerIsolation, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.built: List[Any] = []
        self.closed: List[Any] = []
        test = self

        class _Client:
            def __init__(self, **kwargs: Any) -> None:
                test.built.append(self)

            async def aclose(self) -> None:
                test.closed.append(self)

            async def get_recent_observations(self, **kwargs: Any) -> Any:
                return [], "https://api.ebird.org/v2/data/obs/US-AK/recent", {}

        original = plugin_module.EBirdClient
        plugin_module.EBirdClient = _Client  # type: ignore[misc,assignment]
        self.addCleanup(setattr, plugin_module, "EBirdClient", original)

        aws_lambda._handler = None
        aws_lambda._loop = None
        self.addCleanup(self._close_loop)

    def _close_loop(self) -> None:
        loop = aws_lambda._loop
        if loop is not None and not loop.is_closed():
            loop.close()

    def _configure(self, **extra: Any) -> None:
        http_handler._config = {
            "server_name": "eBird MCP",
            "plugins": {"ebird": {"enabled": True, "api_key": "test-key"}},
            **extra,
        }

    def _call(self, request_id: int) -> Dict[str, Any]:
        response = lambda_handler(_event(request_id), _Context())
        self.assertEqual(response["statusCode"], 200)
        body = json.loads(response["body"])
        self.assertNotIn("error", body)
        return body["result"]

    def test_one_plugin_and_client_serve_every_invocation(self) -> None:
        self._configure()
        for request_id in (1, 2, 3):
            result = self._call(request_id)
            self.assertFalse(result.get("isError"))
        self.assertEqual(len(self.built), 1)
        self.assertEqual(self.closed, [])
        self.assertIsNotNone(http_handler._plugin_manager)

    def test_reuse_can_be_turned_off(self) -> None:
        self._configure(server_reuse_across_invocations=False)
        for request_id in (1, 2):
            self._call(request_id)
        self.assertEqual(len(self.built), 2)
        self.assertEqual(len(self.closed), 2)


if __name__ == "__main__":
    unittest.main()
