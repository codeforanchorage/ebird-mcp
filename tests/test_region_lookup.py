"""find_region: resolving a place name to an eBird region code.

eBird answers an observation query for a region code it does not
recognise with 200 and an empty list, so a guessed code fails silently.
find_region is how a caller gets a real one. These tests pin the matching
and ranking rules on a small fixture, the shape of the committed region
list, and the wiring (validation, text, structuredContent, the empty
observation body) through execute_tool.

No network: find_region is served from plugins/ebird/data/regions.json.
"""

import json
import unittest
from typing import Any, List
from unittest.mock import patch

from jsonschema import Draft202012Validator

from core.interfaces import ToolInputError
from plugins.ebird import regions
from plugins.ebird.plugin import (
    _REGION_RE,
    EBirdPlugin,
    _clamp_and_validate,
)
from plugins.ebird.schemas import CAVEAT_ROWS_TRUNCATED, REGIONS_SCHEMA

_PAIRS = [
    ["CA", "Canada"],
    ["CA-YT", "Yukon Territory"],
    ["CA-YT-YT", "Yukon"],
    ["CI", "Côte d'Ivoire"],
    ["GB", "United Kingdom"],
    ["GE", "Georgia"],
    ["US", "United States"],
    ["US-AK", "Alaska"],
    ["US-AK-020", "Anchorage Municipality"],
    ["US-AK-122", "Kenai Peninsula Borough"],
    ["US-AK-290", "Yukon-Koyukuk Census Area"],
    ["US-DC", "District of Columbia"],
    ["US-GA", "Georgia"],
    ["US-IL", "Illinois"],
    ["US-IL-031", "Cook"],
    ["US-MN", "Minnesota"],
    ["US-MN-031", "Cook"],
    ["ZM", "Zambia"],
    ["ZM-09", "Lusaka"],
]
_INDEX = regions.build_index(_PAIRS)


def _codes(query: Any, **kwargs: Any) -> List[str]:
    return [r.code for r in regions.search_regions(_INDEX, query, **kwargs)]


class RegionIndexTests(unittest.TestCase):
    def test_type_and_parent_come_from_the_code(self) -> None:
        county = _INDEX.by_code["US-AK-020"]
        self.assertEqual(county.type, "subnational2")
        self.assertEqual(county.parent, "US-AK")
        self.assertEqual(
            county.full_name, "Anchorage Municipality, Alaska, United States"
        )
        country = _INDEX.by_code["US"]
        self.assertEqual(country.type, "country")
        self.assertIsNone(country.parent)
        self.assertEqual(_INDEX.by_code["US-AK"].type, "subnational1")

    def test_malformed_pairs_are_skipped(self) -> None:
        index = regions.build_index([["US", "United States"], ["XX"], 7,
                                     ["YY", None]])
        self.assertEqual([r.code for r in index.regions], ["US"])


class RegionSearchTests(unittest.TestCase):
    def test_a_name_finds_its_code(self) -> None:
        self.assertEqual(_codes("anchorage"), ["US-AK-020"])
        self.assertEqual(_codes("Kenai Peninsula"), ["US-AK-122"])

    def test_a_code_finds_itself_in_any_case(self) -> None:
        self.assertEqual(_codes("US-AK-020"), ["US-AK-020"])
        self.assertEqual(_codes("us-ak"), ["US-AK"])

    def test_an_unknown_code_matches_nothing(self) -> None:
        self.assertEqual(_codes("US-ZZ"), [])

    def test_larger_regions_come_first_on_a_tie(self) -> None:
        self.assertEqual(_codes("georgia"), ["GE", "US-GA"])

    def test_exact_name_outranks_a_longer_one(self) -> None:
        self.assertEqual(
            _codes("yukon"), ["CA-YT-YT", "CA-YT", "US-AK-290"]
        )

    def test_extra_words_name_the_containing_region(self) -> None:
        self.assertEqual(_codes("anchorage alaska"), ["US-AK-020"])
        self.assertEqual(_codes("cook il"), ["US-IL-031"])
        self.assertEqual(_codes("cook minnesota"), ["US-MN-031"])
        self.assertEqual(_codes("alaska us"), ["US-AK"])

    def test_state_abbreviation(self) -> None:
        self.assertEqual(_codes("ak"), ["US-AK"])

    def test_everyday_country_names(self) -> None:
        self.assertEqual(_codes("usa")[0], "US")
        self.assertEqual(_codes("uk")[0], "GB")
        self.assertEqual(_codes("washington dc"), ["US-DC"])

    def test_short_words_do_not_match_inside_other_words(self) -> None:
        self.assertNotIn("ZM-09", _codes("usa"))

    def test_accents_and_punctuation_are_ignored(self) -> None:
        self.assertEqual(_codes("cote d ivoire"), ["CI"])
        self.assertEqual(_codes("yukon koyukuk"), ["US-AK-290"])

    def test_parent_and_type_narrow_the_search(self) -> None:
        self.assertEqual(_codes("cook", parent="US-MN"), ["US-MN-031"])
        self.assertEqual(_codes("georgia", region_type="country"), ["GE"])
        self.assertEqual(_codes("yukon", parent="US"), ["US-AK-290"])

    def test_no_query_lists_what_the_parent_contains(self) -> None:
        self.assertEqual(
            _codes(None, parent="US-AK"),
            ["US-AK-020", "US-AK-122", "US-AK-290"],
        )
        # Direct children only, unless a level is asked for.
        self.assertEqual(
            _codes(None, parent="CA"), ["CA-YT"]
        )
        self.assertEqual(
            _codes(None, parent="CA", region_type="subnational2"),
            ["CA-YT-YT"],
        )
        self.assertEqual(_codes(None), [])

    def test_typo_suggestions(self) -> None:
        def suggest(query: str) -> List[str]:
            return [
                r.code for r in regions.suggest_region_names(_INDEX, query)
            ]

        self.assertIn("US-AK", suggest("alsaka"))
        # 'Anchorage Municipality' is not close to 'anchorge' as a whole
        # name; the word-by-word pass finds it.
        self.assertIn("US-AK-020", suggest("anchorge"))
        self.assertEqual(suggest("zzzzzz"), [])


