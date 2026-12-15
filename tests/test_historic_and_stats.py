"""get_historic_observations and get_checklist_stats: one past day.

Both take a region and a date. eBird answers a date that does not exist
with HTTP 500 and a hotspot L-code's stats with zeros, so the tests pin
that neither reaches eBird, along with the request paths, the whole-day
default for the historic list and how a zero-checklist day is worded.

No network: the eBird call is stubbed at EBirdClient._get.
"""

import datetime as dt
import unittest
from typing import Any, Dict, List
from unittest.mock import patch

from jsonschema import Draft202012Validator

from core.interfaces import ToolInputError
from plugins.ebird import plugin as plugin_module
from plugins.ebird.plugin import EBirdPlugin, _clamp_and_validate
from plugins.ebird.schemas import (
    CAVEAT_ABSENCE_OF_EVIDENCE,
    CAVEAT_LOW_SURVEY_EFFORT,
    CAVEAT_ONE_RECORD_PER_SPECIES,
    CAVEAT_POSSIBLY_TRUNCATED,
    CAVEAT_WINDOW_STALENESS,
    CHECKLIST_STATS_SCHEMA,
    OBSERVATIONS_SCHEMA,
)

_TODAY = dt.datetime(2026, 12, 15, 12, 0)


def _obs(code: str, sub_id: str) -> Dict[str, Any]:
    return {
        "speciesCode": code,
        "comName": f"Bird {code}",
        "sciName": f"Avis {code}",
        "locId": "L1",
        "locName": "Somewhere",
        "obsDt": "2020-05-17 08:00",
        "howMany": 2,
        "lat": 61.2,
        "lng": -149.9,
        "obsValid": True,
        "obsReviewed": False,
        "locationPrivate": False,
        "subId": sub_id,
    }


class _ToolCase(unittest.IsolatedAsyncioTestCase):
    tool = ""
    schema: Dict[str, Any] = {}

    async def asyncSetUp(self) -> None:
        self.plugin = EBirdPlugin({"enabled": True, "api_key": "test-key"})
        await self.plugin.initialize()
        self.addAsyncCleanup(self.plugin.shutdown)
        self.response: Any = []
        self.requests: List[Any] = []
        clock = patch.object(
            plugin_module, "_now_naive_utc", return_value=_TODAY
        )
        clock.start()
        self.addCleanup(clock.stop)

        async def _get(endpoint: str, params: Any = None, **_: Any) -> Any:
            sent = {k: v for k, v in (params or {}).items() if v is not None}
            self.requests.append((endpoint, sent))
            return self.response, f"https://api.ebird.org/v2{endpoint}", sent

        assert self.plugin.client is not None
        self.plugin.client._get = _get  # type: ignore[method-assign]

    async def _call(self, **arguments: Any) -> Any:
        return await self.plugin.execute_tool(self.tool, arguments)

    def _valid(self, result: Any) -> dict:
        self.assertTrue(result.success, result.error_message)
        payload = result.structured_content
        self.assertIsNotNone(payload)
        errors = list(Draft202012Validator(self.schema).iter_errors(payload))
        self.assertEqual(errors, [])
        return payload


class DateValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        clock = patch.object(
            plugin_module, "_now_naive_utc", return_value=_TODAY
        )
        clock.start()
        self.addCleanup(clock.stop)

    def test_a_date_is_zero_padded(self) -> None:
        for given in ("2026-05-17", "2026-5-17", " 2026-05-17 "):
            with self.subTest(date=given):
                self.assertEqual(
                    _clamp_and_validate({"date": given})["date"], "2026-05-17"
                )

    def test_bad_dates_are_rejected(self) -> None:
        for bad in (
            "2026-02-30", "2026-13-01", "2026-00-10", "May 17", "17/05/2026",
            "2026/05/17", "20260517", "2026-05-17T00:00", "../2026-05-17",
            "", 20260517, ["2026-05-17"], "1799-12-31",
        ):
            with self.subTest(date=bad):
                with self.assertRaises(ToolInputError):
                    _clamp_and_validate({"date": bad})

    def test_tomorrow_is_allowed_but_not_later(self) -> None:
        # The date is local to the place, which can be a day ahead of UTC.
        self.assertEqual(
            _clamp_and_validate({"date": "2026-12-16"})["date"], "2026-12-16"
        )
        with self.assertRaises(ToolInputError) as caught:
            _clamp_and_validate({"date": "2026-12-17"})
        self.assertIn("in the future", str(caught.exception))


