"""`detail`: a query parameter, on the two notable endpoints only.

eBird takes ``?detail=full`` on /recent/notable and /geo/recent/notable.
There is no "/detailed" path: appended to /recent it is read as a
speciesCode ("Unknown species: detailed", HTTP 400) and appended to
/recent/notable it 404s. These tests pin the request each tool makes.
"""

import unittest
from typing import Any, Dict, List, Tuple

from jsonschema import Draft202012Validator

from plugins.ebird.ebird_client import EBirdClient
from plugins.ebird.plugin import EBirdPlugin
from plugins.ebird.schemas import OBSERVATIONS_SCHEMA


_FULL_ROW = {
    "speciesCode": "sptowh", "comName": "Spotted Towhee",
    "sciName": "Pipilo maculatus", "locId": "L1", "locName": "Test Park",
    "obsDt": "2026-05-12 08:00", "howMany": 1, "lat": 61.2, "lng": -149.9,
    "obsValid": False, "obsReviewed": False, "locationPrivate": False,
    "subnational2Code": "US-AK-020", "subnational2Name": "Anchorage",
    "subnational1Code": "US-AK", "subnational1Name": "Alaska",
    "countryCode": "US", "countryName": "United States",
    "userDisplayName": "Jane Doe", "firstName": "Jane", "lastName": "Doe",
    "subId": "S1", "obsId": "OBS1", "checklistId": "CL1",
    "presenceNoted": False, "hasComments": True, "hasRichMedia": True,
}


def _plugin(
    rows: List[Dict[str, Any]], **config: Any
) -> Tuple[EBirdPlugin, List[Dict[str, Any]]]:
    """A plugin over the real client, with only the HTTP call replaced."""
    plugin = EBirdPlugin({"enabled": True, "api_key": "test-key", **config})
    client = EBirdClient("test-key")
    calls: List[Dict[str, Any]] = []

    async def _get(endpoint: str, params: Dict[str, Any]):
        sent = {k: v for k, v in params.items() if v is not None}
        calls.append({"endpoint": endpoint, "params": sent})
        return rows, f"https://api.ebird.org/v2{endpoint}", sent

    client._get = _get  # type: ignore[method-assign]
    plugin.client = client
    plugin._initialized = True
    return plugin, calls


class DetailRequestTests(unittest.IsolatedAsyncioTestCase):
    async def _call(self, tool: str, arguments: Dict[str, Any], **config: Any):
        plugin, calls = _plugin([dict(_FULL_ROW)], **config)
        try:
            result = await plugin.execute_tool(tool, arguments)
        finally:
            assert plugin.client is not None
            await plugin.client.aclose()
        return result, calls

    async def test_notable_full_is_a_query_parameter(self) -> None:
        result, calls = await self._call(
            "get_notable_observations",
            {"regionCode": "US-AK", "detail": "full"},
        )
        self.assertTrue(result.success, result.error_message)
        self.assertEqual(calls[0]["endpoint"], "/data/obs/US-AK/recent/notable")
        self.assertEqual(calls[0]["params"]["detail"], "full")

    async def test_nearby_notable_full_is_a_query_parameter(self) -> None:
        result, calls = await self._call(
            "get_nearby_notable_observations",
            {"lat": 61.2, "lng": -149.9, "detail": "full"},
        )
        self.assertTrue(result.success, result.error_message)
        self.assertEqual(calls[0]["endpoint"], "/data/obs/geo/recent/notable")
        self.assertEqual(calls[0]["params"]["detail"], "full")

    async def test_simple_sends_no_detail_parameter(self) -> None:
        for arguments in ({"regionCode": "US-AK"},
                          {"regionCode": "US-AK", "detail": "simple"}):
            with self.subTest(arguments=arguments):
                _, calls = await self._call(
                    "get_notable_observations", arguments
                )
                self.assertNotIn("detail", calls[0]["params"])

    async def test_no_endpoint_path_ever_contains_detailed(self) -> None:
        for tool, arguments in (
            ("get_notable_observations",
             {"regionCode": "US-AK", "detail": "full"}),
            ("get_nearby_notable_observations",
             {"lat": 61.2, "lng": -149.9, "detail": "full"}),
            ("get_recent_observations", {"regionCode": "US-AK"}),
        ):
            with self.subTest(tool=tool):
                _, calls = await self._call(tool, arguments)
                self.assertNotIn("detailed", calls[0]["endpoint"])

    async def test_full_on_a_tool_without_it_is_a_readable_rejection(self) -> None:
        result, calls = await self._call(
            "get_recent_observations",
            {"regionCode": "US-AK", "detail": "full"},
        )
        self.assertFalse(result.success)
        self.assertIn("get_notable_observations", result.error_message or "")
        self.assertEqual(calls, [], "no upstream call for a rejected request")

    async def test_simple_on_a_tool_without_detail_is_harmless(self) -> None:
        result, calls = await self._call(
            "get_recent_observations",
            {"regionCode": "US-AK", "detail": "simple"},
        )
        self.assertTrue(result.success, result.error_message)
        self.assertNotIn("detail", calls[0]["params"])

    async def test_only_the_notable_tools_advertise_detail(self) -> None:
        plugin, _ = _plugin([])
        offering = {
            t.name for t in plugin.get_tools()
            if "detail" in t.input_schema.get("properties", {})
        }
        assert plugin.client is not None
        await plugin.client.aclose()
        self.assertEqual(
            offering,
            {"get_notable_observations", "get_nearby_notable_observations"},
        )


class FullDetailOutputTests(unittest.IsolatedAsyncioTestCase):
    async def _call(self, **config: Any):
        plugin, calls = _plugin([dict(_FULL_ROW)], **config)
        try:
            result = await plugin.execute_tool(
                "get_notable_observations",
                {"regionCode": "US-AK", "detail": "full"},
            )
        finally:
            assert plugin.client is not None
            await plugin.client.aclose()
        self.assertTrue(result.success, result.error_message)
        return result, calls

    async def test_full_rows_conform_and_carry_the_extra_fields(self) -> None:
        result, _ = await self._call()
        errors = list(
            Draft202012Validator(OBSERVATIONS_SCHEMA).iter_errors(
                result.structured_content
            )
        )
        self.assertEqual(errors, [])
        row = result.structured_content["rows"][0]
        self.assertEqual(row["subnational2Name"], "Anchorage")
        self.assertEqual(row["obsId"], "OBS1")
        self.assertIs(row["hasRichMedia"], True)

    async def test_observer_names_never_reach_structured_content(self) -> None:
        for config in ({}, {"include_observer_name": True}):
            with self.subTest(config=config):
                result, _ = await self._call(**config)
                row = result.structured_content["rows"][0]
                for field in ("userDisplayName", "firstName", "lastName"):
                    self.assertNotIn(field, row)

    async def test_observer_name_hidden_from_text_by_default(self) -> None:
        result, _ = await self._call()
        self.assertNotIn("Jane Doe", result.content[0]["text"])

    async def test_configured_observer_name_requests_full_detail(self) -> None:
        """include_observer_name can only work with detail=full, so the
        notable tools ask for it even when the caller did not."""
        plugin, calls = _plugin(
            [dict(_FULL_ROW)], include_observer_name=True
        )
        try:
            result = await plugin.execute_tool(
                "get_notable_observations", {"regionCode": "US-AK"}
            )
        finally:
            assert plugin.client is not None
            await plugin.client.aclose()
        self.assertEqual(calls[0]["params"]["detail"], "full")
        self.assertIn("Observer: Jane Doe", result.content[0]["text"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