class BundledRegionListTests(unittest.TestCase):
    """The committed file itself."""

    @classmethod
    def setUpClass(cls) -> None:
        with open(regions._REGIONS_PATH, encoding="utf-8") as f:
            cls.pairs = json.load(f)
        cls.index = regions.build_index(cls.pairs)

    def test_every_code_is_a_valid_region_code(self) -> None:
        bad = [c for c, _ in self.pairs if not _REGION_RE.fullmatch(c)]
        self.assertEqual(bad, [])

    def test_every_region_has_its_parent(self) -> None:
        orphans = [
            r.code for r in self.index.regions
            if r.parent and r.parent not in self.index.by_code
        ]
        self.assertEqual(orphans, [])

    def test_it_is_the_whole_world(self) -> None:
        by_type = {t: 0 for t in regions.REGION_TYPES}
        for region in self.index.regions:
            by_type[region.type] += 1
        self.assertGreater(by_type["country"], 200)
        self.assertGreater(by_type["subnational1"], 3000)
        self.assertGreater(by_type["subnational2"], 10000)
        self.assertEqual(
            self.index.by_code["US-AK-020"].full_name,
            "Anchorage Municipality, Alaska, United States",
        )


class FindRegionToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.plugin = EBirdPlugin({"enabled": True, "api_key": "test-key"})
        await self.plugin.initialize()
        self.addAsyncCleanup(self.plugin.shutdown)

    async def _call(self, **arguments: Any) -> Any:
        return await self.plugin.execute_tool("find_region", arguments)

    def _valid(self, result: Any) -> dict:
        payload = result.structured_content
        self.assertIsNotNone(payload)
        errors = list(Draft202012Validator(REGIONS_SCHEMA).iter_errors(payload))
        self.assertEqual(errors, [])
        return payload

    async def test_a_name_resolves_to_a_code(self) -> None:
        result = await self._call(query="kenai peninsula")
        self.assertTrue(result.success)
        payload = self._valid(result)
        self.assertEqual(payload["rows"][0], {
            "code": "US-AK-122",
            "name": "Kenai Peninsula Borough",
            "fullName": "Kenai Peninsula Borough, Alaska, United States",
            "type": "subnational2",
            "parent": "US-AK",
        })
        self.assertEqual(payload["summary"]["total_count"], 1)
        self.assertFalse(payload["summary"]["truncated"])
        text = result.content[0]["text"]
        self.assertIn("US-AK-122 | Kenai Peninsula Borough", text)
        self.assertIn("Alaska, United States", text)

    async def test_no_http_client_is_built(self) -> None:
        await self._call(query="alaska")
        assert self.plugin.client is not None
        self.assertIsNone(self.plugin.client._http)

    async def test_zero_matches_is_a_valid_empty_envelope(self) -> None:
        result = await self._call(query="zzzzzzzz")
        self.assertTrue(result.success)
        payload = self._valid(result)
        self.assertEqual(payload["rows"], [])
        self.assertEqual(payload["summary"]["total_count"], 0)
        self.assertIn("No eBird regions", result.content[0]["text"])

    async def test_a_typo_gets_suggestions(self) -> None:
        result = await self._call(query="anchorge")
        text = result.content[0]["text"]
        self.assertIn("Did you mean", text)
        self.assertIn("US-AK-020", text)

    async def test_an_unknown_code_is_called_out(self) -> None:
        result = await self._call(query="us-zz")
        text = result.content[0]["text"]
        self.assertIn("'US-ZZ' is not an eBird region code", text)
        self.assertEqual(self._valid(result)["rows"], [])

    async def test_a_hotspot_id_is_redirected(self) -> None:
        result = await self._call(query="L99381")
        self.assertIn("get_nearby_hotspots", result.content[0]["text"])

    async def test_parent_lists_its_regions(self) -> None:
        result = await self._call(parent="us-ak")
        payload = self._valid(result)
        self.assertEqual(payload["query"]["params"]["parent"], "US-AK")
        self.assertEqual(payload["summary"]["total_count"], 30)
        self.assertTrue(all(r["parent"] == "US-AK" for r in payload["rows"]))

    async def test_max_results_truncates_and_says_so(self) -> None:
        result = await self._call(
            parent="US", type="subnational2", maxResults=10
        )
        payload = self._valid(result)
        self.assertEqual(payload["summary"]["returned"], 10)
        self.assertGreater(payload["summary"]["total_count"], 3000)
        self.assertTrue(payload["summary"]["truncated"])
        self.assertIn(
            CAVEAT_ROWS_TRUNCATED, [c["code"] for c in payload["caveats"]]
        )

    async def test_a_complete_result_has_no_truncation_caveat(self) -> None:
        payload = self._valid(await self._call(query="alaska"))
        self.assertEqual(payload["caveats"], [])

    async def test_query_or_parent_is_required(self) -> None:
        result = await self._call()
        self.assertFalse(result.success)
        self.assertIn("needs `query`", result.error_message)

    async def test_type_country_alone_lists_the_countries(self) -> None:
        payload = self._valid(await self._call(type="country", maxResults=500))
        self.assertGreater(payload["summary"]["total_count"], 200)
        self.assertTrue(all(r["type"] == "country" for r in payload["rows"]))

    async def test_an_unknown_parent_is_a_caller_error(self) -> None:
        with self.assertLogs("plugins.ebird.plugin", "WARNING") as logs:
            result = await self._call(query="cook", parent="US-ZZ")
        self.assertFalse(result.success)
        self.assertIn("Unknown parent region: 'US-ZZ'", result.error_message)
        self.assertIn("find_region(parent='US')", result.error_message)
        self.assertFalse(any(r.exc_info for r in logs.records))

    async def test_a_missing_list_is_an_error_not_an_empty_result(self) -> None:
        with patch.object(regions, "load_index", return_value=None):
            result = await self._call(query="alaska")
        self.assertFalse(result.success)
        self.assertIn("region list is not available", result.error_message)


