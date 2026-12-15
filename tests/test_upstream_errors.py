"""What a caller is told when eBird answers with an error, and what the
client does on the two paths that never used to be exercised: the hotspot
CSV fallback and a call that needs no HTTP at all.

The status-specific wording matters because the caller is a model deciding
what to do next: an unknown speciesCode is fixable by the caller, a 429 is
not, and a 401 is this server's own problem.
"""

import json
import unittest
from typing import Any

import httpx

from plugins.ebird import ebird_client
from plugins.ebird.ebird_client import EBirdClient, _parse_hotspot_text
from plugins.ebird.plugin import EBirdPlugin, _http_error_message


class _Response:
    def __init__(self, text: str, status_code: int) -> None:
        self.text = text
        self.status_code = status_code

    def json(self) -> Any:
        return json.loads(self.text)


def _error(status: int, text: str = "") -> httpx.HTTPStatusError:
    return httpx.HTTPStatusError(
        f"HTTP {status}",
        request=httpx.Request("GET", "https://api.ebird.org/v2/x"),
        response=_Response(text, status),  # type: ignore[arg-type]
    )


_UNKNOWN_SPECIES = json.dumps(
    {
        "errors": [
            {
                "status": "400 BAD_REQUEST",
                "code": "error.data.unknown_species",
                "title": "Field sci of rawDataCmd: Unknown species: zzzzzz",
            }
        ]
    }
)


class HttpErrorMessageTests(unittest.TestCase):
    def test_unknown_species_points_at_the_taxonomy_search(self) -> None:
        msg = _http_error_message(_error(400, _UNKNOWN_SPECIES))
        self.assertTrue(msg.startswith("eBird API HTTP 400"))
        self.assertIn("Unknown species: zzzzzz", msg)
        self.assertIn("get_taxonomy(query=", msg)
        # eBird's title is quoted, not the raw JSON envelope.
        self.assertNotIn('"errors"', msg)

    def test_rate_limit_says_to_wait(self) -> None:
        msg = _http_error_message(_error(429, "Too Many Requests"))
        self.assertTrue(msg.startswith("eBird API HTTP 429"))
        self.assertIn("rate-limiting", msg)
        self.assertIn("Wait", msg)

    def test_refused_key_is_not_blamed_on_the_caller(self) -> None:
        for status in (401, 403):
            with self.subTest(status=status):
                msg = _http_error_message(_error(status))
                self.assertIn("server configuration problem", msg)

    def test_server_error_is_upstream(self) -> None:
        msg = _http_error_message(_error(503, "<html>down</html>"))
        self.assertTrue(msg.startswith("eBird API HTTP 503"))
        self.assertIn("eBird's side", msg)

    def test_not_found_names_the_likely_cause(self) -> None:
        msg = _http_error_message(_error(404))
        self.assertIn("does not recognise", msg)

    def test_a_huge_body_is_clipped(self) -> None:
        msg = _http_error_message(_error(500, "x" * 5000))
        self.assertLess(len(msg), 600)


class UnknownRegionTests(unittest.IsolatedAsyncioTestCase):
    """eBird answers an unrecognised regionCode with 200 and an empty
    list, so the empty body has to say the code is not a real one.
    (tests/test_region_lookup.py covers the other cases.)"""

    async def test_empty_region_result_mentions_the_code(self) -> None:
        plugin = EBirdPlugin({"enabled": True, "api_key": "test-key"})
        await plugin.initialize()
        self.addAsyncCleanup(plugin.shutdown)

        async def _empty(**kwargs: Any) -> Any:
            return [], "https://api.ebird.org/v2/data/obs/US-ZZ/recent", {}

        assert plugin.client is not None
        plugin.client.get_recent_observations = _empty  # type: ignore
        result = await plugin.execute_tool(
            "get_recent_observations", {"regionCode": "US-ZZ"}
        )
        text = result.content[0]["text"]
        self.assertIn("NOT in eBird's region list", text)
        self.assertIn("US-ZZ", text)


class HotspotCsvFallbackTests(unittest.TestCase):
    def test_quoted_name_with_a_comma_keeps_its_columns(self) -> None:
        text = (
            'L123,US,US-AK,US-AK-020,61.15,-150.05,'
            '"Kincaid Park, Anchorage",2026-12-01 09:30,187\n'
        )
        (row,) = _parse_hotspot_text(text, 0.0, 0.0)
        self.assertEqual(row["locId"], "L123")
        self.assertEqual(row["locName"], "Kincaid Park, Anchorage")
        self.assertEqual(row["lat"], 61.15)
        self.assertEqual(row["lng"], -150.05)
        self.assertEqual(row["latestObsDt"], "2026-12-01 09:30")
        self.assertEqual(row["numSpeciesAllTime"], 187)
        self.assertEqual(row["subnational1Code"], "US-AK")

    def test_bare_ids_and_blank_lines(self) -> None:
        rows = _parse_hotspot_text("L1\n\nL2\n", 61.0, -149.0)
        self.assertEqual([r["locId"] for r in rows], ["L1", "L2"])
        self.assertEqual(rows[0]["lat"], 61.0)
        self.assertNotIn("latestObsDt", rows[0])


class LazyHttpClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_bundle_served_call_builds_no_http_client(self) -> None:
        bundle = [
            {"speciesCode": "amerob", "comName": "American Robin",
             "sciName": "Turdus migratorius", "category": "species"}
        ]
        original = ebird_client._load_bundled_taxonomy
        ebird_client._load_bundled_taxonomy = lambda: bundle
        ebird_client._bundle_index = None
        self.addCleanup(
            setattr, ebird_client, "_load_bundled_taxonomy", original
        )
        self.addCleanup(setattr, ebird_client, "_bundle_index", None)

        client = EBirdClient(api_key="test-key")
        data, _, _ = await client.get_taxonomy(query="american robin")
        self.assertEqual(data[0]["speciesCode"], "amerob")
        self.assertIsNone(client._http)
        await client.aclose()  # nothing to close, and it must not raise

    async def test_client_is_built_once_and_closed(self) -> None:
        client = EBirdClient(api_key="test-key")
        first = client._client
        self.assertIs(client._client, first)
        await client.aclose()
        self.assertIsNone(client._http)


if __name__ == "__main__":
    unittest.main()
