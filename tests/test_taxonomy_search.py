"""get_taxonomy `query`: resolving a bird name to a speciesCode.

Unsearched, get_taxonomy returns taxonomic order, where most birds sit past
both the 20 entries the text shows and the 5,000 rows structuredContent
keeps — so the search is the only way a caller reaches them. These tests
pin the matching and ranking rules on a small fixture, and the wiring
(validation, defaults, text, structuredContent) through execute_tool.

No network and no bundle: the client's bundle loader is stubbed.
"""

import unittest
from typing import Any, Dict, List, Optional
from unittest.mock import patch

from jsonschema import Draft202012Validator

from core.interfaces import ToolInputError
from plugins.ebird import ebird_client
from plugins.ebird.ebird_client import EBirdClient, search_taxonomy
from plugins.ebird.plugin import EBirdPlugin, _clamp_and_validate
from plugins.ebird.schemas import CAVEAT_NON_SPECIES_TAXA, TAXONOMY_SCHEMA


def _taxon(
    code: str,
    name: str,
    sci: str,
    category: str = "species",
    banding: Optional[List[str]] = None,
    name_codes: Optional[List[str]] = None,
) -> Dict[str, Any]:
    return {
        "speciesCode": code,
        "comName": name,
        "sciName": sci,
        "category": category,
        "bandingCodes": banding or [],
        "comNameCodes": name_codes or [],
        "sciNameCodes": [],
        "order": "Passeriformes",
        "familyComName": "Family",
        "familySciName": "Familidae",
    }


# In taxonomic order, as eBird returns it. The grasswren precedes the robin
# and carries AMRO as a loose name alias, as in the real taxonomy.
_TAXA = [
    _taxon("rupgri1", "R\u00fcppell's Griffon", "Gyps rueppelli"),
    _taxon("rusgra1", "Opalton Grasswren", "Amytornis rowleyi",
           name_codes=["AMRO"]),
    _taxon("raven", "raven sp.", "Corvus sp. (raven sp.)", "spuh"),
    _taxon("comrav", "Common Raven", "Corvus corax", banding=["CORA"]),
    _taxon("bkcchi", "Black-capped Chickadee", "Poecile atricapillus",
           banding=["BCCH"]),
    _taxon("eurrob1", "European Robin", "Erithacus rubecula"),
    _taxon("amerob1", "American Robin (migratorius Group)",
           "Turdus migratorius [migratorius Group]", "issf"),
    _taxon("amerob", "American Robin", "Turdus migratorius",
           banding=["AMRO"]),
    _taxon("norcar", "Northern Cardinal", "Cardinalis cardinalis",
           banding=["NOCA"]),
]


def _codes(query: str) -> List[str]:
    return [e["speciesCode"] for e in search_taxonomy(_TAXA, query)]


class SearchMatchingTests(unittest.TestCase):
    def test_exact_common_name_comes_first_then_its_subspecies(self) -> None:
        self.assertEqual(_codes("American Robin"), ["amerob", "amerob1"])

    def test_case_is_ignored(self) -> None:
        self.assertEqual(_codes("NORTHERN cardinal"), ["norcar"])

    def test_every_word_must_match(self) -> None:
        self.assertEqual(_codes("european robin"), ["eurrob1"])
        self.assertEqual(_codes("northern robin"), [])

    def test_one_word_matches_every_bird_carrying_it(self) -> None:
        self.assertEqual(
            sorted(_codes("robin")), ["amerob", "amerob1", "eurrob1"]
        )

    def test_hyphens_apostrophes_and_accents_are_ignored(self) -> None:
        self.assertEqual(_codes("black capped chickadee"), ["bkcchi"])
        self.assertEqual(_codes("ruppells griffon"), ["rupgri1"])
        self.assertEqual(_codes("R\u00fcppell\u2019s Griffon"), ["rupgri1"])

    def test_scientific_name_matches(self) -> None:
        self.assertEqual(_codes("Turdus migratorius")[0], "amerob")
        self.assertEqual(_codes("corvus corax"), ["comrav"])

    def test_species_code_matches_exactly_and_first(self) -> None:
        self.assertEqual(_codes("comrav"), ["comrav"])
        # 'raven' is itself a speciesCode (the spuh); it must lead, with
        # the name matches still listed after it.
        self.assertEqual(_codes("raven"), ["raven", "comrav"])

    def test_banding_code_beats_a_loose_name_alias(self) -> None:
        self.assertEqual(_codes("AMRO"), ["amerob", "rusgra1"])
        self.assertEqual(_codes("amro"), ["amerob", "rusgra1"])

    def test_full_species_precede_other_categories_within_a_rank(self) -> None:
        found = search_taxonomy(_TAXA, "robin")
        categories = [e["category"] for e in found]
        self.assertEqual(categories, ["species", "species", "issf"])

    def test_blank_and_punctuation_only_queries_match_nothing(self) -> None:
        self.assertEqual(_codes("   "), [])
        self.assertEqual(_codes("--"), [])


