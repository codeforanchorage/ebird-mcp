"""get_species_list: every bird eBird has on record for a region.

eBird's /product/spplist/{regionCode} returns bare speciesCodes. The names
come from the bundled taxonomy, and the list holds hybrids and forms as
well as species, so the tests pin the join, the species count, the
`query` filter and the three empty results that must not read alike.

No network: the eBird call and the taxonomy bundle are both stubbed.
"""

import unittest
from typing import Any, List, Optional
from unittest.mock import patch

from jsonschema import Draft202012Validator

from plugins.ebird import ebird_client, regions
from plugins.ebird.plugin import EBirdPlugin
from plugins.ebird.schemas import (
    CAVEAT_NON_SPECIES_TAXA,
    SPECIES_LIST_SCHEMA,
)


def _taxon(code: str, name: str, sci: str, category: str, family: str) -> dict:
    return {
        "speciesCode": code,
        "comName": name,
        "sciName": sci,
        "category": category,
        "familyComName": family,
        "familySciName": family.upper(),
        "order": "Someiformes",
        "bandingCodes": [],
        "taxonOrder": 1.0,
    }


_TAXA = [
    _taxon("ostric2", "Common Ostrich", "Struthio camelus", "species",
           "Ostriches"),
    _taxon("snogoo", "Snow Goose", "Anser caerulescens", "species",
           "Ducks, Geese, and Waterfowl"),
    _taxon("cangoo", "Canada Goose", "Branta canadensis", "species",
           "Ducks, Geese, and Waterfowl"),
    _taxon("x00414", "Snow x Canada Goose (hybrid)",
           "Anser caerulescens x Branta canadensis", "hybrid",
           "Ducks, Geese, and Waterfowl"),
    _taxon("stseag", "Steller's Sea-Eagle", "Haliaeetus pelagicus",
           "species", "Hawks, Eagles, and Kites"),
]

_URL = "https://api.ebird.org/v2/product/spplist/"


class SpeciesListToolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.plugin = EBirdPlugin({"enabled": True, "api_key": "test-key"})
        await self.plugin.initialize()
        self.addAsyncCleanup(self.plugin.shutdown)
        self.codes: List[Any] = ["snogoo", "cangoo", "x00414", "stseag"]
        self.requested: List[str] = []
        self._use_bundle(_TAXA)

        async def _get(endpoint: str, params: Any = None, **_: Any) -> Any:
            self.requested.append(endpoint)
            return list(self.codes), f"https://api.ebird.org/v2{endpoint}", {}

        assert self.plugin.client is not None
        self.plugin.client._get = _get  # type: ignore[method-assign]

    def _use_bundle(self, bundle: Optional[list]) -> None:
        patcher = patch.object(
            ebird_client, "_load_bundled_taxonomy", lambda: bundle
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        ebird_client._bundle_index = None
        self.addCleanup(setattr, ebird_client, "_bundle_index", None)

    async def _call(self, **arguments: Any) -> Any:
        return await self.plugin.execute_tool("get_species_list", arguments)

    def _valid(self, result: Any) -> dict:
        self.assertTrue(result.success, result.error_message)
        payload = result.structured_content
        self.assertIsNotNone(payload)
        errors = list(
            Draft202012Validator(SPECIES_LIST_SCHEMA).iter_errors(payload)
        )
        self.assertEqual(errors, [])
        return payload

    async def test_codes_are_named_from_the_bundle(self) -> None:
        result = await self._call(regionCode="US-AK-020")
        payload = self._valid(result)
        self.assertEqual(self.requested, ["/product/spplist/US-AK-020"])
        self.assertEqual(payload["query"]["source"], _URL + "US-AK-020")
        self.assertEqual(payload["rows"][0], {
            "speciesCode": "snogoo",
            "comName": "Snow Goose",
            "sciName": "Anser caerulescens",
            "category": "species",
            "familyComName": "Ducks, Geese, and Waterfowl",
            "familySciName": "DUCKS, GEESE, AND WATERFOWL",
            "order": "Someiformes",
        })
        self.assertEqual(
            [r["speciesCode"] for r in payload["rows"]], self.codes
        )

    async def test_species_are_counted_apart_from_hybrids(self) -> None:
        result = await self._call(regionCode="US-AK-020")
        payload = self._valid(result)
        summary = payload["summary"]
        self.assertEqual(summary["total_count"], 4)
        self.assertEqual(summary["region_total"], 4)
        self.assertFalse(summary["truncated"])
        self.assertEqual(summary["categories"], {"species": 3, "hybrid": 1})
        self.assertIn(
            CAVEAT_NON_SPECIES_TAXA, [c["code"] for c in payload["caveats"]]
        )
        text = result.content[0]["text"]
        self.assertIn("3 species, plus 1 hybrid", text)
        self.assertIn("Anchorage Municipality, Alaska, United States", text)
        self.assertIn(
            "Ducks, Geese, and Waterfowl (3): Snow Goose (snogoo); "
            "Canada Goose (cangoo)",
            text,
        )

    async def test_a_species_only_list_has_no_caveat(self) -> None:
        self.codes = ["snogoo", "stseag"]
        payload = self._valid(await self._call(regionCode="US-AK"))
        self.assertEqual(payload["caveats"], [])

    async def test_query_keeps_only_matching_birds(self) -> None:
        result = await self._call(regionCode="US-AK", query="sea eagle")
        payload = self._valid(result)
        self.assertEqual(
            [r["speciesCode"] for r in payload["rows"]], ["stseag"]
        )
        self.assertEqual(payload["summary"]["total_count"], 1)
        self.assertEqual(payload["summary"]["region_total"], 4)
        self.assertEqual(payload["query"]["params"], {"query": "sea eagle"})
        text = result.content[0]["text"]
        self.assertIn("1 of the 4 taxa", text)
        self.assertIn("stseag | Steller's Sea-Eagle", text)

    async def test_a_known_bird_not_on_the_list_is_a_missing_record(
        self,
    ) -> None:
        result = await self._call(regionCode="US-AK", query="ostrich")
        payload = self._valid(result)
        self.assertEqual(payload["rows"], [])
        self.assertEqual(payload["summary"]["total_count"], 0)
        self.assertEqual(payload["summary"]["region_total"], 4)
        text = result.content[0]["text"]
        self.assertIn("None of the 4 taxa", text)
        self.assertIn("eBird does know the name (Common Ostrich)", text)
        self.assertNotIn("region list", text)

    async def test_text_matching_no_bird_is_called_a_spelling_problem(
        self,
    ) -> None:
        result = await self._call(regionCode="US-AK", query="ostrch")
        self._valid(result)
        text = result.content[0]["text"]
        self.assertIn("matches nothing in eBird's taxonomy either", text)
        self.assertIn("Did you mean: Common Ostrich", text)

    async def test_an_unknown_region_is_flagged_not_read_as_no_birds(
        self,
    ) -> None:
        self.codes = []
        result = await self._call(regionCode="US-ZZ")
        payload = self._valid(result)
        self.assertEqual(payload["rows"], [])
        self.assertEqual(payload["summary"]["region_total"], 0)
        text = result.content[0]["text"]
        self.assertIn("eBird lists no birds for 'US-ZZ'", text)
        self.assertIn("'US-ZZ' is NOT in eBird's region list", text)

    async def test_an_empty_list_for_a_real_region_says_the_code_is_valid(
        self,
    ) -> None:
        self.codes = []
        result = await self._call(regionCode="US-AK-020", query="goose")
        text = result.content[0]["text"]
        self.assertIn("The code is valid", text)
        self.assertNotIn("NOT in eBird's region list", text)

    async def test_a_code_the_bundle_lacks_keeps_its_row(self) -> None:
        self.codes = ["snogoo", "newbrd1"]
        result = await self._call(regionCode="US-AK")
        payload = self._valid(result)
        self.assertEqual(payload["rows"][1], {
            "speciesCode": "newbrd1",
            "comName": None,
            "sciName": None,
            "category": None,
            "familyComName": None,
            "familySciName": None,
            "order": None,
        })
        self.assertEqual(payload["summary"]["categories"], {"species": 1})
        self.assertIn("newbrd1", result.content[0]["text"])

    async def test_without_a_bundle_the_codes_still_come_back(self) -> None:
        self._use_bundle(None)
        result = await self._call(regionCode="US-AK")
        payload = self._valid(result)
        self.assertEqual(
            [r["speciesCode"] for r in payload["rows"]], self.codes
        )
        self.assertTrue(all(r["comName"] is None for r in payload["rows"]))
        self.assertEqual(payload["summary"]["categories"], {})
        self.assertIn("names are not available", result.content[0]["text"])

    async def test_without_the_region_list_the_place_is_the_bare_code(
        self,
    ) -> None:
        with patch.object(regions, "load_index", return_value=None):
            result = await self._call(regionCode="US-AK")
        self._valid(result)
        self.assertIn("4 taxa for US-AK:", result.content[0]["text"])

    async def test_a_hotspot_id_is_accepted(self) -> None:
        self._valid(await self._call(regionCode="L99381"))
        self.assertEqual(self.requested, ["/product/spplist/L99381"])

    async def test_region_code_is_required_and_validated(self) -> None:
        missing = await self._call()
        self.assertFalse(missing.success)
        self.assertIn("regionCode", missing.error_message)
        for bad in ("world", "../US", "us-ak"):
            with self.subTest(regionCode=bad):
                result = await self._call(regionCode=bad)
                self.assertFalse(result.success)
                self.assertIn("Invalid regionCode", result.error_message)
        self.assertEqual(self.requested, [])

    async def test_non_string_codes_from_upstream_are_dropped(self) -> None:
        self.codes = ["snogoo", None, 7, {"x": 1}]
        payload = self._valid(await self._call(regionCode="US-AK"))
        self.assertEqual(
            [r["speciesCode"] for r in payload["rows"]], ["snogoo"]
        )


if __name__ == "__main__":
    unittest.main()