class HistoricObservationsTests(_ToolCase):
    tool = "get_historic_observations"
    schema = OBSERVATIONS_SCHEMA

    async def test_the_date_goes_into_the_path(self) -> None:
        self.response = [_obs("amewig", "S1"), _obs("mallar3", "S2")]
        result = await self._call(regionCode="US-AK-020", date="2020-5-7")
        payload = self._valid(result)
        self.assertEqual(
            self.requests,
            [("/data/obs/US-AK-020/historic/2020/5/7", {"maxResults": 1000})],
        )
        self.assertEqual(payload["summary"]["returned"], 2)
        self.assertEqual(payload["summary"]["total_count"], 2)
        self.assertIn("Bird amewig", result.content[0]["text"])

    async def test_filters_are_passed_through(self) -> None:
        await self._call(
            regionCode="L99381", date="2020-05-17", maxResults=5,
            includeProvisional=True, hotspot=True,
        )
        self.assertEqual(self.requests[0][1], {
            "maxResults": 5, "includeProvisional": True, "hotspot": True,
        })

    async def test_a_full_day_past_100_species_is_not_cut(self) -> None:
        self.response = [_obs(f"bird{i}", f"S{i}") for i in range(150)]
        payload = self._valid(
            await self._call(regionCode="US-AK-020", date="2020-05-17")
        )
        self.assertEqual(payload["summary"]["returned"], 150)
        self.assertEqual(payload["summary"]["total_count"], 150)
        self.assertNotIn(
            CAVEAT_POSSIBLY_TRUNCATED, [c["code"] for c in payload["caveats"]]
        )

    async def test_it_warns_one_record_per_species_and_never_staleness(
        self,
    ) -> None:
        self.response = [_obs(f"bird{i}", f"S{i}") for i in range(12)]
        result = await self._call(regionCode="US-AK-020", date="2020-05-17")
        codes = [c["code"] for c in self._valid(result)["caveats"]]
        self.assertIn(CAVEAT_ONE_RECORD_PER_SPECIES, codes)
        # The rows are six years old by construction; a single past day
        # has no window to be stale within.
        self.assertNotIn(CAVEAT_WINDOW_STALENESS, codes)
        self.assertIn("get_checklist_stats", result.content[0]["text"])

    async def test_an_empty_day_names_the_date_and_points_at_the_stats(
        self,
    ) -> None:
        result = await self._call(regionCode="US-AK-020", date="1985-06-01")
        payload = self._valid(result)
        self.assertEqual(payload["rows"], [])
        self.assertEqual(payload["summary"]["total_count"], 0)
        self.assertIn(
            CAVEAT_ABSENCE_OF_EVIDENCE,
            [c["code"] for c in payload["caveats"]],
        )
        text = result.content[0]["text"]
        self.assertIn("in 'US-AK-020' on 1985-06-01", text)
        self.assertIn(
            "get_checklist_stats(regionCode='US-AK-020', date='1985-06-01')",
            text,
        )
        self.assertIn("The code is valid", text)
        self.assertNotIn("the last", text)

    async def test_an_empty_day_for_an_unknown_region_is_flagged(self) -> None:
        result = await self._call(regionCode="US-ZZ", date="2020-05-17")
        self.assertIn(
            "'US-ZZ' is NOT in eBird's region list", result.content[0]["text"]
        )

    async def test_a_bad_date_never_reaches_ebird(self) -> None:
        with self.assertLogs("plugins.ebird.plugin", "WARNING") as logs:
            result = await self._call(
                regionCode="US-AK-020", date="2026-02-30"
            )
        self.assertFalse(result.success)
        self.assertIn("not a real calendar date", result.error_message)
        self.assertEqual(self.requests, [])
        self.assertFalse(any(r.exc_info for r in logs.records))

    async def test_date_is_required(self) -> None:
        result = await self._call(regionCode="US-AK-020")
        self.assertFalse(result.success)
        self.assertIn("date", result.error_message)
        self.assertEqual(self.requests, [])