class ClientSearchTests(unittest.IsolatedAsyncioTestCase):
    """get_taxonomy over the bundle: `cat` and `query` together."""

    async def asyncSetUp(self) -> None:
        self.client = EBirdClient("test-key")
        ebird_client._bundle_index = None
        patcher = patch.object(
            ebird_client, "_load_bundled_taxonomy", lambda: _TAXA
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(setattr, ebird_client, "_bundle_index", None)

    async def asyncTearDown(self) -> None:
        await self.client.aclose()

    async def test_query_with_no_cat_searches_every_category(self) -> None:
        data, _, params = await self.client.get_taxonomy(
            cat=None, query="american robin"
        )
        self.assertEqual(
            [e["speciesCode"] for e in data], ["amerob", "amerob1"]
        )
        self.assertEqual(params["query"], "american robin")
        self.assertNotIn("cat", params)

    async def test_cat_still_filters_a_search(self) -> None:
        data, _, params = await self.client.get_taxonomy(
            cat="species", query="american robin"
        )
        self.assertEqual([e["speciesCode"] for e in data], ["amerob"])
        self.assertEqual(params["cat"], "species")

    async def test_no_query_is_the_unchanged_listing(self) -> None:
        data, _, params = await self.client.get_taxonomy()
        self.assertEqual(
            [e["speciesCode"] for e in data],
            [e["speciesCode"] for e in _TAXA if e["category"] == "species"],
        )
        self.assertNotIn("query", params)

    async def test_live_response_is_searched_for_other_locales(self) -> None:
        """A non-English locale bypasses the bundle; the search then runs
        over the live response, and `query` is never sent upstream."""
        sent: Dict[str, Any] = {}

        async def _get(endpoint: str, params: Dict[str, Any]):
            sent.update(params)
            return (
                [_taxon("amerob", "Zorzal Robín", "Turdus migratorius"),
                 _taxon("norcar", "Cardenal Norteño", "Cardinalis cardinalis")],
                "https://api.ebird.org/v2/ref/taxonomy/ebird",
                dict(params),
            )

        self.client._get = _get  # type: ignore[method-assign]
        data, _, params = await self.client.get_taxonomy(
            locale="es", cat=None, query="cardenal norteno"
        )
        self.assertEqual([e["speciesCode"] for e in data], ["norcar"])
        self.assertNotIn("query", sent)
        self.assertEqual(params["query"], "cardenal norteno")


class QueryValidationTests(unittest.TestCase):
    def test_query_is_stripped(self) -> None:
        self.assertEqual(
            _clamp_and_validate({"query": "  robin \n"})["query"], "robin"
        )

    def test_blank_query_is_treated_as_omitted(self) -> None:
        self.assertEqual(_clamp_and_validate({"query": "   "}), {})

    def test_non_string_query_rejected(self) -> None:
        for bad in (["robin"], 5, {"a": 1}):
            with self.subTest(query=bad):
                with self.assertRaises(ToolInputError) as ctx:
                    _clamp_and_validate({"query": bad})
                self.assertIn("Invalid query", str(ctx.exception))

    def test_overlong_query_rejected(self) -> None:
        with self.assertRaises(ToolInputError):
            _clamp_and_validate({"query": "x" * 101})


class ToolWiringTests(unittest.IsolatedAsyncioTestCase):
    """execute_tool end to end, with the real client over the fixture."""

    async def asyncSetUp(self) -> None:
        self.plugin = EBirdPlugin({"enabled": True, "api_key": "test-key"})
        self.plugin.client = EBirdClient("test-key")
        self.plugin._initialized = True
        ebird_client._bundle_index = None
        patcher = patch.object(
            ebird_client, "_load_bundled_taxonomy", lambda: _TAXA
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(setattr, ebird_client, "_bundle_index", None)

    async def asyncTearDown(self) -> None:
        assert self.plugin.client is not None
        await self.plugin.client.aclose()

    async def _call(self, arguments: Dict[str, Any]):
        result = await self.plugin.execute_tool("get_taxonomy", arguments)
        self.assertTrue(result.success, result.error_message)
        errors = list(
            Draft202012Validator(TAXONOMY_SCHEMA).iter_errors(
                result.structured_content
            )
        )
        self.assertEqual(errors, [])
        return result.content[0]["text"], result.structured_content

    async def test_query_puts_the_species_code_first(self) -> None:
        text, payload = await self._call({"query": "American Robin"})
        self.assertEqual(payload["rows"][0]["speciesCode"], "amerob")
        self.assertEqual(payload["summary"]["total_count"], 2)
        self.assertIs(payload["summary"]["truncated"], False)
        self.assertEqual(payload["query"]["params"]["query"], "American Robin")
        self.assertIn("amerob | American Robin | Turdus migratorius", text)
        self.assertIn("AMRO", text)

    async def test_search_across_categories_flags_non_species_rows(self) -> None:
        _, payload = await self._call({"query": "American Robin"})
        codes = {c["code"] for c in payload["caveats"]}
        self.assertIn(CAVEAT_NON_SPECIES_TAXA, codes)

    async def test_explicit_cat_narrows_the_search(self) -> None:
        _, payload = await self._call(
            {"query": "American Robin", "cat": "species"}
        )
        self.assertEqual(
            [r["speciesCode"] for r in payload["rows"]], ["amerob"]
        )

    async def test_no_match_is_a_search_miss_not_an_error(self) -> None:
        text, payload = await self._call({"query": "zzzzzz"})
        self.assertEqual(payload["rows"], [])
        self.assertEqual(payload["summary"]["total_count"], 0)
        self.assertIn("No eBird taxonomy entries match 'zzzzzz'", text)
        self.assertIn("search miss", text)

    async def test_a_typo_gets_a_suggestion(self) -> None:
        text, _ = await self._call({"query": "norhtern cardnial"})
        self.assertIn("Did you mean: Northern Cardinal", text)

    async def test_unsearched_listing_points_at_query(self) -> None:
        many = [
            _taxon(f"sp{i:03d}", f"Bird {i}", f"Avis {i}") for i in range(30)
        ]
        with patch.object(
            ebird_client, "_load_bundled_taxonomy", lambda: many
        ):
            text, payload = await self._call({})
        self.assertEqual(payload["summary"]["total_count"], 30)
        self.assertIn("Showing 20 of 30 entries", text)
        self.assertIn("query=", text)

    async def test_tool_advertises_query(self) -> None:
        tool = next(
            t for t in self.plugin.get_tools() if t.name == "get_taxonomy"
        )
        self.assertIn("query", tool.input_schema["properties"])
        self.assertIn("query", tool.description)
        self.assertIn("query=", self.plugin.get_instructions())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