class RegionArgumentValidationTests(unittest.TestCase):
    def test_parent_is_upper_cased(self) -> None:
        self.assertEqual(
            _clamp_and_validate({"parent": " us-ak "})["parent"], "US-AK"
        )

    def test_bad_parent_is_rejected(self) -> None:
        for bad in ("../US", "US-AK-020", "L123", "alaska", 5, ["US"]):
            with self.subTest(parent=bad):
                with self.assertRaises(ToolInputError):
                    _clamp_and_validate({"parent": bad})

    def test_bad_type_is_rejected(self) -> None:
        for bad in ("county", "state", 1, ["country"]):
            with self.subTest(type=bad):
                with self.assertRaises(ToolInputError):
                    _clamp_and_validate({"type": bad})


class EmptyObservationRegionNoteTests(unittest.IsolatedAsyncioTestCase):
    """An empty region result now says whether the code itself is real."""

    async def _empty_result(self, region: str) -> str:
        plugin = EBirdPlugin({"enabled": True, "api_key": "test-key"})
        await plugin.initialize()
        self.addAsyncCleanup(plugin.shutdown)

        async def _empty(**kwargs: Any) -> Any:
            return [], f"https://api.ebird.org/v2/data/obs/{region}/recent", {}

        assert plugin.client is not None
        plugin.client.get_recent_observations = _empty  # type: ignore
        result = await plugin.execute_tool(
            "get_recent_observations", {"regionCode": region}
        )
        return result.content[0]["text"]

    async def test_a_code_not_in_the_list_is_flagged(self) -> None:
        text = await self._empty_result("US-ZZ")
        self.assertIn("'US-ZZ' is NOT in eBird's region list", text)
        self.assertIn("find_region", text)

    async def test_a_real_code_is_confirmed(self) -> None:
        text = await self._empty_result("US-AK-020")
        self.assertIn(
            "'US-AK-020' is Anchorage Municipality, Alaska, United States",
            text,
        )
        self.assertNotIn("NOT in eBird's region list", text)

    async def test_a_hotspot_id_is_not_judged_by_the_region_list(self) -> None:
        text = await self._empty_result("L99381")
        self.assertNotIn("NOT in eBird's region list", text)
        self.assertIn("L-code", text)

    async def test_without_the_list_the_note_stays_generic(self) -> None:
        with patch.object(regions, "load_index", return_value=None):
            text = await self._empty_result("US-ZZ")
        self.assertIn("does not recognise", text)