class ChecklistStatsTests(_ToolCase):
    tool = "get_checklist_stats"
    schema = CHECKLIST_STATS_SCHEMA

    async def test_the_counts_come_back_as_one_row(self) -> None:
        self.response = {
            "numChecklists": 115, "numContributors": 70, "numSpecies": 101,
        }
        result = await self._call(regionCode="US-AK-020", date="2026-5-17")
        payload = self._valid(result)
        self.assertEqual(
            self.requests, [("/product/stats/US-AK-020/2026/5/17", {})]
        )
        self.assertEqual(payload["rows"], [{
            "regionCode": "US-AK-020",
            "date": "2026-05-17",
            "numChecklists": 115,
            "numContributors": 70,
            "numSpecies": 101,
        }])
        self.assertEqual(payload["summary"]["total_count"], 1)
        self.assertEqual(payload["caveats"], [])
        text = result.content[0]["text"]
        self.assertIn("115 checklists from 70 observers", text)
        self.assertIn("Anchorage Municipality, Alaska, United States", text)

    async def test_zero_checklists_is_no_effort_not_no_birds(self) -> None:
        self.response = {
            "numChecklists": 0, "numContributors": 0, "numSpecies": 0,
        }
        result = await self._call(regionCode="US-AK-020", date="1985-06-01")
        payload = self._valid(result)
        self.assertEqual(payload["rows"][0]["numChecklists"], 0)
        text = result.content[0]["text"]
        self.assertIn("no checklists", text)
        self.assertIn("says nothing about which birds were present", text)
        self.assertIn("The code is valid", text)

    async def test_zeros_for_an_unknown_region_are_flagged(self) -> None:
        self.response = {
            "numChecklists": 0, "numContributors": 0, "numSpecies": 0,
        }
        result = await self._call(regionCode="US-ZZ", date="2026-05-17")
        self.assertIn(
            "'US-ZZ' is NOT in eBird's region list", result.content[0]["text"]
        )

    async def test_a_few_checklists_is_low_effort(self) -> None:
        self.response = {
            "numChecklists": 1, "numContributors": 1, "numSpecies": 9,
        }
        result = await self._call(regionCode="US-AK-290", date="2026-01-03")
        payload = self._valid(result)
        self.assertEqual(
            [c["code"] for c in payload["caveats"]],
            [CAVEAT_LOW_SURVEY_EFFORT],
        )
        text = result.content[0]["text"]
        self.assertIn("1 checklist from 1 observer", text)
        self.assertIn("only 1 checklist that day", text)

    async def test_a_missing_count_is_null_not_zero(self) -> None:
        for response in ({"numSpecies": 4}, [], None, {"numChecklists": "7"}):
            with self.subTest(response=response):
                self.response = response
                result = await self._call(
                    regionCode="US-AK-020", date="2026-05-17"
                )
                payload = self._valid(result)
                self.assertIsNone(payload["rows"][0]["numChecklists"])
                self.assertIn(
                    "unknown, not as zero", result.content[0]["text"]
                )

    async def test_a_hotspot_id_is_refused_before_any_call(self) -> None:
        with self.assertLogs("plugins.ebird.plugin", "WARNING") as logs:
            result = await self._call(regionCode="L99381", date="2026-05-17")
        self.assertFalse(result.success)
        self.assertIn("hotspot location ID", result.error_message)
        self.assertIn("get_historic_observations", result.error_message)
        self.assertEqual(self.requests, [])
        self.assertFalse(any(r.exc_info for r in logs.records))

    async def test_a_bad_date_never_reaches_ebird(self) -> None:
        result = await self._call(regionCode="US-AK-020", date="2030-01-01")
        self.assertFalse(result.success)
        self.assertIn("in the future", result.error_message)
        self.assertEqual(self.requests, [])


if __name__ == "__main__":
    unittest.main()
