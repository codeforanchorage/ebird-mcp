"""eBird plugin implementation.

Provides MCP tools backed by the eBird v2 REST API. Mirrors the tool surface
of the upstream stdio reference server (`ebird-mcp-server`).

Civic-AI principles (civicaitools.org/learn): every tool response is wrapped by
``_finalize_response`` so the upstream URL + echoed query lead and a UTC
retrieved-at timestamp closes. Caveats fire between the header and the body.

eBird's load-bearing hallucination vectors are NOT truncation or coded values;
they are *effort bias* and *absence-of-evidence misreading*. Birders are
unevenly distributed in space, time, and skill — "no records of X" almost
always means "no one looked," not "X is absent." The headline caveats are
LOW SURVEY EFFORT, ABSENCE-OF-EVIDENCE framing (in the body, not as a
caveat — descriptions get ignored), SINGLE-OBSERVER PROVENANCE, and
NOTABLE-IS-LOCAL. Every observation also carries observer/checklist
provenance and a review-status label so unreviewed reports cannot pass for
authoritative records.
"""

import datetime as dt
import json
import logging
import math
import re
from typing import Any, Dict, List, Optional

import httpx
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from core.interfaces import (
    MCPPlugin,
    PluginType,
    ToolDefinition,
    ToolInputError,
    ToolResult,
)
from plugins.ebird.config_schema import EBirdPluginConfig
from plugins.ebird import regions
from plugins.ebird.ebird_client import (
    EBirdClient,
    QuotaExhausted,
    RegionListUnavailable,
    UnknownParentRegion,
    suggest_taxon_names,
    taxonomy_matches,
)
from plugins.ebird.schemas import (
    CHECKLIST_STATS_SCHEMA,
    CAVEAT_ABSENCE_OF_EVIDENCE,
    CAVEAT_COUNT_NOT_REPORTED,
    CAVEAT_LOW_SURVEY_EFFORT,
    CAVEAT_NON_SPECIES_TAXA,
    CAVEAT_NOTABLE_IS_LOCAL,
    CAVEAT_ONE_RECORD_PER_SPECIES,
    CAVEAT_POSSIBLY_TRUNCATED,
    CAVEAT_RESPONSE_SIZE_CEILING,
    CAVEAT_ROWS_TRUNCATED,
    CAVEAT_SINGLE_OBSERVER,
    CAVEAT_SINGLE_RECORD,
    CAVEAT_SMALL_SAMPLE,
    CAVEAT_TAXONOMIC_AMBIGUITY,
    CAVEAT_UNCOMPARABLE_SPECIES_TOTALS,
    CAVEAT_WINDOW_STALENESS,
    HOTSPOTS_SCHEMA,
    OBSERVATIONS_SCHEMA,
    REGIONS_SCHEMA,
    SPECIES_LIST_SCHEMA,
    TAXONOMY_FORMS_SCHEMA,
    TAXONOMY_SCHEMA,
)

logger = logging.getLogger(__name__)


# Strict regexes for arguments that flow into URL paths. Defense against
# path traversal / unintended endpoint hits at the eBird API. Always applied
# with .fullmatch(): with .match(), `$` also matches before a trailing
# newline, so "US\n" would pass.
_REGION_RE = re.compile(r"([A-Z]{2}(-[A-Z0-9]+)*|L\d+)")
_LOCID_RE = re.compile(r"L\d+")
# Hyphens only between alphanumeric runs: eBird has one such code today
# ('bird-o1'). No dot or slash, so the value stays a single path segment.
_SPECIES_RE = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
_LOCALE_RE = re.compile(r"[a-z]{2}(_[A-Z]{2})?")
# A country or subnational1 code: what find_region's `parent` may be.
_PARENT_REGION_RE = re.compile(r"[A-Z]{2}(-[A-Z0-9]+)?")
# A calendar date as a caller writes it; real-date checks come after.
_DATE_RE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
_MIN_DATE_YEAR = 1800
_REGION_SEARCH_TEXT_LIMIT = 25
_REGION_SEARCH_DEFAULT_ROWS = 50
# get_taxonomy `query`: a bird name or code. Never reaches a URL.
_MAX_QUERY_CHARS = 100
# Matches rendered in the text for a `query` search (structuredContent has
# them all, up to _MAX_STRUCTURED_ROWS).
_TAXONOMY_SEARCH_TEXT_LIMIT = 25
_TAXONOMY_CAT = frozenset(
    {
        "species", "issf", "hybrid", "intergrade", "slash", "spuh",
        "domestic", "form",
    }
)


# Tool grouping — drives caveat dispatch and per-tool body decisions.

_OBSERVATION_TOOLS = frozenset({
    "get_recent_observations",
    "get_recent_observations_for_species",
    "get_notable_observations",
    "get_nearby_observations",
    "get_nearby_notable_observations",
    "get_nearby_observations_for_species",
    "get_historic_observations",
})

_NEARBY_OBSERVATION_TOOLS = frozenset({
    "get_nearby_observations",
    "get_nearby_notable_observations",
    "get_nearby_observations_for_species",
})

_NOTABLE_TOOLS = frozenset({
    "get_notable_observations",
    "get_nearby_notable_observations",
})

# Region-scoped endpoints that collapse to the single most-recent observation
# of each species. Their per-record locId is "where that species was last seen
# in the whole region," not a per-location feed — filtering their results by
# location silently undercounts. (The /geo/ nearby variants share this shape
# but are already spatially scoped, so the misuse doesn't arise.)
# get_notable_observations is NOT here: the notable feed returns every
# notable report, so one species can appear several times.
_REGION_DEDUPED_TOOLS = frozenset({
    "get_recent_observations",
    "get_historic_observations",
})

_SPECIES_SPECIFIC_TOOLS = frozenset({
    "get_recent_observations_for_species",
    "get_nearby_observations_for_species",
})

_HOTSPOT_TOOLS = frozenset({
    "get_hotspots",
    "get_nearby_hotspots",
})


# Sampling-caveat thresholds. Tuned conservatively — a false alarm on
# heavily-birded areas (Central Park, Cape May) trains users to ignore the
# warning entirely. Adjust here, not at call sites.
_SMALL_SAMPLE_THRESHOLD = 10           # below this many records → SMALL SAMPLE
_LOW_EFFORT_CHECKLIST_THRESHOLD = 5    # below this many unique checklists → LOW SURVEY EFFORT
_STALE_WINDOW_MIN_DAYS = 3             # below this, freshness noise dominates

# Response-size controls. eBird itself accepts maxResults up to 10000, but at
# ~100-350 bytes per rendered record that is a multi-megabyte response no MCP
# client has a good use for. The schema max and clamp ceiling live here; the
# byte ceiling is a backstop independent of record count (long location names,
# observer fields) so a single response can never balloon past it.
_MAX_RESULTS_CEILING = 1000            # schema maximum + clamp ceiling for maxResults
_COMPACT_FORMAT_THRESHOLD = 20         # above this many records → compact table
_MAX_BODY_BYTES = 200 * 1024           # formatted-body byte ceiling (truncates at a record boundary)

# Row ceiling for STRUCTURED output on the two tools whose result set is
# unbounded by any caller argument: get_taxonomy and get_hotspots. This is
# the one place where the machine-readable channel is deliberately not
# complete. The rule elsewhere is that structuredContent ships everything
# the text clipped — truncating the machine half defeats its purpose — but
# these two cannot honour it, because Lambda's synchronous response payload
# limit is a hard 6 MB and neither tool has a maxResults to bound it.
#
# Measured, not estimated:
#
#   get_taxonomy   cat=species     11,167 rows   3.60 MB raw / 2.52 MB trimmed
#                  all categories  17,849 rows   6.00 MB raw
#   get_hotspots   US-NY            9,388 rows   1.90 MB structured (212 B/row)
#                  US-CA           19,065 rows   4.30 MB structured
#                  US             (times out before it can serialize at all)
#
# US-CA is the case that forced this: a single state at 4.30 MB is 72% of
# the hard limit, and eBird adds hotspots continuously. Uncapped, the
# failure mode when it finally crosses is not a truncated answer but an
# opaque Lambda error.
#
# 5000 rows keeps both tools near ~1.1 MB at their measured row sizes, with
# room for the long location names that push some rows well past average.
# The response says so loudly: summary.total_count carries the TRUE total,
# alongside truncated=true and a ROWS_TRUNCATED caveat naming the figure.
# Incomplete and explicit beats either silently short or failing outright.
#
# Observation tools do not need this — maxResults already caps them at
# _MAX_RESULTS_CEILING (1000), well under this ceiling.
_MAX_STRUCTURED_ROWS = 5000

# Marker the size backstop stamps into the TEXT body. Shared so the caveat
# builder can detect the clip without re-deriving byte sizes, and so the
# wording can change without breaking that detection. Only the text is ever
# clipped; structuredContent always carries the complete row set.
_SIZE_CEILING_MARKER = "⚠️ RESPONSE SIZE CEILING:"


# Human-readable display names. tools/list otherwise carries only the
# prefixed wire name (ebird__get_nearby_notable_observations), which is a
# stable identifier but reads badly anywhere a client shows tools to a
# person. Clients resolve a display name as title -> annotations.title ->
# name; `name` itself is unchanged, so nothing that dispatches on it moves.
#
# Kept as a map rather than a `title=` on each ToolDefinition so the whole
# display surface is legible in one place — and so the tests below can check
# it in both directions (a tool with no entry, and an entry for a tool that
# no longer exists, both fail).
TOOL_TITLES = {
    "get_recent_observations": "Recent Observations",
    "get_recent_observations_for_species": "Observations by Species",
    "get_notable_observations": "Notable Observations",
    "get_nearby_observations": "Nearby Observations",
    "get_nearby_notable_observations": "Nearby Notable Observations",
    "get_nearby_observations_for_species": "Nearby Observations by Species",
    "get_hotspots": "Hotspots",
    "get_nearby_hotspots": "Nearby Hotspots",
    "get_taxonomy": "Taxonomy Lookup",
    "get_taxonomy_forms": "Taxonomy Forms",
    "find_region": "Region Lookup",
    "get_species_list": "Species List",
    "get_historic_observations": "Observations on a Date",
    "get_checklist_stats": "Checklist Effort",
}


# Tools that declare an outputSchema, and therefore MUST populate
# structuredContent on every path they can return through — including
# zero-result ones. Membership here is what `_build_structured` dispatches
# on, so a tool cannot advertise a schema it has no builder for.
TOOL_OUTPUT_SCHEMAS = {
    "get_recent_observations": OBSERVATIONS_SCHEMA,
    "get_recent_observations_for_species": OBSERVATIONS_SCHEMA,
    "get_notable_observations": OBSERVATIONS_SCHEMA,
    "get_nearby_observations": OBSERVATIONS_SCHEMA,
    "get_nearby_notable_observations": OBSERVATIONS_SCHEMA,
    "get_nearby_observations_for_species": OBSERVATIONS_SCHEMA,
    "get_hotspots": HOTSPOTS_SCHEMA,
    "get_nearby_hotspots": HOTSPOTS_SCHEMA,
    "get_taxonomy": TAXONOMY_SCHEMA,
    "get_taxonomy_forms": TAXONOMY_FORMS_SCHEMA,
    "find_region": REGIONS_SCHEMA,
    "get_species_list": SPECIES_LIST_SCHEMA,
    "get_historic_observations": OBSERVATIONS_SCHEMA,
    "get_checklist_stats": CHECKLIST_STATS_SCHEMA,
}


def _is_retryable(exc: BaseException) -> bool:
    """Retry a transport failure that failed FAST; never a timeout.

    A timeout has already spent the whole plugin budget (20s by default).
    A second attempt cannot fit under the 28s Lambda timeout, so retrying
    one converts a readable "upstream timed out" tool error into the
    Lambda being killed mid-flight -- the opaque 502 the timeout ladder
    exists to prevent. Connection resets, DNS failures and the like fail
    in milliseconds and are worth one more try.
    """
    return isinstance(exc, httpx.TransportError) and not isinstance(
        exc, httpx.TimeoutException
    )


# reraise=True: without it tenacity wraps the final failure in its own
# RetryError, whose str() is "RetryError[<Future at 0x... raised
# ConnectError>]" -- which execute_tool would then hand to the caller.
_RETRY = retry(
    stop=stop_after_attempt(2),
    wait=wait_exponential(multiplier=1, min=1, max=4),
    retry=retry_if_exception(_is_retryable),
    reraise=True,
)


class EBirdPlugin(MCPPlugin):
    plugin_name = "ebird"
    plugin_type = PluginType.CUSTOM_API
    plugin_version = "1.0.0"

    def __init__(self, config: Dict[str, Any]) -> None:
        super().__init__(config)
        self.plugin_config = EBirdPluginConfig(**config)
        self.client: Optional[EBirdClient] = None

    async def initialize(self) -> bool:
        try:
            self.client = EBirdClient(
                api_key=self.plugin_config.api_key,
                base_url=self.plugin_config.base_url,
                timeout=self.plugin_config.timeout,
            )
            self._initialized = True
            logger.info("eBird plugin initialized successfully")
            return True
        except Exception as e:
            logger.error(f"Failed to initialize eBird plugin: {e}", exc_info=True)
            return False

    async def shutdown(self) -> None:
        if self.client is not None:
            await self.client.aclose()
            self.client = None
        self._initialized = False
        logger.info("eBird plugin shut down")

    async def health_check(self) -> bool:
        return self.client is not None and self._initialized

    def get_instructions(self) -> str:
        return (
            "This server exposes the Cornell Lab's eBird v2 API: crowd-sourced "
            "bird observations, hotspots, and taxonomy.\n\n"
            "Workflow — chain tools, never guess identifiers:\n"
            "1. Resolve the canonical speciesCode with "
            "get_taxonomy(query='american robin') — search by common name, "
            "scientific name or banding code (get_taxonomy_forms lists a "
            "species' subspecies/forms).\n"
            "2. Resolve the place: get the eBird region code (US, US-AK, "
            "US-AK-020) with find_region(query='kenai peninsula') — a guessed "
            "code that does not exist returns an empty result, not an error. "
            "Find hotspot L-codes with get_hotspots / get_nearby_hotspots; "
            "L-codes work anywhere a regionCode is accepted.\n"
            "3. Query observations with the region/species/nearby tools. "
            "They reach back 30 days at most; for one earlier day use "
            "get_historic_observations, and for which birds have EVER been "
            "recorded in a region, use get_species_list. "
            "get_checklist_stats says how much birding a day had, which is "
            "what a quiet result has to be read against.\n\n"
            "Data caveats that apply to every tool:\n"
            "- eBird is opt-in observation logging, not a systematic survey. Zero "
            "records means 'not reported in this window', never 'absent'.\n"
            "- 'Notable' means rare for that specific location; do not generalize "
            "to regional or national rarity.\n"
            "- If get_taxonomy_forms reports multiple forms for a species, "
            "observers may have logged sightings under any form code — query each "
            "before aggregating counts."
        )

    # ---- Tool catalog -----------------------------------------------------

    def get_tools(self) -> List[ToolDefinition]:
        region_code = {
            "type": "string",
            "description": (
                "eBird region or location code: country (US), subnational1 (US-NY), "
                "subnational2 (US-NY-109), or hotspot location ID (e.g. L99381). "
                "Look a region code up with find_region(query=<place name>) "
                "rather than guessing: eBird answers an unknown code with an "
                "empty result, not an error. Use get_hotspots / "
                "get_nearby_hotspots first to discover valid "
                "L-codes — do not invent location IDs."
            ),
        }
        species_code = {
            "type": "string",
            "description": (
                "eBird species code — lowercase and CASE-SENSITIVE, usually 6 "
                "letters, sometimes with a digit or shorter (e.g. "
                "'amerob' for American Robin, 'yerwar1' for Yellow-rumped Warbler). "
                "These are eBird's internal codes, NOT the 4-letter banding alpha "
                "codes (AMRO, YRWA). Use get_taxonomy(query=<name>) to "
                "confirm the exact code — do not guess; many codes are not "
                "derivable from common names ('norcar' = Northern Cardinal)."
            ),
        }
        lat = {
            "type": "number",
            "description": "Latitude in decimal degrees (-90 to 90).",
            "minimum": -90,
            "maximum": 90,
        }
        lng = {
            "type": "number",
            "description": "Longitude in decimal degrees (-180 to 180).",
            "minimum": -180,
            "maximum": 180,
        }
        back = {
            "type": "integer",
            "description": "Number of days back to search (1-30). Default: 14.",
            "minimum": 1,
            "maximum": 30,
        }
        dist = {
            "type": "integer",
            "description": "Radius in kilometers from lat/lng (0-50). Default: 25.",
            "minimum": 0,
            "maximum": 50,
        }
        max_results = {
            "type": "integer",
            "description": (
                f"Maximum number of results to return (1-{_MAX_RESULTS_CEILING}). "
                f"Default: {self.plugin_config.default_max_results}. For "
                f"larger sets, narrow with back/dist and "
                f"aggregate across calls."
            ),
            "minimum": 1,
            "maximum": _MAX_RESULTS_CEILING,
        }
        include_provisional = {
            "type": "boolean",
            "description": (
                "Also include flagged observations that are still awaiting "
                "review. Default: false (eBird's own default)."
            ),
        }
        hotspot = {
            "type": "boolean",
            "description": "Only include observations from designated hotspots. Default: false.",
        }
        detail = {
            "type": "string",
            "enum": ["simple", "full"],
            "description": (
                "Detail level. 'full' adds, per observation, the county / "
                "state / country names and codes, eBird's obsId, and whether "
                "the record has photos or audio and observer comments. "
                "Default: 'simple'."
            ),
        }

        date = {
            "type": "string",
            "description": (
                "The calendar day, as YYYY-MM-DD (e.g. '2026-05-17'). It is "
                "the local date at the place observed. Not in the future."
            ),
        }

        workflow = (
            "Workflow: (1) get_taxonomy(query=<bird name>) to find a speciesCode, "
            "(2) get_hotspots / get_nearby_hotspots to find a regionCode or L-code, "
            "(3) call this tool. Never guess speciesCode or location IDs."
        )

        absence_caveat = (
            "IMPORTANT: a zero-record response does NOT mean the species is absent. "
            "It means no birders reported it in this window. eBird is opt-in "
            "observation logs, not a systematic survey — \"absence in eBird\" and "
            "\"absence in reality\" are different things."
        )

        notable_caveat = (
            "NOTE: 'notable' in eBird means rare *for that specific location*. A "
            "notable bird in one county may be common in the next — do not "
            "generalize to regional or national rarity from a notable list."
        )

        tools = [
            ToolDefinition(
                name="get_recent_observations",
                description=(
                    "Get recent bird observations in an eBird region (country, state/province, "
                    "county, or hotspot). Returns the single most recent observation of EACH "
                    "species in the region — one record per species, not a full feed. To find "
                    "what was seen at a specific place, pass that place's hotspot L-code as "
                    "regionCode; do NOT pull a whole county and filter the results by location "
                    "(that undercounts — see the response caveats).\n\n"
                    "For deep regional coverage, chain get_hotspots first to enumerate active "
                    "L-codes, then call this tool with each as regionCode and aggregate.\n\n"
                    + workflow
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "regionCode": region_code,
                        "back": back,
                        "maxResults": max_results,
                        "includeProvisional": include_provisional,
                        "hotspot": hotspot,
                    },
                    "required": ["regionCode"],
                },
            ),
            ToolDefinition(
                name="get_recent_observations_for_species",
                description=(
                    "Get recent observations of a specific bird species in an eBird region. "
                    "Useful for tracking where a target species has been seen.\n\n"
                    + absence_caveat + "\n\n" + workflow
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "regionCode": region_code,
                        "speciesCode": species_code,
                        "back": back,
                        "maxResults": max_results,
                        "includeProvisional": include_provisional,
                        "hotspot": hotspot,
                    },
                    "required": ["regionCode", "speciesCode"],
                },
            ),
            ToolDefinition(
                name="get_notable_observations",
                description=(
                    "Get notable (rare or unusual) bird observations in an eBird region. "
                    "eBird flags these based on regional checklist filters.\n\n"
                    + notable_caveat + "\n\n" + workflow
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "regionCode": region_code,
                        "back": back,
                        "maxResults": max_results,
                        "detail": detail,
                    },
                    "required": ["regionCode"],
                },
            ),
            ToolDefinition(
                name="get_nearby_observations",
                description=(
                    "Get recent bird observations near a lat/lng coordinate within a "
                    "radius (max 50 km).\n\n" + workflow
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "lat": lat,
                        "lng": lng,
                        "dist": dist,
                        "back": back,
                        "maxResults": max_results,
                        "includeProvisional": include_provisional,
                        "hotspot": hotspot,
                    },
                    "required": ["lat", "lng"],
                },
            ),
            ToolDefinition(
                name="get_nearby_notable_observations",
                description=(
                    "Get notable (rare or unusual) bird observations near a lat/lng "
                    "coordinate.\n\n" + notable_caveat + "\n\n" + workflow
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "lat": lat,
                        "lng": lng,
                        "dist": dist,
                        "back": back,
                        "maxResults": max_results,
                        "detail": detail,
                    },
                    "required": ["lat", "lng"],
                },
            ),
            ToolDefinition(
                name="get_nearby_observations_for_species",
                description=(
                    "Get recent observations of a specific species near a lat/lng "
                    "coordinate.\n\n" + absence_caveat + "\n\n" + workflow
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "lat": lat,
                        "lng": lng,
                        "speciesCode": species_code,
                        "dist": dist,
                        "back": back,
                        "maxResults": max_results,
                        "includeProvisional": include_provisional,
                    },
                    "required": ["lat", "lng", "speciesCode"],
                },
            ),
            ToolDefinition(
                name="get_hotspots",
                description=(
                    "Get birding hotspots in an eBird region. Returns location IDs, names, "
                    "coordinates, all-time species totals, and last-observed dates. Use the "
                    "returned locId values as regionCode for the observation tools.\n\n"
                    "NOTE: eBird does not return per-hotspot checklist counts on this endpoint, "
                    "so species totals are not directly comparable across hotspots — a hotspot "
                    "with 200 species and 5000 checklists is different from one with 200 and 50. "
                    "Use the last-observation date to gauge activity.\n\n"
                    "For a deep regional snapshot, fan out to get_recent_observations(locId) per "
                    "active hotspot (sort by latestObsDt to skip stale ones) and aggregate."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "regionCode": region_code,
                        "back": back,
                    },
                    "required": ["regionCode"],
                },
            ),
            ToolDefinition(
                name="get_nearby_hotspots",
                description=(
                    "Get birding hotspots near a lat/lng coordinate within a radius. "
                    "Use the returned locId values as regionCode for the observation tools."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "lat": lat,
                        "lng": lng,
                        "dist": dist,
                        "back": back,
                    },
                    "required": ["lat", "lng"],
                },
            ),
            ToolDefinition(
                name="get_taxonomy",
                description=(
                    "Look up birds in the eBird taxonomy. Pass `query` to search by "
                    "common name, scientific name, speciesCode or 4-letter banding "
                    "code (e.g. query='american robin', 'Turdus migratorius', "
                    "'AMRO'); matches come back best-first with the canonical "
                    "speciesCode to use in the species-specific observation tools. "
                    "ALWAYS pass `query` when you want a particular bird: without it "
                    "the tool returns the whole taxonomy in taxonomic order "
                    "(11,000+ species, truncated), where most birds are out of reach."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": (
                                "Search text: all or part of a common name, a scientific "
                                "name, a speciesCode, or a 4-letter banding code. Case, "
                                "accents, hyphens and apostrophes are ignored; every word "
                                "must match. Fewer words match more (query='robin' lists "
                                "every robin)."
                            ),
                            "maxLength": _MAX_QUERY_CHARS,
                        },
                        "locale": {
                            "type": "string",
                            "description": (
                                "Locale code for common names (e.g. 'en', 'es'). Default: "
                                "'en'. `query` matches names in this locale."
                            ),
                        },
                        "cat": {
                            "type": "string",
                            "description": (
                                "Taxonomic category filter: 'species', 'issf', 'hybrid', "
                                "'intergrade', 'slash', 'spuh', 'domestic', 'form', or "
                                "several separated by commas ('species,issf'). "
                                "Default: 'species' — or, when "
                                "`query` is given, every category (so subspecies and hybrids "
                                "are findable; full species are listed first)."
                            ),
                        },
                    },
                },
            ),
            ToolDefinition(
                name="get_taxonomy_forms",
                description=(
                    "Get taxonomic subforms (subspecies, hybrids, etc.) for a given species code. "
                    "If multiple forms are returned, eBird observers may report sightings under "
                    "any of them — the tool surfaces a TAXONOMIC AMBIGUITY warning so the model "
                    "knows to query each form separately before aggregating."
                ),
                input_schema={
                    "type": "object",
                    "properties": {"speciesCode": species_code},
                    "required": ["speciesCode"],
                },
            ),
            ToolDefinition(
                name="find_region",
                description=(
                    "Find the eBird region code for a place, or check a code "
                    "you already have. Pass `query` with a place name "
                    "(query='kenai peninsula', 'yukon', 'cook il', 'alaska') "
                    "or a code (query='US-AK-020'); matches come back "
                    "best-first with the code to use as regionCode. Covers "
                    "countries, states / provinces (subnational1) and "
                    "counties (subnational2) worldwide — not cities, parks "
                    "or hotspots (use get_nearby_hotspots for those). With "
                    "`parent` and no `query` it lists the regions inside "
                    "one, e.g. parent='US-AK' for Alaska's boroughs. Served "
                    "from a list bundled with this server; costs no eBird "
                    "call. Use this instead of guessing a regionCode: eBird "
                    "answers an unknown code with an empty result that "
                    "looks like a place with no birds reported."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": (
                                "A place name, part of one, or a region code. Case, "
                                "accents and punctuation are ignored. Every word "
                                "must match the region's name or the name or code "
                                "of a region containing it ('anchorage alaska', "
                                "'cook il'). Required unless `parent` is given."
                            ),
                            "maxLength": _MAX_QUERY_CHARS,
                        },
                        "parent": {
                            "type": "string",
                            "description": (
                                "Search only inside this region: a country code "
                                "(US) or a state / province code (US-AK). With no "
                                "`query`, lists the regions directly inside it."
                            ),
                        },
                        "type": {
                            "type": "string",
                            "enum": list(regions.REGION_TYPES),
                            "description": (
                                "Keep one level: 'country', 'subnational1' (state "
                                "/ province) or 'subnational2' (county or "
                                "equivalent). Default: all levels."
                            ),
                        },
                        "maxResults": {
                            "type": "integer",
                            "description": (
                                "Maximum regions to return (1-"
                                f"{_MAX_RESULTS_CEILING}). Default: "
                                f"{_REGION_SEARCH_DEFAULT_ROWS}."
                            ),
                            "minimum": 1,
                            "maximum": _MAX_RESULTS_CEILING,
                        },
                    },
                },
            ),
            ToolDefinition(
                name="get_species_list",
                description=(
                    "List every bird eBird has on record for a region, all "
                    "time: the region's species list, with common and "
                    "scientific names, in taxonomic order. Use it for 'what "
                    "birds occur in X' and, with `query`, for 'has a Y ever "
                    "been recorded in X' (regionCode='US-AK', "
                    "query='sea-eagle'). The observation tools only reach "
                    "back 30 days; this is the all-time list. It includes "
                    "hybrids, introduced and escaped birds and one-off "
                    "vagrants, so a bird being listed does not mean it is "
                    "regular there, and only category 'species' rows count "
                    "toward a species total. It says nothing about when or "
                    "how often a bird was seen."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "regionCode": region_code,
                        "query": {
                            "type": "string",
                            "description": (
                                "Keep only birds matching this text: all or "
                                "part of a common name, a scientific name, a "
                                "speciesCode or a 4-letter banding code. Case, "
                                "accents, hyphens and apostrophes are ignored; "
                                "every word must match. Omit for the whole "
                                "list."
                            ),
                            "maxLength": _MAX_QUERY_CHARS,
                        },
                    },
                    "required": ["regionCode"],
                },
            ),
            ToolDefinition(
                name="get_historic_observations",
                description=(
                    "Get the birds reported in an eBird region on one past "
                    "day (regionCode='US-AK-020', date='2026-05-17'). The "
                    "recent-observation tools reach back 30 days; this "
                    "reaches any date. Returns ONE record per species: the "
                    "latest observation of it that day, not every sighting, "
                    "so do not filter the rows by location to learn what "
                    "was at one place — pass that place's hotspot L-code as "
                    "regionCode instead. Pair it with get_checklist_stats "
                    "for the same region and date to see how many "
                    "checklists the result rests on.\n\n"
                    + absence_caveat
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "regionCode": region_code,
                        "date": date,
                        "maxResults": {
                            "type": "integer",
                            "description": (
                                "Maximum number of species rows to return "
                                f"(1-{_MAX_RESULTS_CEILING}). Default: "
                                f"{_MAX_RESULTS_CEILING}, which is the "
                                "whole day for almost any region."
                            ),
                            "minimum": 1,
                            "maximum": _MAX_RESULTS_CEILING,
                        },
                        "includeProvisional": include_provisional,
                        "hotspot": hotspot,
                    },
                    "required": ["regionCode", "date"],
                },
            ),
            ToolDefinition(
                name="get_checklist_stats",
                description=(
                    "Get the birding effort in an eBird region on one day: "
                    "how many checklists were submitted, by how many "
                    "observers, and how many species they reported. Use it "
                    "to judge a quiet or empty observation result: no "
                    "records from 2 checklists says almost nothing, while "
                    "no records from 200 is real evidence. Takes a country, "
                    "state / province or county code, NOT a hotspot L-code "
                    "(eBird reports zeros for those). A large country can "
                    "take longer than this server waits; use a state or "
                    "county code if it times out."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "regionCode": {
                            "type": "string",
                            "description": (
                                "eBird region code: country (US), "
                                "subnational1 (US-AK) or subnational2 "
                                "(US-AK-020). Look one up with "
                                "find_region(query=<place name>). Hotspot "
                                "L-codes are not accepted."
                            ),
                        },
                        "date": date,
                    },
                    "required": ["regionCode", "date"],
                },
            ),
        ]

        # Attach display titles and output schemas. Done here rather than
        # inline on each ToolDefinition so the maps above stay the single
        # legible inventory of the display and machine-readable surfaces.
        for tool in tools:
            tool.title = TOOL_TITLES.get(tool.name)
            tool.output_schema = TOOL_OUTPUT_SCHEMAS.get(tool.name)
        return tools

    # ---- Tool execution ---------------------------------------------------

    async def execute_tool(
        self, tool_name: str, arguments: Dict[str, Any]
    ) -> ToolResult:
        if self.client is None:
            return ToolResult(
                content=[], success=False, error_message="eBird plugin not initialized"
            )

        try:
            arguments = _clamp_and_validate(arguments)
        except ToolInputError as e:
            # The caller sent something invalid. WARNING with no traceback:
            # a stack trace here would read as a server fault and bury the
            # real ones. A plain ValueError escaping this call is NOT a
            # caller error and deliberately propagates to the generic
            # handler with its trace intact.
            logger.warning("Rejected %s arguments: %s", tool_name, e)
            return ToolResult(content=[], success=False, error_message=str(e))

        if tool_name == "get_historic_observations":
            # One day is a bounded set (a row per species), and a list cut
            # at the usual default of 100 would drop birds from an
            # ordinary spring day. Set here so the caveats and the
            # structured summary see the same cap the request used.
            arguments.setdefault("maxResults", _MAX_RESULTS_CEILING)

        detail = arguments.get("detail", "simple")
        if detail not in ("simple", "full"):
            detail = "simple"
        if tool_name in _NOTABLE_TOOLS:
            # The observer's display name exists only in full detail, so a
            # deployment configured to show it has to ask for that.
            if self.plugin_config.include_observer_name:
                detail = "full"
        elif detail == "full":
            msg = (
                "detail='full' is available only on get_notable_observations "
                "and get_nearby_notable_observations; eBird has no "
                "full-detail form of this endpoint. Omit `detail`."
            )
            logger.warning("Rejected %s arguments: %s", tool_name, msg)
            return ToolResult(content=[], success=False, error_message=msg)

        try:
            data, url, params_sent = await self._dispatch(tool_name, arguments, detail)
        except _UnknownTool:
            return ToolResult(
                content=[],
                success=False,
                error_message=f"Unknown tool: {tool_name}",
            )
        except QuotaExhausted as e:
            # Soft-gate trip — friendly message, no stack trace in logs.
            logger.warning("Daily upstream quota soft-gate triggered: %s", e)
            return ToolResult(content=[], success=False, error_message=str(e))
        except UnknownParentRegion as e:
            msg = _unknown_parent_message(str(e))
            logger.warning("Rejected %s arguments: %s", tool_name, msg)
            return ToolResult(content=[], success=False, error_message=msg)
        except RegionListUnavailable as e:
            # A packaging fault, not a caller mistake: ERROR, so it is seen.
            logger.error("%s (in %s)", e, tool_name)
            return ToolResult(content=[], success=False, error_message=str(e))
        except httpx.HTTPStatusError as e:
            msg = _http_error_message(e)
            logger.warning("%s (in %s)", msg, tool_name)
            return ToolResult(content=[], success=False, error_message=msg)
        except httpx.TimeoutException as e:
            # Upstream trouble, not a bug here: WARNING, no traceback. The
            # message is written out because str() of an httpx timeout is
            # usually empty.
            msg = (
                f"eBird API timed out: no response within "
                f"{self.plugin_config.timeout}s. This is an upstream "
                f"delay, not a problem with the request. Try again, or "
                f"narrow the query (a smaller region, back, or dist)."
            )
            logger.warning("%s (%s in %s)", msg, type(e).__name__, tool_name)
            return ToolResult(content=[], success=False, error_message=msg)
        except httpx.TransportError as e:
            msg = (
                f"Could not reach the eBird API ({type(e).__name__}) after "
                f"a retry. This is a network or upstream problem, not a "
                f"problem with the request. Try again shortly."
            )
            logger.warning("%s (in %s): %s", msg, tool_name, e)
            return ToolResult(content=[], success=False, error_message=msg)
        except ToolInputError as e:
            # A required argument was missing. Same reasoning as above: the
            # caller can fix this, so it is a WARNING, not a fault. (This
            # replaces an `except KeyError` branch — a KeyError escaping
            # _dispatch now means a genuine bug and keeps its traceback.)
            logger.warning("Rejected %s arguments: %s", tool_name, e)
            return ToolResult(content=[], success=False, error_message=str(e))
        except Exception as e:
            logger.exception(f"Error in {tool_name}")
            return ToolResult(content=[], success=False, error_message=str(e))

        # One timestamp for both channels, so the text footer and
        # structuredContent cannot report different instants.
        retrieved_at = _utcnow_iso()
        body = _format_body(tool_name, data, arguments, self.plugin_config)
        caveats = _build_caveats(
            tool_name, data, arguments, self.plugin_config, body=body
        )
        text = _finalize_response(
            url=url,
            params=params_sent,
            body=body,
            caveats=caveats,
            retrieved_at=retrieved_at,
        )
        structured = _build_structured(
            tool_name,
            data,
            arguments,
            self.plugin_config,
            url=url,
            params=params_sent,
            caveats=caveats,
            retrieved_at=retrieved_at,
        )
        return _ok(text, structured)

    async def _dispatch(
        self, tool_name: str, arguments: Dict[str, Any], detail: str
    ):
        """Route a tool call to the eBird client and return (data, url, params).

        The client itself returns the request URL and the params it actually
        sent, so provenance is recorded at the call site rather than
        reconstructed by the plugin.
        """
        client = self.client
        assert client is not None  # guarded in execute_tool

        if tool_name == "get_recent_observations":
            return await _RETRY(client.get_recent_observations)(
                region_code=_require(arguments, "regionCode"),
                back=arguments.get("back", self.plugin_config.default_back),
                max_results=arguments.get(
                    "maxResults", self.plugin_config.default_max_results
                ),
                include_provisional=arguments.get("includeProvisional"),
                hotspot=arguments.get("hotspot"),
            )

        if tool_name == "get_recent_observations_for_species":
            return await _RETRY(client.get_recent_observations_for_species)(
                region_code=_require(arguments, "regionCode"),
                species_code=_require(arguments, "speciesCode"),
                back=arguments.get("back", self.plugin_config.default_back),
                max_results=arguments.get(
                    "maxResults", self.plugin_config.default_max_results
                ),
                include_provisional=arguments.get("includeProvisional"),
                hotspot=arguments.get("hotspot"),
            )

        if tool_name == "get_notable_observations":
            return await _RETRY(client.get_notable_observations)(
                region_code=_require(arguments, "regionCode"),
                back=arguments.get("back", self.plugin_config.default_back),
                max_results=arguments.get(
                    "maxResults", self.plugin_config.default_max_results
                ),
                detail=detail,
            )

        if tool_name == "get_nearby_observations":
            return await _RETRY(client.get_nearby_observations)(
                lat=_require(arguments, "lat"),
                lng=_require(arguments, "lng"),
                dist=arguments.get("dist"),
                back=arguments.get("back", self.plugin_config.default_back),
                max_results=arguments.get(
                    "maxResults", self.plugin_config.default_max_results
                ),
                include_provisional=arguments.get("includeProvisional"),
                hotspot=arguments.get("hotspot"),
            )

        if tool_name == "get_nearby_notable_observations":
            return await _RETRY(client.get_nearby_notable_observations)(
                lat=_require(arguments, "lat"),
                lng=_require(arguments, "lng"),
                dist=arguments.get("dist"),
                back=arguments.get("back", self.plugin_config.default_back),
                max_results=arguments.get(
                    "maxResults", self.plugin_config.default_max_results
                ),
                detail=detail,
            )

        if tool_name == "get_nearby_observations_for_species":
            return await _RETRY(client.get_nearby_observations_for_species)(
                lat=_require(arguments, "lat"),
                lng=_require(arguments, "lng"),
                species_code=_require(arguments, "speciesCode"),
                dist=arguments.get("dist"),
                back=arguments.get("back", self.plugin_config.default_back),
                max_results=arguments.get(
                    "maxResults", self.plugin_config.default_max_results
                ),
                include_provisional=arguments.get("includeProvisional"),
            )

        if tool_name == "get_hotspots":
            return await _RETRY(client.get_hotspots)(
                region_code=_require(arguments, "regionCode"),
                back=arguments.get("back"),
            )

        if tool_name == "get_nearby_hotspots":
            return await _RETRY(client.get_nearby_hotspots)(
                lat=_require(arguments, "lat"),
                lng=_require(arguments, "lng"),
                dist=arguments.get("dist"),
                back=arguments.get("back"),
            )

        if tool_name == "get_taxonomy":
            query = arguments.get("query")
            return await _RETRY(client.get_taxonomy)(
                locale=arguments.get("locale", "en"),
                # A search with no `cat` covers every category: a caller
                # looking for "Myrtle Warbler" (a subspecies group) should
                # not have to know eBird files it under 'issf'.
                cat=arguments.get("cat", None if query else "species"),
                query=query,
            )

        if tool_name == "get_taxonomy_forms":
            return await _RETRY(client.get_taxonomy_forms)(
                species_code=_require(arguments, "speciesCode"),
            )

        if tool_name == "find_region":
            query = arguments.get("query")
            parent = arguments.get("parent")
            region_type = arguments.get("type")
            if not query and not parent and region_type != "country":
                raise ToolInputError(
                    "find_region needs `query` (a place name or region "
                    "code, e.g. query='kenai peninsula') or `parent` (a "
                    "region code whose sub-regions to list, e.g. "
                    "parent='US-AK')."
                )
            return await client.find_regions(
                query=query, parent=parent, region_type=region_type
            )

        if tool_name == "get_species_list":
            return await _RETRY(client.get_species_list)(
                region_code=_require(arguments, "regionCode"),
                query=arguments.get("query"),
            )

        if tool_name == "get_historic_observations":
            day = dt.date.fromisoformat(_require(arguments, "date"))
            return await _RETRY(client.get_historic_observations)(
                region_code=_require(arguments, "regionCode"),
                year=day.year,
                month=day.month,
                day=day.day,
                max_results=arguments.get("maxResults", _MAX_RESULTS_CEILING),
                include_provisional=arguments.get("includeProvisional"),
                hotspot=arguments.get("hotspot"),
            )

        if tool_name == "get_checklist_stats":
            region = _require(arguments, "regionCode")
            if _LOCID_RE.fullmatch(region):
                raise ToolInputError(
                    f"get_checklist_stats does not take a hotspot location "
                    f"ID: eBird reports zero checklists for {region!r} "
                    f"here even on days it has some. Use the code of the "
                    f"county or state the hotspot is in (find_region), or "
                    f"get_historic_observations with the L-code to see "
                    f"what was reported there."
                )
            day = dt.date.fromisoformat(_require(arguments, "date"))
            return await _RETRY(client.get_checklist_stats)(
                region_code=region,
                year=day.year,
                month=day.month,
                day=day.day,
            )

        raise _UnknownTool(tool_name)


class _UnknownTool(Exception):
    """Raised by _dispatch when an unrecognized tool_name reaches it."""


# ---- Validation helpers ---------------------------------------------------


def _upstream_error_titles(response: Any) -> str:
    """eBird's own explanation from an error body, or a short excerpt.

    eBird answers errors with {"errors": [{"status", "code", "title"}]};
    anything else (an HTML gateway page, plain text) is clipped."""
    try:
        errors = response.json().get("errors")
        titles = [
            e["title"]
            for e in errors
            if isinstance(e, dict) and isinstance(e.get("title"), str)
        ]
        if titles:
            return "; ".join(titles)[:300]
    except Exception:
        pass
    text = getattr(response, "text", "") or ""
    return " ".join(text.split())[:300]


def _http_error_message(exc: httpx.HTTPStatusError) -> str:
    """A tool error that says whose problem an upstream status is, and
    what to do about it. Always starts 'eBird API HTTP <status>'."""
    response = exc.response
    status = response.status_code
    detail = _upstream_error_titles(response)
    head = f"eBird API HTTP {status}"
    if detail:
        head += f": {detail}"
    if not head.endswith("."):
        head += "."

    if status == 400 and "unknown species" in detail.lower():
        hint = (
            "eBird does not know that speciesCode. Look the bird up with "
            "get_taxonomy(query='<name>') and use the speciesCode it returns."
        )
    elif status == 400:
        hint = (
            "eBird rejected an argument. Check regionCode and speciesCode "
            "against get_taxonomy / get_hotspots rather than guessing them."
        )
    elif status in (401, 403):
        hint = (
            "This server's eBird API key was refused. That is a server "
            "configuration problem, not a problem with the request; "
            "retrying will not help."
        )
    elif status == 404:
        hint = (
            "eBird has nothing at that path, which usually means a "
            "regionCode or speciesCode it does not recognise."
        )
    elif status == 429:
        hint = (
            "eBird is rate-limiting this server's shared API key. Wait a "
            "few minutes before retrying; repeating the call now makes it "
            "worse."
        )
    elif status >= 500:
        hint = (
            "This is a failure on eBird's side, not a problem with the "
            "request. Try again shortly."
        )
    else:
        hint = ""
    return f"{head} {hint}".strip()


def _unknown_parent_message(parent: str) -> str:
    """Tool error for a find_region `parent` that is not a region code."""
    msg = (
        f"Unknown parent region: {parent!r} is not an eBird country or "
        f"state / province code."
    )
    index = regions.load_index()
    country = parent.split("-")[0]
    if index is not None and "-" in parent and country in index.by_code:
        msg += (
            f" {country} is {index.by_code[country].name}: list its "
            f"regions with find_region(parent='{country}')."
        )
    else:
        msg += (
            " Find the code first with find_region(query=<country or "
            "state name>)."
        )
    return msg


def _require(args: Dict[str, Any], key: str) -> Any:
    """Fetch a required argument or reject the call.

    Raises ToolInputError rather than KeyError so a missing argument is
    classified as the caller mistake it is. A genuine KeyError escaping
    _dispatch now means a real bug and keeps its ERROR + traceback.
    """
    if key not in args or args[key] in (None, ""):
        raise ToolInputError(f"Missing required argument: {key}")
    return args[key]


def _clamp_and_validate(args: Dict[str, Any]) -> Dict[str, Any]:
    """Clamp numeric args and validate string args against expected formats.

    Numeric args (back, maxResults, dist) get silently clamped into the range
    eBird accepts — better than a 400 round-trip. String args that flow into
    URL paths or take a known set of values are rejected outright with a
    clear error.

    An explicit JSON null is treated as "argument omitted" and dropped here,
    once. Downstream code reads arguments with ``.get(key, default)``, which
    returns None for a present-but-null key — so a null ``maxResults`` used
    to skip both the clamp and the default and reach eBird uncapped.
    """
    out = {k: v for k, v in args.items() if v is not None}

    if "regionCode" in out and out["regionCode"] is not None:
        v = out["regionCode"]
        if not isinstance(v, str) or not _REGION_RE.fullmatch(v):
            raise ToolInputError(
                f"Invalid regionCode: {v!r}. Expected e.g. 'US', 'US-NY', "
                f"'US-NY-109', or a hotspot location ID like 'L12345'."
            )

    if "speciesCode" in out and out["speciesCode"] is not None:
        v = out["speciesCode"]
        if not isinstance(v, str) or not _SPECIES_RE.fullmatch(v):
            raise ToolInputError(
                f"Invalid speciesCode: {v!r}. Expected lowercase alphanumeric, "
                f"e.g. 'amecro' for American Crow. Note: these are eBird's "
                f"own codes (usually 6 letters), NOT 4-letter banding alpha "
                f"codes. Look one up with get_taxonomy(query='<bird name>')."
            )

    if "cat" in out and out["cat"] is not None:
        v = out["cat"]
        # isinstance first: an unhashable value (a list) would raise
        # TypeError on the set lookup and be logged as a server fault.
        # One category or a comma-separated list, as eBird itself accepts.
        parts = (
            [p.strip() for p in v.split(",")] if isinstance(v, str) else []
        )
        if not parts or any(p not in _TAXONOMY_CAT for p in parts):
            raise ToolInputError(
                f"Invalid cat: {v!r}. Allowed: {sorted(_TAXONOMY_CAT)}, "
                f"or several separated by commas (e.g. 'species,issf')."
            )
        out["cat"] = ",".join(dict.fromkeys(parts))

    # `fmt` is no longer a tool argument (the CSV path never worked: the
    # response was parsed as JSON). "json" is still accepted so an older
    # caller that sends the default keeps working.
    if "fmt" in out:
        if out["fmt"] != "json":
            raise ToolInputError(
                f"Invalid fmt: {out['fmt']!r}. Only JSON is supported; omit "
                f"this argument."
            )
        del out["fmt"]

    if "locale" in out and out["locale"] is not None:
        v = out["locale"]
        if not isinstance(v, str) or not _LOCALE_RE.fullmatch(v):
            raise ToolInputError(
                f"Invalid locale: {v!r}. Expected ISO codes like 'en', 'es', 'pt_BR'."
            )

    if "query" in out:
        v = out["query"]
        if not isinstance(v, str):
            raise ToolInputError(
                f"Invalid query: {v!r}. Expected text: a name or a code."
            )
        v = v.strip()
        if len(v) > _MAX_QUERY_CHARS:
            raise ToolInputError(
                f"Invalid query: {len(v)} characters. Use a name or "
                f"code of at most {_MAX_QUERY_CHARS} characters."
            )
        if v:
            out["query"] = v
        else:
            # Blank means "no search", the same as omitting it.
            del out["query"]

    if "parent" in out:
        v = out["parent"]
        # Upper-cased rather than rejected: 'us-ak' can only mean US-AK.
        v = v.strip().upper() if isinstance(v, str) else v
        if not isinstance(v, str) or not _PARENT_REGION_RE.fullmatch(v):
            raise ToolInputError(
                f"Invalid parent: {out['parent']!r}. Expected a country "
                f"code ('US') or a state / province code ('US-AK')."
            )
        out["parent"] = v

    if "type" in out:
        v = out["type"]
        if not isinstance(v, str) or v not in regions.REGION_TYPES:
            raise ToolInputError(
                f"Invalid type: {v!r}. Allowed: "
                f"{list(regions.REGION_TYPES)}."
            )

    if "date" in out:
        out["date"] = _validate_date(out["date"])

    if out.get("back") is not None:
        out["back"] = _clamp_int(out["back"], 1, 30, "back")
    if out.get("maxResults") is not None:
        out["maxResults"] = _clamp_int(
            out["maxResults"], 1, _MAX_RESULTS_CEILING, "maxResults"
        )
    if out.get("dist") is not None:
        out["dist"] = _clamp_int(out["dist"], 0, 50, "dist")

    if out.get("lat") is not None:
        lat = _coerce_float(out["lat"], "lat")
        if not (-90 <= lat <= 90):
            raise ToolInputError(f"Invalid lat: {lat}. Must be between -90 and 90.")
        out["lat"] = lat
    if out.get("lng") is not None:
        lng = _coerce_float(out["lng"], "lng")
        if not (-180 <= lng <= 180):
            raise ToolInputError(f"Invalid lng: {lng}. Must be between -180 and 180.")
        out["lng"] = lng

    return out


def _validate_date(value: Any) -> str:
    """A caller's `date` as a zero-padded ISO string, or ToolInputError.

    Checked here because eBird answers a date that does not exist
    (2026-02-30) with HTTP 500, which would read as their outage. One day
    of slack on "the future": the date is local to the place observed,
    which can be a day ahead of UTC.
    """
    match = _DATE_RE.fullmatch(value.strip()) if isinstance(value, str) else None
    if match is None:
        raise ToolInputError(
            f"Invalid date: {value!r}. Expected YYYY-MM-DD, e.g. "
            f"'2026-05-17'."
        )
    year, month, day = match.groups()
    iso = f"{year}-{month.zfill(2)}-{day.zfill(2)}"
    try:
        parsed = dt.date.fromisoformat(iso)
    except ValueError:
        raise ToolInputError(
            f"Invalid date: {value!r} is not a real calendar date."
        ) from None
    if parsed.year < _MIN_DATE_YEAR:
        raise ToolInputError(
            f"Invalid date: {value!r}. eBird has no records before "
            f"{_MIN_DATE_YEAR}."
        )
    today = _now_naive_utc().date()
    if parsed > today + dt.timedelta(days=1):
        raise ToolInputError(
            f"Invalid date: {iso} is in the future (today is {today}). "
            f"Nothing has been reported for it yet."
        )
    return iso


def _clamp_int(value: Any, lo: int, hi: int, name: str) -> int:
    """Coerce a caller-supplied integer argument, then clamp it.

    The ONLY sanctioned int() over a caller argument. A bare int() at a
    call site would surface Python's own "invalid literal for int() with
    base 10: 'abc'" — useless to the caller and, worse, indistinguishable
    from a server fault in the logs. Raising ToolInputError names the
    argument and the offending value instead.
    ``tests/test_caller_error_logging.py`` sweeps the AST to keep it that
    way.
    """
    try:
        i = int(value)
    except (TypeError, ValueError, OverflowError):
        # OverflowError: json.loads accepts Infinity, and int(inf) raises it.
        raise ToolInputError(f"Invalid {name}: {value!r}. Expected integer.")
    return max(lo, min(hi, i))


def _coerce_float(value: Any, name: str) -> float:
    """Coerce a caller-supplied float argument. See _clamp_int."""
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ToolInputError(f"Invalid {name}: {value!r}. Expected number.")


def _ok(text: str, structured: Optional[Dict[str, Any]] = None) -> ToolResult:
    return ToolResult(
        content=[{"type": "text", "text": text}],
        structured_content=structured,
        success=True,
    )


# ---- Provenance + time helpers --------------------------------------------


def _utcnow_iso() -> str:
    """Current UTC time as ``2026-05-13T19:24:00Z``. Centralized so tests can
    monkeypatch a single function."""
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now_naive_utc() -> dt.datetime:
    """Current UTC time as a naive datetime, matching the naive datetimes that
    `_parse_ebird_datetime` returns. Patched in tests for stable comparisons."""
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def _pretty_param(v: Any) -> str:
    if v is True:
        return "true"
    if v is False:
        return "false"
    return str(v)


def _finalize_response(
    *,
    url: str,
    params: Dict[str, Any],
    body: str,
    caveats: List[Dict[str, Any]],
    retrieved_at: str,
) -> str:
    """Wrap a formatted body with provenance + caveats + retrieved-at footer.

    Renders the ``message`` of each caveat except those marked ``_in_body``,
    whose prose the body already carries — rendering those here would print
    them twice. ``retrieved_at`` is passed in rather than read from the
    clock so the text footer and structuredContent report the same instant.
    """
    parts: List[str] = [f"Source: {url}"]
    if params:
        params_str = ", ".join(f"{k}={_pretty_param(v)}" for k, v in params.items())
        parts.append(f"Query: {params_str}")
    parts.append("")  # blank line after provenance header

    for caveat in caveats:
        if caveat.get("_in_body"):
            continue
        parts.append(caveat["message"])
        parts.append("")

    parts.append(body)
    parts.append("")
    parts.append(f"_Retrieved: {retrieved_at}_")
    return "\n".join(parts)


def _parse_ebird_datetime(value: Any) -> Optional[dt.datetime]:
    """Parse the various date / datetime string shapes eBird returns. Returns
    None on anything unrecognizable so callers can skip the field cleanly."""
    if not value or not isinstance(value, str):
        return None
    for fmt in (
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d",
    ):
        try:
            return dt.datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def _days_ago(value: Any) -> Optional[int]:
    """Days between an eBird timestamp and now. Accurate to +/- 1 day.

    eBird reports observation times in the LOCAL time of the observation
    and carries no timezone offset, so this compares a local date against
    a UTC one. Near midnight, or for an observer far from UTC (Alaska is
    UTC-8/-9 — most of this deployment's traffic), the result can be off
    by a day in either direction.

    Not corrected, because correcting it would mean inferring a timezone
    from lat/lng and presenting a guess as precision. One day of slack
    does not change what this value is used for — ranking hotspots by
    recency and flagging a stale search window — and both callers of it
    are documented as approximate rather than silently exact.
    """
    parsed = _parse_ebird_datetime(value)
    if parsed is None:
        return None
    return (_now_naive_utc().date() - parsed.date()).days


def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance, kilometers. Mean Earth radius 6371.0088 km."""
    R = 6371.0088
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


# ---- Caveats --------------------------------------------------------------


def _text_was_clipped(body: str) -> bool:
    """Did the size backstop drop records from the TEXT rendering?

    Only the text is ever clipped — structuredContent always carries the
    complete row set — so this drives a caveat pointing the reader at the
    machine-readable half rather than letting them read a partial list as
    the whole answer.
    """
    return _SIZE_CEILING_MARKER in body


def _caveat(code: str, message: str, *, in_body: bool = False) -> Dict[str, Any]:
    """Build one caveat.

    ONE list feeds both channels: ``_finalize_response`` renders ``message``
    into the text and the structured builder emits {code, message}. They
    cannot drift because there is no second source.

    ``in_body=True`` marks a caveat whose prose is already woven into the
    body — the absence-of-evidence framing deliberately lives there rather
    than in the caveat block, because a model skims a leading warning list
    but reads the answer. It still travels in structuredContent, so a
    caller can branch on the code without parsing prose.
    """
    return {"code": code, "message": message, "_in_body": in_body}


_NOTABLE_IS_LOCAL_CAVEAT = (
    "⚠️ NOTABLE-IS-LOCAL: in eBird, 'notable' means rare *for this specific "
    "location*. A notable bird in one county may be common in the next — do "
    "not generalize to regional or national rarity from a notable list."
)

_REGION_DEDUPED_CAVEAT = (
    "⚠️ ONE-RECORD-PER-SPECIES: this region pull returns only the single most "
    "recent observation of each species. The location on each record is just "
    "wherever that species was last seen *anywhere in the region* — it is NOT "
    "a complete per-location feed. Do NOT filter this list by location to "
    "answer \"what was seen at <place>\": that silently drops every species "
    "that was present there but last reported elsewhere in the region. "
    "Instead, resolve the place to an eBird hotspot L-code (get_hotspots / "
    "get_nearby_hotspots) and re-call this tool with that L-code as "
    "regionCode, or use get_nearby_observations with the place's lat/lng. "
    "Keep the region-wide call only for the region-wide picture."
)


_HISTORIC_DEDUPED_CAVEAT = (
    "⚠️ ONE-RECORD-PER-SPECIES: this returns only the latest observation of "
    "each species on that day. The location on each record is just where "
    "that species was last reported *anywhere in the region* that day — it "
    "is NOT a complete per-location list, and the rows are NOT every "
    "sighting. Do NOT filter this list by location to answer \"what was "
    "seen at <place>\": resolve the place to a hotspot L-code (get_hotspots "
    "/ get_nearby_hotspots) and re-call this tool with that L-code as "
    "regionCode. The number of distinct checklists in these rows also "
    "understates the day's effort: get_checklist_stats has the real count."
)


def _build_caveats(
    tool_name: str,
    data: Any,
    arguments: Dict[str, Any],
    plugin_config: EBirdPluginConfig,
    body: str = "",
) -> List[Dict[str, Any]]:
    """Compute civic-AI caveats as coded objects.

    ONE list drives both output channels: ``_finalize_response`` renders
    each ``message`` into the text block, and ``_build_structured`` emits
    {code, message} into structuredContent. A qualification that used to be
    prose a model had to notice is now something a caller can branch on,
    and the two cannot disagree because there is no second source.

    Best-effort: any unexpected error degrades silently to an empty list so
    a caveat-formatting bug never breaks an otherwise-good response.
    """
    try:
        caveats: List[Dict[str, Any]] = []

        # NOTABLE-IS-LOCAL fires on the tool, not the data — even empty notable
        # responses get it, because a model might read "no notable" as "no rare
        # birds in the area" when it really means "no birds notable HERE."
        if tool_name in _NOTABLE_TOOLS:
            caveats.append(
                _caveat(CAVEAT_NOTABLE_IS_LOCAL, _NOTABLE_IS_LOCAL_CAVEAT)
            )

        # ONE-RECORD-PER-SPECIES fires on the tool + regionCode shape, not the
        # data: it warns about how the result may be *used*, so it must fire
        # even on empty/small results. Suppressed when regionCode is already an
        # L-code (the list is then location-scoped — nothing to misfilter).
        if tool_name in _REGION_DEDUPED_TOOLS:
            region = arguments.get("regionCode")
            if isinstance(region, str) and not _LOCID_RE.fullmatch(region):
                caveats.append(
                    _caveat(
                        CAVEAT_ONE_RECORD_PER_SPECIES,
                        _HISTORIC_DEDUPED_CAVEAT
                        if tool_name == "get_historic_observations"
                        else _REGION_DEDUPED_CAVEAT,
                    )
                )

        if (
            tool_name == "get_taxonomy_forms"
            and isinstance(data, list)
            and len(data) > 1
        ):
            requested = arguments.get("speciesCode", "?")
            caveats.append(
                _caveat(
                    CAVEAT_TAXONOMIC_AMBIGUITY,
                    f"⚠️ TAXONOMIC AMBIGUITY: {len(data)} taxonomic forms "
                    f"exist for '{requested}' (subspecies / hybrids / "
                    f"spuhs). Observers may report sightings under any of "
                    f"these codes — query each form separately before "
                    f"aggregating, or ask the user which form they meant.",
                )
            )

        # Hotspot species totals invite a comparison eBird cannot support.
        # Fires on the tool, like NOTABLE-IS-LOCAL: the misreading is
        # available as soon as the numbers are.
        if tool_name in _HOTSPOT_TOOLS and isinstance(data, list) and data:
            caveats.append(
                _caveat(
                    CAVEAT_UNCOMPARABLE_SPECIES_TOTALS,
                    "⚠️ UNCOMPARABLE TOTALS: all-time species counts are NOT "
                    "comparable across hotspots. eBird returns no per-hotspot "
                    "checklist count, so a site with 200 species over 5000 "
                    "checklists is indistinguishable here from one with 200 "
                    "over 50. Rank by days_since_last_obs for activity, not "
                    "by numSpeciesAllTime for quality.",
                )
            )

        # The two tools whose result set no caller argument bounds. Both
        # cap structuredContent at _MAX_STRUCTURED_ROWS, and both say so.
        if (
            tool_name in _HOTSPOT_TOOLS
            and isinstance(data, list)
            and len(data) > _MAX_STRUCTURED_ROWS
        ):
            caveats.append(
                _caveat(
                    CAVEAT_ROWS_TRUNCATED,
                    f"⚠️ ROWS TRUNCATED: {len(data):,} hotspots match this "
                    f"region but only the first {_MAX_STRUCTURED_ROWS:,} "
                    f"are in structuredContent — the full set would exceed "
                    f"this server's response limit. summary.total_count is "
                    f"the real figure; the rows are a prefix of it, in "
                    f"eBird's own order, NOT the most active ones. Query a "
                    f"smaller region (subnational2 / county codes) or use "
                    f"get_nearby_hotspots around a point of interest.",
                )
            )

        if tool_name == "get_taxonomy" and isinstance(data, list):
            total = len(data)
            if total > _MAX_STRUCTURED_ROWS:
                caveats.append(
                    _caveat(
                        CAVEAT_ROWS_TRUNCATED,
                        f"⚠️ ROWS TRUNCATED: {total:,} taxonomy entries match "
                        f"this query but only the first "
                        f"{_MAX_STRUCTURED_ROWS:,} are in "
                        f"structuredContent — the full set is several "
                        f"megabytes and would exceed the response limit. "
                        f"summary.total_count is the real figure. "
                        + (
                            "Add a word to `query` to narrow the search."
                            if arguments.get("query")
                            else "To find a particular bird pass `query` "
                            "(a name or code); otherwise narrow with "
                            "`cat`, and do not treat this list as the "
                            "whole taxonomy."
                        ),
                    )
                )
            # A hybrid, spuh or slash is an observation the observer could
            # NOT resolve to one species. Counting them as species inflates
            # a total, and the text's per-record flags do not survive into
            # an aggregate.
            non_species = {
                e.get("category")
                for e in data[:_MAX_STRUCTURED_ROWS]
                if e.get("category") and e.get("category") != "species"
            }
            if non_species:
                listed = ", ".join(sorted(non_species))
                caveats.append(
                    _caveat(
                        CAVEAT_NON_SPECIES_TAXA,
                        f"⚠️ NON-SPECIES TAXA: these results include "
                        f"categories that are not full species ({listed}). "
                        f"A hybrid, slash or 'spuh' is a record the observer "
                        f"could not resolve to one species — do not count "
                        f"them toward a species total. Filter on the `category` "
                        f"field.",
                    )
                )

        if tool_name == "find_region" and isinstance(data, list):
            total = len(data)
            cap = arguments.get("maxResults", _REGION_SEARCH_DEFAULT_ROWS)
            if total > cap:
                caveats.append(
                    _caveat(
                        CAVEAT_ROWS_TRUNCATED,
                        f"⚠️ ROWS TRUNCATED: {total:,} regions match but "
                        f"only the first {cap:,} are returned. "
                        f"summary.total_count is the real figure. Narrow "
                        f"the search with a longer `query`, `parent` or "
                        f"`type`, or raise maxResults (up to "
                        f"{_MAX_RESULTS_CEILING}).",
                    )
                )

        if tool_name == "get_checklist_stats" and isinstance(data, list):
            row = data[0] if data and isinstance(data[0], dict) else {}
            checklists = row.get("numChecklists")
            if (
                isinstance(checklists, int)
                and 0 < checklists < _LOW_EFFORT_CHECKLIST_THRESHOLD
            ):
                caveats.append(
                    _caveat(
                        CAVEAT_LOW_SURVEY_EFFORT,
                        f"⚠️ LOW SURVEY EFFORT: only {checklists} "
                        f"checklist{'s' if checklists != 1 else ''} that "
                        f"day. Absences and totals from so little effort "
                        f"usually mean no one looked, not no birds.",
                    )
                )

        if tool_name == "get_species_list" and isinstance(data, list):
            total = len(data)
            if total > _MAX_STRUCTURED_ROWS:
                caveats.append(
                    _caveat(
                        CAVEAT_ROWS_TRUNCATED,
                        f"⚠️ ROWS TRUNCATED: {total:,} taxa are on this "
                        f"list but only the first {_MAX_STRUCTURED_ROWS:,} "
                        f"are in structuredContent. summary.total_count is "
                        f"the real figure. Use a smaller region or pass "
                        f"`query`.",
                    )
                )
            counts = _category_counts(data[:_MAX_STRUCTURED_ROWS])
            other = {k: v for k, v in counts.items() if k != "species"}
            if other:
                listed = ", ".join(
                    f"{v:,} {k}" for k, v in sorted(other.items())
                )
                caveats.append(
                    _caveat(
                        CAVEAT_NON_SPECIES_TAXA,
                        f"⚠️ NON-SPECIES TAXA: {total:,} rows, of which "
                        f"{counts.get('species', 0):,} are full species; "
                        f"the rest ({listed}) are not. Report "
                        f"{counts.get('species', 0):,} as the species "
                        f"count, not the row count. Filter on the "
                        f"`category` field.",
                    )
                )

        if _text_was_clipped(body):
            caveats.append(
                _caveat(
                    CAVEAT_RESPONSE_SIZE_CEILING,
                    f"⚠️ TEXT CLIPPED: the rendered text hit this server's "
                    f"{_MAX_BODY_BYTES // 1024} KB backstop and shows only "
                    f"part of the result. The complete row set is in this "
                    f"response's structuredContent — read that rather than "
                    f"concluding the remainder does not exist.",
                )
            )

        if tool_name not in _OBSERVATION_TOOLS or not isinstance(data, list):
            return caveats

        count = len(data)
        if count == 0:
            # The absence-of-evidence framing is deliberately rendered in the
            # BODY, not the caveat block: a model skims a leading warning list
            # but reads the answer. It still travels in structuredContent
            # under a stable code so a caller can branch without parsing.
            caveats.append(
                _caveat(
                    CAVEAT_ABSENCE_OF_EVIDENCE,
                    _empty_observation_body(
                        tool_name, arguments, plugin_config.default_back
                    ),
                    in_body=True,
                )
            )
            return caveats

        unique_subIds = _unique_subIds(data)
        max_results = arguments.get("maxResults", plugin_config.default_max_results)
        hit_cap = isinstance(max_results, int) and count >= max_results

        # Sampling-size caveats are mutually exclusive — pick the most specific
        # one. SINGLE-RECORD > SINGLE-OBSERVER > LOW SURVEY EFFORT > SMALL
        # SAMPLE. Truncation suppresses LOW SURVEY EFFORT (when we hit the
        # cap, the small unique-checklist count could simply reflect that many
        # obs from a few birders saturated maxResults — not real low effort).
        if count == 1:
            caveats.append(
                _caveat(
                    CAVEAT_SINGLE_RECORD,
                    "⚠️ SINGLE-RECORD CLAIM: only 1 observation returned. Do "
                    "not report this as a trend or pattern — N=1 is an "
                    "anecdote, not a frequency claim. Check the review status "
                    "before treating as established.",
                )
            )
        elif unique_subIds == 1:
            caveats.append(
                _caveat(
                    CAVEAT_SINGLE_OBSERVER,
                    f"⚠️ SINGLE-OBSERVER PROVENANCE: all {count} observations "
                    f"come from one checklist (one birder, one trip). Verify "
                    f"the review status on each record before treating as "
                    f"established — a single-checklist rare-bird record could "
                    f"be a misidentification.",
                )
            )
        elif not hit_cap and 1 < unique_subIds < _LOW_EFFORT_CHECKLIST_THRESHOLD:
            caveats.append(
                _caveat(
                    CAVEAT_LOW_SURVEY_EFFORT,
                    f"⚠️ LOW SURVEY EFFORT: only {unique_subIds} distinct "
                    f"checklists contributed to these {count} observations. "
                    f"Absence of OTHER species in this area/window is much "
                    f"weaker evidence than in well-birded regions — it "
                    f"usually means no one looked, not no birds.",
                )
            )
        elif count < _SMALL_SAMPLE_THRESHOLD:
            caveats.append(
                _caveat(
                    CAVEAT_SMALL_SAMPLE,
                    f"⚠️ SMALL SAMPLE: only {count} observations returned. "
                    f"Trends, 'most common', and frequency claims are "
                    f"unreliable below {_SMALL_SAMPLE_THRESHOLD} records.",
                )
            )

        if hit_cap:
            caveats.append(
                _caveat(
                    CAVEAT_POSSIBLY_TRUNCATED,
                    f"⚠️ POSSIBLY TRUNCATED: returned {count} observations, "
                    f"which hits the maxResults cap ({max_results}). The true "
                    f"total may be larger — re-run with a higher maxResults, "
                    f"a smaller back, or a smaller dist to confirm.",
                )
            )

        # NULL COUNTS. eBird lets an observer record presence as "X" instead
        # of a number, which arrives as a missing howMany. Treating that as 0
        # in a sum silently undercounts, and it is the single most misread
        # field in this API — so it gets a code, not just a schema note.
        missing_counts = sum(1 for obs in data if obs.get("howMany") is None)
        if missing_counts:
            caveats.append(
                _caveat(
                    CAVEAT_COUNT_NOT_REPORTED,
                    f"⚠️ COUNTS NOT REPORTED: {missing_counts} of {count} "
                    f"observations record presence without a number (eBird "
                    f"'X'). Their howMany is null, which means PRESENT, NOT "
                    f"ZERO. Any total summed over these rows is a lower "
                    f"bound — do not present it as a population count.",
                )
            )

        # A single past day has no "window" to be stale within.
        stale = None
        if tool_name != "get_historic_observations":
            stale = _window_staleness_caveat(
                data,
                arguments.get("back"),
                plugin_config.default_back,
            )
        if stale:
            caveats.append(stale)

        return caveats
    except Exception:
        logger.exception(
            "Failed to build caveats for %s; continuing without", tool_name
        )
        return []


def _unique_subIds(observations: List[Dict[str, Any]]) -> int:
    """Count of distinct eBird checklist IDs. Each subId is one birding outing
    by one observer, so this is the natural 'effort' proxy when full-detail
    observer fields aren't present."""
    return len({obs.get("subId") for obs in observations if obs.get("subId")})


def _window_staleness_caveat(
    observations: List[Dict[str, Any]],
    requested_back: Any,
    default_back: int,
) -> Optional[Dict[str, Any]]:
    """Fires when the most recent observation in the result is much older than
    expected for the requested ``back`` window. Implies low birding effort
    rather than species turnover."""
    requested = isinstance(requested_back, int)
    back = requested_back if requested else default_back
    if not isinstance(back, int) or back <= 0:
        return None
    window = (
        f"you requested back={back}" if requested
        else f"default window, back={back}"
    )

    max_date: Optional[dt.datetime] = None
    for obs in observations:
        parsed = _parse_ebird_datetime(obs.get("obsDt"))
        if parsed is None:
            continue
        if max_date is None or parsed > max_date:
            max_date = parsed
    if max_date is None:
        return None

    days_old = (_now_naive_utc().date() - max_date.date()).days
    if days_old >= _STALE_WINDOW_MIN_DAYS and days_old > back / 2:
        return _caveat(
            CAVEAT_WINDOW_STALENESS,
            f"⚠️ WINDOW STALENESS: most recent observation is {days_old} days "
            f"old ({window}). No fresh observations in this "
            f"window — suggests low birding effort recently, not necessarily "
            f"species turnover.",
        )
    return None


# ---- Structured output ----------------------------------------------------
#
# Built from the RAW upstream `data`, in one place, rather than from inside
# the text formatters. That is deliberate: the formatters short-circuit on
# empty results (`_empty_observation_body`, the no-hotspots branch), and a
# structured builder living behind those early returns is exactly how a
# server ends up advertising an outputSchema and then returning no
# structuredContent on the zero-result path. Deriving from `data` makes the
# empty case fall out as `rows: []` with no special handling to forget.


def _structured_caveats(caveats: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Strip the internal render flag; emit only the wire fields."""
    return [
        {"code": c["code"], "message": c["message"]} for c in caveats
    ]


def _total_count(returned: int, cap: Any) -> Optional[int]:
    """How many exist upstream, or None when that is genuinely unknown.

    eBird returns no total alongside a result set. If the result came back
    short of the cap, it is complete and `returned` IS the total — 0
    included, which is a real answer meaning "none reported in this
    window". If it came back AT the cap, more may exist and we do not know
    how many, so the honest value is null. Reporting `returned` there would
    dress a capped sample up as a complete census.
    """
    if isinstance(cap, int) and returned >= cap:
        return None
    return returned


_FULL_DETAIL_ROW_FIELDS = (
    "subnational2Code",
    "subnational2Name",
    "subnational1Code",
    "subnational1Name",
    "countryCode",
    "countryName",
    "obsId",
    "presenceNoted",
    "hasRichMedia",
    "hasComments",
)


def _observation_rows(
    observations: List[Dict[str, Any]],
    *,
    query_lat: Optional[float],
    query_lng: Optional[float],
) -> List[Dict[str, Any]]:
    """eBird's own fields, unclipped and uncompacted.

    The text may render these as a compact table or drop some at the byte
    backstop; these rows never are. Truncating the machine-readable half
    would defeat the point of having one.
    """
    rows: List[Dict[str, Any]] = []
    for obs in observations:
        raw_dt = obs.get("obsDt")
        parsed = _parse_ebird_datetime(raw_dt)
        row: Dict[str, Any] = {
            "speciesCode": obs.get("speciesCode"),
            "comName": obs.get("comName"),
            "sciName": obs.get("sciName"),
            # Raw first, ours second and clearly labelled, so a caller can
            # tell eBird's value from our normalization of it.
            "obsDt": raw_dt,
            "obsDtIso": parsed.isoformat() if parsed else None,
            # NOT defaulted to 0: a missing howMany means "present, count
            # not reported", which is a different claim from zero.
            "howMany": obs.get("howMany"),
            "lat": obs.get("lat"),
            "lng": obs.get("lng"),
            "locId": obs.get("locId"),
            "locName": obs.get("locName"),
            "obsValid": obs.get("obsValid"),
            "obsReviewed": obs.get("obsReviewed"),
            "subId": obs.get("subId"),
            "distance_km": None,
        }
        # detail=full extras, copied only when eBird sent them so a simple
        # row is not padded with nulls. The observer's name fields
        # (userDisplayName, firstName, lastName) are deliberately NOT
        # copied: names stay out of the machine-readable channel.
        for field in _FULL_DETAIL_ROW_FIELDS:
            if field in obs:
                row[field] = obs[field]
        if (
            query_lat is not None
            and query_lng is not None
            and obs.get("lat") is not None
            and obs.get("lng") is not None
        ):
            try:
                row["distance_km"] = round(
                    _haversine_km(
                        float(query_lat),
                        float(query_lng),
                        float(obs["lat"]),
                        float(obs["lng"]),
                    ),
                    3,
                )
            except (TypeError, ValueError):
                pass
        # Every key is always present, even when null. Two reasons: a
        # caller gets one predictable row shape instead of having to probe
        # for optional keys, and null is itself information here — howMany
        # null means "present, count not reported", distance_km null means
        # "not a proximity query". Correspondingly every field is declared
        # nullable in the schema, because eBird genuinely omits fields
        # across endpoints and detail levels, and a schema must not be
        # violated by real data.
        rows.append(row)
    return rows


def _hotspot_rows(
    hotspots: List[Dict[str, Any]],
    *,
    query_lat: Optional[float],
    query_lng: Optional[float],
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for h in hotspots:
        latest = h.get("latestObsDt")
        row: Dict[str, Any] = {
            "locId": h.get("locId"),
            "locName": h.get("locName"),
            "lat": h.get("lat"),
            "lng": h.get("lng"),
            "numSpeciesAllTime": h.get("numSpeciesAllTime"),
            "latestObsDt": latest,
            # The activity signal that species totals cannot provide.
            "days_since_last_obs": _days_ago(latest) if latest else None,
            "distance_km": None,
        }
        if (
            query_lat is not None
            and query_lng is not None
            and h.get("lat") is not None
            and h.get("lng") is not None
        ):
            try:
                row["distance_km"] = round(
                    _haversine_km(
                        float(query_lat),
                        float(query_lng),
                        float(h["lat"]),
                        float(h["lng"]),
                    ),
                    3,
                )
            except (TypeError, ValueError):
                pass
        rows.append(row)
    return rows


# Fields a caller can act on. eBird taxonomy entries also carry taxonOrder,
# familyCode, comNameCodes and sciNameCodes; those are internal ordering
# keys and search indices — taxonOrder is renumbered with each annual
# release — so they are omitted rather than shipped because they exist.
_TAXONOMY_ROW_FIELDS = (
    "speciesCode",
    "comName",
    "sciName",
    "category",
    "order",
    "familyComName",
    "familySciName",
    "bandingCodes",
)


def _taxonomy_rows(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        {field: entry.get(field) for field in _TAXONOMY_ROW_FIELDS}
        for entry in entries
    ]


_SPECIES_LIST_ROW_FIELDS = (
    "comName",
    "sciName",
    "category",
    "familyComName",
    "familySciName",
    "order",
)


def _category_counts(entries: List[Any]) -> Dict[str, int]:
    """Entries per eBird taxonomic category; entries without one are
    left out."""
    counts: Dict[str, int] = {}
    for entry in entries:
        category = entry.get("category") if isinstance(entry, dict) else None
        if isinstance(category, str) and category:
            counts[category] = counts.get(category, 0) + 1
    return counts


def _build_structured(
    tool_name: str,
    data: Any,
    arguments: Dict[str, Any],
    plugin_config: EBirdPluginConfig,
    *,
    url: str,
    params: Dict[str, Any],
    caveats: List[Dict[str, Any]],
    retrieved_at: str,
) -> Optional[Dict[str, Any]]:
    """Assemble the declared envelope, or None for tools without a schema.

    Never returns None for a tool that declares an outputSchema — including
    when `data` is empty. A declared schema is binding: advertising one and
    then omitting structuredContent is a conformance break a validating
    client would be right to reject.
    """
    if tool_name not in TOOL_OUTPUT_SCHEMAS:
        return None
    if not isinstance(data, list):
        data = []

    envelope: Dict[str, Any] = {
        "query": {"source": url, "params": dict(params)},
        "caveats": _structured_caveats(caveats),
    }

    if tool_name in _OBSERVATION_TOOLS:
        nearby = tool_name in _NEARBY_OBSERVATION_TOOLS
        rows = _observation_rows(
            data,
            query_lat=arguments.get("lat") if nearby else None,
            query_lng=arguments.get("lng") if nearby else None,
        )
        cap = arguments.get("maxResults", plugin_config.default_max_results)
        envelope["rows"] = rows
        envelope["summary"] = {
            "returned": len(rows),
            "total_count": _total_count(len(rows), cap),
            "truncated": False,
            "retrieved_at": retrieved_at,
            # Grain matters: "how many species" is not "how many rows", and
            # "how much evidence" is checklists, not rows. Reporting all
            # three means a caller never has to guess which one a bare
            # count meant.
            "distinct_species": len(
                {r.get("speciesCode") for r in rows if r.get("speciesCode")}
            ),
            "distinct_checklists": len(
                {r.get("subId") for r in rows if r.get("subId")}
            ),
            "distinct_locations": len(
                {r.get("locId") for r in rows if r.get("locId")}
            ),
            "counts_not_reported": sum(
                1 for r in rows if r.get("howMany") is None
            ),
        }
        return envelope

    if tool_name == "get_taxonomy":
        # The one deliberately-capped structured channel; see
        # _MAX_STRUCTURED_ROWS for the measurements behind it.
        total = len(data)
        shown = data[:_MAX_STRUCTURED_ROWS]
        rows = _taxonomy_rows(shown)
        categories: Dict[str, int] = {}
        for row in rows:
            category = row.get("category")
            if category:
                categories[category] = categories.get(category, 0) + 1
        envelope["rows"] = rows
        envelope["summary"] = {
            "returned": len(rows),
            # Knowable exactly, because get_taxonomy is served from the
            # local bundle. Truncation here does not make the total
            # unknown, so this stays a real number rather than null.
            "total_count": total,
            "truncated": total > len(rows),
            "retrieved_at": retrieved_at,
            "categories": categories,
        }
        return envelope

    if tool_name == "find_region":
        # The list is local, so the total is exact even when maxResults
        # holds rows back.
        total = len(data)
        cap = arguments.get("maxResults", _REGION_SEARCH_DEFAULT_ROWS)
        rows = [dict(r) for r in data[:cap] if isinstance(r, dict)]
        envelope["rows"] = rows
        envelope["summary"] = {
            "returned": len(rows),
            "total_count": total,
            "truncated": total > len(rows),
            "retrieved_at": retrieved_at,
        }
        return envelope

    if tool_name == "get_species_list":
        # A region's list runs to about 2,000 taxa at most, but no argument
        # bounds it, so it takes the same cap as the other unbounded tools.
        total = len(data)
        rows = []
        for entry in data[:_MAX_STRUCTURED_ROWS]:
            if not isinstance(entry, dict):
                continue
            code = entry.get("speciesCode")
            if not isinstance(code, str):
                continue
            row: Dict[str, Any] = {"speciesCode": code}
            for field in _SPECIES_LIST_ROW_FIELDS:
                value = entry.get(field)
                row[field] = value if isinstance(value, str) else None
            rows.append(row)
        envelope["rows"] = rows
        envelope["summary"] = {
            "returned": len(rows),
            # eBird returned the whole list, so the total is exact.
            "total_count": total,
            "truncated": total > len(rows),
            "retrieved_at": retrieved_at,
            "region_total": getattr(data, "region_total", total),
            "categories": _category_counts(rows),
        }
        return envelope

    if tool_name == "get_checklist_stats":
        rows = [dict(r) for r in data if isinstance(r, dict)]
        envelope["rows"] = rows
        envelope["summary"] = {
            "returned": len(rows),
            "total_count": len(rows),
            "truncated": False,
            "retrieved_at": retrieved_at,
        }
        return envelope

    if tool_name == "get_taxonomy_forms":
        # Upstream returns a bare list of code strings.
        codes = [c for c in data if isinstance(c, str)]
        rows = [{"speciesCode": code} for code in codes]
        envelope["rows"] = rows
        envelope["summary"] = {
            "returned": len(rows),
            "total_count": len(rows),
            "truncated": False,
            "retrieved_at": retrieved_at,
        }
        return envelope

    # Hotspots. get_hotspots/get_nearby_hotspots take no maxResults, so the
    # returned set is always complete and total_count is never null.
    nearby = tool_name == "get_nearby_hotspots"
    total = len(data)
    rows = _hotspot_rows(
        data[:_MAX_STRUCTURED_ROWS],
        query_lat=arguments.get("lat") if nearby else None,
        query_lng=arguments.get("lng") if nearby else None,
    )
    envelope["rows"] = rows
    envelope["summary"] = {
        "returned": len(rows),
        # eBird returned the whole set, so the total is known exactly even
        # when we decline to ship all of it. Truncating rows must not turn
        # a known count into a guess.
        "total_count": total,
        "truncated": total > len(rows),
        "retrieved_at": retrieved_at,
        # Counted over the rows actually shipped, so it agrees with what
        # the caller can see rather than describing rows it never got.
        "active_hotspots": sum(1 for r in rows if r.get("latestObsDt")),
    }
    return envelope


# ---- Body formatters ------------------------------------------------------


def _format_body(
    tool_name: str,
    data: Any,
    arguments: Dict[str, Any],
    plugin_config: EBirdPluginConfig,
) -> str:
    if tool_name in _OBSERVATION_TOOLS:
        return _format_observations(
            data,
            include_observer=plugin_config.include_observer_name,
            tool_name=tool_name,
            arguments=arguments,
            default_back=plugin_config.default_back,
        )
    if tool_name == "get_hotspots":
        return _format_hotspots(data, arguments=arguments, nearby=False)
    if tool_name == "get_nearby_hotspots":
        return _format_hotspots(data, arguments=arguments, nearby=True)
    if tool_name == "get_taxonomy":
        query = arguments.get("query")
        if query:
            return _format_taxonomy_search(
                data, query, locale=arguments.get("locale", "en")
            )
        return _format_taxonomy(data)
    if tool_name == "get_taxonomy_forms":
        return _format_taxonomy_forms(data)
    if tool_name == "find_region":
        return _format_regions(data, arguments)
    if tool_name == "get_species_list":
        return _format_species_list(data, arguments)
    if tool_name == "get_checklist_stats":
        return _format_checklist_stats(data, arguments)
    return json.dumps(data, indent=2)


def _format_observations(
    observations: List[Dict[str, Any]],
    *,
    include_observer: bool,
    tool_name: str,
    arguments: Dict[str, Any],
    default_back: Optional[int] = None,
) -> str:
    if not observations:
        return _empty_observation_body(tool_name, arguments, default_back)

    # The name arrives only with detail=full (the notable tools). Where no
    # row carries one there is nothing to show — and printing "anonymous"
    # would claim the observers hid their names when eBird simply did not
    # send them.
    include_observer = include_observer and any(
        obs.get("userDisplayName") for obs in observations
    )

    query_lat = arguments.get("lat") if tool_name in _NEARBY_OBSERVATION_TOOLS else None
    query_lng = arguments.get("lng") if tool_name in _NEARBY_OBSERVATION_TOOLS else None

    grain = _grain_summary(observations)

    if len(observations) > _COMPACT_FORMAT_THRESHOLD:
        return grain + _format_observations_compact(
            observations,
            include_observer=include_observer,
            query_lat=query_lat,
            query_lng=query_lng,
        )

    blocks = [
        _format_obs_block(
            obs,
            include_observer=include_observer,
            query_lat=query_lat,
            query_lng=query_lng,
        )
        for obs in observations
    ]
    return grain + _join_with_size_cap(blocks, sep="\n\n")


def _grain_summary(observations: List[Dict[str, Any]]) -> str:
    """Lead with the counts, because "how many" has four answers here.

    A reader (or a model) asked "how many X" will count what is in front
    of it. Rows are observations, not species, not checklists, not places
    — and a region pull that reports one species twice makes a row count
    an overcount of species. Stating all four up front, and naming the
    discrepancy explicitly when they diverge, is cheaper than correcting
    the conclusion afterwards. Mirrors summary.* in structuredContent.
    """
    rows = len(observations)
    species = len({o.get("speciesCode") for o in observations if o.get("speciesCode")})
    checklists = _unique_subIds(observations)
    locations = len({o.get("locId") for o in observations if o.get("locId")})

    line = (
        f"{rows} observation{'s' if rows != 1 else ''} · "
        f"{species} species · {checklists} checklist"
        f"{'s' if checklists != 1 else ''} · {locations} location"
        f"{'s' if locations != 1 else ''}"
    )
    if species and species != rows:
        direction = "over" if rows > species else "under"
        subject = (
            f"is {species} distinct species"
            if species == 1
            else f"are {species} distinct species"
        )
        line += (
            f"\nCounting rows would {direction}state the species total — "
            f"there {subject} across these {rows} records."
        )
    return line + "\n\n"


def _format_obs_block(
    obs: Dict[str, Any],
    *,
    include_observer: bool,
    query_lat: Optional[float],
    query_lng: Optional[float],
) -> str:
    com = obs.get("comName", "?")
    sci = obs.get("sciName", "?")
    code = obs.get("speciesCode")

    species_line = f"Species: {com} ({sci})"
    if code:
        species_line += f" [{code}]"

    how_many = (
        f"Count: {obs['howMany']}"
        if obs.get("howMany") is not None
        else "Count: present (no number reported)"
    )
    date_str = _format_date(obs.get("obsDt"))
    location_line = f"Location: {obs.get('locName', '?')} ({obs.get('locId', '?')})"
    coords = (
        f"{obs['lat']}, {obs['lng']}"
        if obs.get("lat") is not None and obs.get("lng") is not None
        else "Not available"
    )

    lines: List[str] = [
        species_line,
        f"Date: {date_str}",
        location_line,
        how_many,
        f"Coordinates: {coords}",
    ]

    if (
        query_lat is not None
        and query_lng is not None
        and obs.get("lat") is not None
        and obs.get("lng") is not None
    ):
        try:
            km = _haversine_km(
                float(query_lat),
                float(query_lng),
                float(obs["lat"]),
                float(obs["lng"]),
            )
            lines.append(f"Distance: {km:.1f} km from query point")
        except (TypeError, ValueError):
            pass

    lines.append(f"Review: {_review_label(obs)}")

    sub_id = obs.get("subId")
    if sub_id:
        lines.append(f"Checklist: https://ebird.org/checklist/{sub_id}")

    region = ", ".join(
        str(obs[field])
        for field in ("subnational2Name", "subnational1Name", "countryName")
        if obs.get(field)
    )
    if region:
        lines.append(f"Region: {region}")

    evidence = [
        label
        for field, label in (
            ("hasRichMedia", "photo or audio attached"),
            ("hasComments", "observer comments"),
        )
        if obs.get(field) is True
    ]
    if evidence:
        lines.append(
            "Evidence on the checklist: " + ", ".join(evidence)
        )

    if include_observer:
        name = obs.get("userDisplayName") or "not provided"
        lines.append(f"Observer: {name}")

    flag = _taxonomy_flag_for(com)
    if flag:
        lines.append(flag)

    return "\n".join(lines)


def _review_label(obs: Dict[str, Any]) -> str:
    """Translate obsValid / obsReviewed into a user-facing label.

    The two flags make four states, and the common one must not read as a
    warning:

    - valid, not reviewed — the ordinary record. It passed eBird's regional
      filters and never needed a reviewer. Most observations are this.
    - valid, reviewed — a reviewer looked and confirmed it.
    - NOT valid, not reviewed — PROVISIONAL: the filter flagged it (rare,
      out of season, high count) and no reviewer has ruled yet. This is the
      one that may be a misidentification. The notable tools return these;
      the others do only with includeProvisional=true.
    - not valid, reviewed — a reviewer rejected it.

    eBird's API reference does not define the fields; this reading comes
    from live responses and the includeProvisional parameter ("observations
    which have not yet been reviewed").
    """
    reviewed = obs.get("obsReviewed")
    valid = obs.get("obsValid")
    if reviewed is True and valid is True:
        return "✓ Reviewer-confirmed"
    if reviewed is True and valid is False:
        return "✗ Rejected by reviewer"
    if reviewed is False and valid is True:
        return "Accepted (passed eBird's filters; no review needed)"
    if reviewed is False and valid is False:
        return (
            "⏳ PROVISIONAL — flagged, awaiting review (may be a "
            "misidentification)"
        )
    return "Review status unknown"


def _taxonomy_flag_for(com_name: Any) -> str:
    """Best-effort taxonomic-category flag inferred from the common name.

    Without a session-level taxonomy cache, we still flag hybrids, spuhs,
    slashes, and subspecies/form records by their common-name pattern. eBird
    reserves parenthetical suffixes for taxonomic forms — false positives are
    unlikely. If a flag is wrong, the body is still correct; only the
    advisory is misplaced.
    """
    if not com_name or not isinstance(com_name, str):
        return ""
    lower = com_name.lower()
    if "(hybrid)" in lower:
        return (
            "⚠️ TAXONOMY: hybrid record — do NOT count toward species totals; "
            "this is a cross between two species."
        )
    if lower.endswith(" sp."):
        return (
            "⚠️ TAXONOMY: 'sp.' (spuh) record — observer could not identify to "
            "species; ambiguous between multiple possibilities."
        )
    if "/" in com_name:
        return (
            "⚠️ TAXONOMY: slash-code record — observer reported two possible "
            "species without confirming which; do not count as confirmed."
        )
    if "(" in com_name and ")" in com_name:
        return (
            "⚠️ TAXONOMY: subspecies / form record — this is one form of a "
            "broader species; other forms may be reported separately under "
            "different codes."
        )
    return ""


# ---- Compact rendering + size backstop -------------------------------------


def _join_with_size_cap(blocks: List[str], *, sep: str) -> str:
    """Join pre-formatted record blocks, truncating at a record boundary if
    the joined text would exceed ``_MAX_BODY_BYTES``. Truncation is never
    silent — a house-style notice replaces the dropped records."""
    total = len(blocks)
    sep_bytes = len(sep.encode("utf-8"))
    out: List[str] = []
    size = 0
    for block in blocks:
        added = len(block.encode("utf-8")) + (sep_bytes if out else 0)
        if size + added > _MAX_BODY_BYTES and out:
            shown = len(out)
            out.append(
                f"{_SIZE_CEILING_MARKER} showing {shown} of {total} records "
                f"— the formatted response hit this server's "
                f"{_MAX_BODY_BYTES // 1024} KB backstop. The remaining "
                f"{total - shown} records were returned by eBird but not "
                f"rendered here; they ARE present in full in this response's "
                f"structuredContent. Re-run with a smaller back, dist, or "
                f"maxResults for a complete, narrower text rendering."
            )
            break
        out.append(block)
        size += added
    return sep.join(out)


def _table_cell(value: Any) -> str:
    """Render a value for a pipe-delimited table row: pipes and newlines in
    field values would corrupt the row structure, so replace them."""
    return str(value).replace("|", "/").replace("\n", " ")


def _review_label_compact(obs: Dict[str, Any]) -> str:
    """Short review labels for table rows; same semantics as _review_label."""
    reviewed = obs.get("obsReviewed")
    valid = obs.get("obsValid")
    if reviewed is True and valid is True:
        return "confirmed"
    if reviewed is True and valid is False:
        return "REJECTED"
    if reviewed is False and valid is True:
        return "accepted"
    if reviewed is False and valid is False:
        return "PROVISIONAL"
    return "?"


def _format_observations_compact(
    observations: List[Dict[str, Any]],
    *,
    include_observer: bool,
    query_lat: Optional[float],
    query_lng: Optional[float],
) -> str:
    """Pipe-delimited table for large observation sets. The block format at
    ~325 bytes/record makes big responses multi-megabyte; rows keep the same
    facts (species, date, count, location, coords, review, checklist) at a
    fraction of the size. Small results stay on the block format, which
    reads better."""
    has_distance = query_lat is not None and query_lng is not None

    columns = ["Species [code]", "Date", "Count", "Location (locId)", "Lat,Lng"]
    if has_distance:
        columns.append("Km")
    columns += ["Review", "Checklist"]
    if include_observer:
        columns.append("Observer")

    rows: List[str] = []
    any_taxonomy_flag = False
    for obs in observations:
        com = obs.get("comName", "?")
        code = obs.get("speciesCode")
        species = f"{com} [{code}]" if code else str(com)
        if _taxonomy_flag_for(com):
            any_taxonomy_flag = True

        count = obs["howMany"] if obs.get("howMany") is not None else "present"
        coords = (
            f"{obs['lat']},{obs['lng']}"
            if obs.get("lat") is not None and obs.get("lng") is not None
            else "?"
        )
        cells: List[Any] = [
            species,
            _format_date(obs.get("obsDt")),
            count,
            f"{obs.get('locName', '?')} ({obs.get('locId', '?')})",
            coords,
        ]
        if has_distance:
            km = "?"
            if obs.get("lat") is not None and obs.get("lng") is not None:
                try:
                    km = "{:.1f}".format(
                        _haversine_km(
                            float(query_lat),
                            float(query_lng),
                            float(obs["lat"]),
                            float(obs["lng"]),
                        )
                    )
                except (TypeError, ValueError):
                    pass
            cells.append(km)
        cells.append(_review_label_compact(obs))
        cells.append(obs.get("subId") or "?")
        if include_observer:
            cells.append(obs.get("userDisplayName") or "not provided")

        rows.append(" | ".join(_table_cell(c) for c in cells))

    header: List[str] = [
        f"{len(observations)} observations — compact table, one record per "
        f"line. Checklist column: append the ID to "
        f"https://ebird.org/checklist/ for the full checklist. Review "
        f"column: 'accepted' passed eBird's filters without needing review; "
        f"'confirmed' was checked by a reviewer; 'PROVISIONAL' is flagged "
        f"and awaiting review (may be a misidentification); 'REJECTED' "
        f"means a reviewer rejected the record."
    ]
    if any_taxonomy_flag:
        header.append(
            "⚠️ TAXONOMY: rows whose species name contains '(hybrid)', "
            "'sp.', a slash, or a parenthetical form are not confirmed "
            "single-species records — do not count them toward species totals."
        )
    header.append("")
    header.append(" | ".join(columns))
    return "\n".join(header) + "\n" + _join_with_size_cap(rows, sep="\n")


def _narrowing_filters(arguments: Dict[str, Any]) -> List[str]:
    """Caller-applied filters that can manufacture a zero-record result.

    A zero produced by `hotspot=true` is a different claim from a zero
    over the whole region. Provisional records (flagged, awaiting review)
    are excluded unless `includeProvisional=true` — that is eBird's
    default, so it applies when the argument is omitted as well as when
    it is false. It removes only flagged reports, but those are exactly
    the rare and out-of-season ones a zero-record question is often about.
    The request already carries this diagnostic; not reporting it lets a
    filtered zero read as an absolute one.
    """
    applied: List[str] = []
    if arguments.get("hotspot") is True:
        applied.append(
            "hotspot=true — only observations at designated hotspots were "
            "considered; sightings logged at personal locations were excluded"
        )
    if arguments.get("includeProvisional") is False:
        applied.append(
            "includeProvisional=false — flagged reports still awaiting "
            "review were excluded; a recent rare or out-of-season sighting "
            "is often in exactly that state. Omitting the argument does "
            "the same (false is eBird's default); pass "
            "includeProvisional=true to include them"
        )
    dist = arguments.get("dist")
    if isinstance(dist, int) and dist <= 5:
        applied.append(
            f"dist={dist} km — a tight radius; birding effort clusters at "
            f"hotspots that may sit just outside it"
        )
    return applied


def _region_code_note(region: str) -> str:
    """What an empty result says about the regionCode itself.

    eBird answers an unrecognised region code with an empty list, not an
    error, so a mistyped code is indistinguishable from a quiet region —
    unless the bundled region list can tell them apart."""
    generic = (
        f" Also check the code itself: eBird returns this same empty "
        f"result for a regionCode it does not recognise, so a mistyped "
        f"'{region}' looks identical to a region with no reports. "
        f"Confirm it with find_region(query='{region}')."
    )
    if _LOCID_RE.fullmatch(region):
        return (
            " Also check the location ID: eBird returns this same empty "
            "result for an L-code it does not recognise. Hotspot IDs "
            "come from get_hotspots / get_nearby_hotspots."
        )
    index = regions.load_index()
    if index is None:
        return generic
    known = index.by_code.get(region)
    if known is not None:
        return (
            f" The code is valid: '{region}' is {known.full_name}."
        )
    return (
        f"\n\n⚠️ '{region}' is NOT in eBird's region list, so this empty "
        f"result most likely means the code is wrong, not that the place "
        f"is quiet. Find the right code with find_region(query=<place "
        f"name>)."
    )


def _empty_observation_body(
    tool_name: str,
    arguments: Dict[str, Any],
    default_back: Optional[int] = None,
) -> str:
    """Body text for an empty observation result. Frames absence as
    sampling, not biology — eBird is opt-in, so 'no records' usually means
    'no one looked.' This is the headline civic-AI move for eBird and must
    live in the BODY (descriptions get ignored)."""
    species = arguments.get("speciesCode")
    region = arguments.get("regionCode")
    back = arguments.get("back")
    if isinstance(back, int):
        window = f"the last {back} days"
    elif isinstance(default_back, int):
        window = f"the last {default_back} days (the default window)"
    else:
        window = "the default window"

    filters = _narrowing_filters(arguments)
    filter_note = ""
    if filters:
        joined = "".join(f"\n  - {f}" for f in filters)
        filter_note = (
            f"\n\nNOTE — this query was NARROWED by filters you supplied, "
            f"any of which can produce an empty result on its own:{joined}\n"
            f"Re-run without them before concluding anything about absence."
        )

    if tool_name == "get_historic_observations":
        day = arguments.get("date") or "that day"
        return (
            f"No eBird observations reported in '{region}' on {day}.\n\n"
            f"⚠️ ABSENCE-OF-EVIDENCE: this almost always means nobody "
            f"submitted a checklist there that day, not that no birds were "
            f"present. eBird is opt-in observation logs, not a systematic "
            f"survey, and coverage thins out quickly for older dates. "
            f"get_checklist_stats(regionCode='{region}', date='{day}') "
            f"says how many checklists there were."
            + (_region_code_note(region) if region else "")
            + filter_note
        )

    if tool_name in _SPECIES_SPECIFIC_TOOLS:
        target = f"'{species}'" if species else "this species"
        where = f"in '{region}'" if region else "near the query point"
        return (
            f"No eBird records of {target} {where} during {window}.\n\n"
            f"⚠️ ABSENCE-OF-EVIDENCE: this does NOT mean {target} is absent. "
            f"eBird is opt-in observation logs, not a systematic survey — "
            f"\"no records\" usually means no birders reported a sighting in "
            f"this window, not that no birds were present. Try: expanding "
            f"back, increasing dist (for nearby queries), checking "
            f"get_taxonomy_forms for related subspecies codes, or checking "
            f"get_hotspots for active birding locations nearby."
            + filter_note
        )

    where = f"in '{region}'" if region else "near the query point"
    # eBird answers an unrecognised region code with an empty list, not an
    # error, so a mistyped code is indistinguishable from a quiet region.
    region_note = _region_code_note(region) if region else ""
    return (
        f"No eBird observations reported {where} during {window}.\n\n"
        f"⚠️ ABSENCE-OF-EVIDENCE: this almost always means low or no birding "
        f"effort in this period, not that no birds are present. eBird is "
        f"opt-in observation logs, not a systematic survey. Try expanding "
        f"back, increasing dist, or checking get_hotspots / "
        f"get_nearby_hotspots for active birding locations."
        + region_note
        + filter_note
    )


def _format_hotspots(
    hotspots: List[Dict[str, Any]],
    *,
    arguments: Dict[str, Any],
    nearby: bool,
) -> str:
    if not hotspots:
        if nearby:
            return (
                "No hotspots found near the query point.\n\n"
                "eBird hotspots are observer-curated locations. Try increasing "
                "dist, or query get_nearby_observations directly — there may "
                "be active birding here that isn't yet a designated hotspot."
            )
        region = arguments.get("regionCode")
        where = f"in '{region}'" if region else "in the requested region"
        return (
            f"No hotspots registered {where}.\n\n"
            f"eBird hotspots are observer-curated locations. A region with no "
            f"hotspots may still have active birding — try get_recent_observations "
            f"by region, or get_nearby_hotspots from a known lat/lng inside it."
        )

    query_lat = arguments.get("lat") if nearby else None
    query_lng = arguments.get("lng") if nearby else None

    degenerate = _degenerate_hotspot_body(hotspots)
    if degenerate:
        return degenerate

    if len(hotspots) > _COMPACT_FORMAT_THRESHOLD:
        return _format_hotspots_compact(
            hotspots, query_lat=query_lat, query_lng=query_lng
        )

    blocks: List[str] = []
    for h in hotspots:
        name = h.get("locName") or f"Hotspot {h.get('locId', '?')}"
        coords = (
            f"{h['lat']}, {h['lng']}"
            if h.get("lat") is not None and h.get("lng") is not None
            else "Not available"
        )
        species = (
            h.get("numSpeciesAllTime")
            if h.get("numSpeciesAllTime") is not None
            else h.get("numSpecies", "unknown")
        )

        lines: List[str] = [
            f"Hotspot: {name}",
            f"Location ID: {h.get('locId', '?')}",
            f"Coordinates: {coords}",
            f"Species total (all-time): {species}",
        ]

        if (
            query_lat is not None
            and query_lng is not None
            and h.get("lat") is not None
            and h.get("lng") is not None
        ):
            try:
                km = _haversine_km(
                    float(query_lat),
                    float(query_lng),
                    float(h["lat"]),
                    float(h["lng"]),
                )
                lines.append(f"Distance: {km:.1f} km from query point")
            except (TypeError, ValueError):
                pass

        latest = h.get("latestObsDt")
        if latest:
            days = _days_ago(latest)
            if days is None:
                lines.append(f"Last observation: {_format_date(latest)}")
            elif days <= 0:
                lines.append(f"Last observation: {_format_date(latest)} (today)")
            elif days == 1:
                lines.append(f"Last observation: {_format_date(latest)} (1 day ago)")
            else:
                lines.append(
                    f"Last observation: {_format_date(latest)} ({days} days ago)"
                )
        else:
            lines.append("Last observation: no records (inactive hotspot)")

        blocks.append("\n".join(lines))

    return _join_with_size_cap(blocks, sep="\n\n")


def _degenerate_hotspot_body(hotspots: List[Dict[str, Any]]) -> Optional[str]:
    """Summarise instead of rendering a whole page of empty cells.

    ``get_nearby_hotspots`` falls back to parsing eBird's CSV form when the
    JSON request fails, and ``_parse_hotspot_text`` can only reliably
    recover locId / locName / lat / lng from it. Every row then has no
    species total and no observation date, so the compact table becomes
    hundreds of lines of "unknown | none (inactive)".

    Deliberately does NOT claim which cause it is. From the data alone a
    missing column and a genuinely dormant hotspot are indistinguishable,
    and asserting the wrong one would be its own false finding — the exact
    mistake this is meant to prevent, inverted. It says what is verifiable
    (no activity data is present for any row), says both readings are
    open, and names the call that settles it.

    Only applies above the compact-table threshold. One or two rows with
    empty cells is not a page of them, and the block format's explicit
    "no records (inactive hotspot)" per row reads fine at that size.
    """
    if len(hotspots) <= _COMPACT_FORMAT_THRESHOLD:
        return None
    if any(
        h.get("numSpeciesAllTime") is not None or h.get("latestObsDt")
        for h in hotspots
    ):
        return None

    listed = "\n".join(
        f"- {h.get('locName') or 'unnamed'} ({h.get('locId', '?')})"
        for h in hotspots[:_COMPACT_FORMAT_THRESHOLD]
    )
    more = (
        f"\n… and {len(hotspots) - _COMPACT_FORMAT_THRESHOLD} more "
        f"(all of them in this response's structuredContent)"
        if len(hotspots) > _COMPACT_FORMAT_THRESHOLD
        else ""
    )
    return (
        f"{len(hotspots)} hotspots — IDs and names only.\n\n"
        f"⚠️ NO ACTIVITY DATA: not one of these rows carries a species "
        f"total or an observation date. Two different things look like "
        f"this and this response cannot tell them apart: eBird's hotspot "
        f"endpoint may have fallen back to its CSV form, which omits those "
        f"columns, or these hotspots may genuinely have no recorded "
        f"observations. Do NOT report them as dormant on this evidence. "
        f"Call get_recent_observations with a locId as regionCode to "
        f"settle it.\n\n"
        f"{listed}{more}"
    )


def _format_hotspots_compact(
    hotspots: List[Dict[str, Any]],
    *,
    query_lat: Optional[float],
    query_lng: Optional[float],
) -> str:
    """Pipe-delimited table for large hotspot sets (a whole state can return
    thousands). Same size rationale as _format_observations_compact."""
    has_distance = query_lat is not None and query_lng is not None

    columns = ["Hotspot (locId)", "Lat,Lng", "Species all-time"]
    if has_distance:
        columns.append("Km")
    columns.append("Last obs")

    rows: List[str] = []
    for h in hotspots:
        name = h.get("locName") or f"Hotspot {h.get('locId', '?')}"
        coords = (
            f"{h['lat']},{h['lng']}"
            if h.get("lat") is not None and h.get("lng") is not None
            else "?"
        )
        species = (
            h.get("numSpeciesAllTime")
            if h.get("numSpeciesAllTime") is not None
            else h.get("numSpecies", "unknown")
        )
        cells: List[Any] = [f"{name} ({h.get('locId', '?')})", coords, species]
        if has_distance:
            km = "?"
            if h.get("lat") is not None and h.get("lng") is not None:
                try:
                    km = "{:.1f}".format(
                        _haversine_km(
                            float(query_lat),
                            float(query_lng),
                            float(h["lat"]),
                            float(h["lng"]),
                        )
                    )
                except (TypeError, ValueError):
                    pass
            cells.append(km)
        latest = h.get("latestObsDt")
        if latest:
            days = _days_ago(latest)
            last = _format_date(latest)
            if days is not None and days > 0:
                last += f" ({days}d ago)"
        else:
            last = "none (inactive)"
        cells.append(last)

        rows.append(" | ".join(_table_cell(c) for c in cells))

    header = [
        f"{len(hotspots)} hotspots — compact table, one per line. Species "
        f"totals are all-time counts and are NOT comparable across hotspots "
        f"(eBird does not return per-hotspot checklist counts); use the "
        f"last-observation date to gauge activity.",
        "",
        " | ".join(columns),
    ]
    return "\n".join(header) + "\n" + _join_with_size_cap(rows, sep="\n")


def _format_taxonomy(taxonomy: List[Dict[str, Any]], limit: int = 20) -> str:
    if not taxonomy:
        return "No taxonomy data found."

    shown = taxonomy[:limit]
    lines: List[str] = []
    for entry in shown:
        lines.append(
            f"Common Name: {entry.get('comName', '?')}\n"
            f"Scientific Name: {entry.get('sciName', '?')}\n"
            f"Species Code: {entry.get('speciesCode', '?')}\n"
            f"Order: {entry.get('order', '?')}\n"
            f"Family: {entry.get('familyComName', '?')} ({entry.get('familySciName', '?')})"
        )
    out = "\n\n".join(lines)
    if len(taxonomy) > limit:
        out += (
            f"\n\n[Showing {limit} of {len(taxonomy)} entries, in taxonomic "
            f"order. To find a particular bird, call get_taxonomy with "
            f"query=<name or code> instead of reading this list.]"
        )
    return out


def _format_taxonomy_search(
    matches: List[Dict[str, Any]], query: str, *, locale: str = "en"
) -> str:
    """Text for a `query` search: one line per match, best match first."""
    if not matches:
        out = (
            f"No eBird taxonomy entries match {query!r}. This is a search "
            f"miss, not evidence the bird is unknown to eBird: every word "
            f"of the query must appear in the name. Try one distinctive "
            f"word (query='cardinal'), the scientific name, or the eBird "
            f"spelling of the common name."
        )
        if locale == "en":
            suggestions = suggest_taxon_names(query)
            if suggestions:
                out += "\n\nDid you mean: " + "; ".join(suggestions) + "?"
        return out

    total = len(matches)
    shown = matches[:_TAXONOMY_SEARCH_TEXT_LIMIT]
    noun = "entry matches" if total == 1 else "entries match"
    lines = [
        f"{total} eBird taxonomy {noun} {query!r}, best match first. "
        f"Pass the speciesCode (first column) to the species tools.",
        "",
        "speciesCode | common name | scientific name | category | banding code",
    ]
    for entry in shown:
        banding = ", ".join(
            c for c in (entry.get("bandingCodes") or []) if isinstance(c, str)
        )
        lines.append(
            " | ".join(
                str(entry.get(field) or "?")
                for field in ("speciesCode", "comName", "sciName", "category")
            )
            + f" | {banding or '-'}"
        )
    if total > len(shown):
        lines.append(
            f"\n[Showing {len(shown)} of {total} matches — add a word to "
            f"the query to narrow it. structuredContent has the rest.]"
        )
    return "\n".join(lines)


def _format_regions(matches: Any, arguments: Dict[str, Any]) -> str:
    """Text for find_region: one line per region, best match first."""
    query = arguments.get("query")
    parent = arguments.get("parent")
    region_type = arguments.get("type")
    if not isinstance(matches, list):
        matches = []
    scope = ""
    if parent:
        scope += f" inside {parent}"
    if region_type:
        scope += f" of type {region_type}"

    if not matches:
        if not query:
            return (
                f"No eBird regions{scope}. A county-level code has no "
                f"regions inside it, and some countries have no "
                f"subnational2 level."
            )
        if _LOCID_RE.fullmatch(query.upper()):
            return (
                f"{query!r} looks like a hotspot location ID, not a region "
                f"code. Hotspots are not in the region list: find them with "
                f"get_hotspots or get_nearby_hotspots. An L-code can be "
                f"passed as regionCode as it is."
            )
        out = (
            f"No eBird regions{scope} match {query!r}. eBird regions are "
            f"countries, states / provinces and counties: a city, park or "
            f"lake is not one, so search for the county or state it is in, "
            f"or use get_nearby_hotspots with coordinates."
        )
        if _REGION_RE.fullmatch(query.upper()) and "-" in query:
            out = (
                f"{query.upper()!r} is not an eBird region code. Do not "
                f"pass it as regionCode: eBird would return an empty "
                f"result, not an error."
            )
        index = regions.load_index()
        if index is not None:
            suggestions = regions.suggest_region_names(
                index, query, parent, region_type
            )
            if suggestions:
                out += "\n\nDid you mean: " + "; ".join(
                    f"{r.full_name} ({r.code})" for r in suggestions
                ) + "?"
        return out

    total = len(matches)
    cap = arguments.get("maxResults", _REGION_SEARCH_DEFAULT_ROWS)
    shown = matches[:min(cap, _REGION_SEARCH_TEXT_LIMIT)]
    if query:
        noun = "region matches" if total == 1 else "regions match"
        head = (
            f"{total:,} eBird {noun} {query!r}{scope}, best match first."
        )
    else:
        noun = "region" if total == 1 else "regions"
        head = f"{total:,} eBird {noun}{scope}, by name."
    lines = [
        head + " Pass the code (first column) as regionCode.",
        "",
        "code | name | type | inside",
    ]
    for row in shown:
        full = str(row.get("fullName") or "")
        name = str(row.get("name") or "?")
        inside = full[len(name):].lstrip(", ") if full.startswith(name) else ""
        lines.append(
            f"{row.get('code') or '?'} | {name} | "
            f"{row.get('type') or '?'} | {inside or '-'}"
        )
    if total > len(shown):
        lines.append(
            f"\n[Showing {len(shown)} of {total:,} — narrow with a longer "
            f"query, `parent` or `type`. structuredContent has the first "
            f"{min(cap, total):,}.]"
        )
    return "\n".join(lines)


def _species_list_place(region: str) -> str:
    """'US-AK-020 (Anchorage Municipality, Alaska, United States)' when
    the region list knows the code, else the bare code."""
    index = regions.load_index()
    known = index.by_code.get(region) if index is not None else None
    return f"{region} ({known.full_name})" if known is not None else region


_SPECIES_LIST_NOTE = (
    "This is eBird's all-time list for the region. It includes introduced "
    "and escaped birds and one-off vagrants, so a bird being listed does "
    "not mean it is regular there, and it says nothing about when or how "
    "often a bird was seen: use the observation tools for recent records."
)


def _format_species_list(entries: Any, arguments: Dict[str, Any]) -> str:
    """Text for get_species_list: the whole list grouped by family, or a
    table of `query` matches."""
    region = str(arguments.get("regionCode") or "?")
    query = arguments.get("query")
    region_total = getattr(entries, "region_total", None)
    named = getattr(entries, "named", True)
    if not isinstance(entries, list):
        entries = []
    if region_total is None:
        region_total = len(entries)
    place = _species_list_place(region)

    if region_total == 0:
        return (
            f"eBird lists no birds for '{region}'."
            + _region_code_note(region)
        )

    if not entries:
        out = (
            f"None of the {region_total:,} taxa eBird lists for {place} "
            f"match {query!r}."
        )
        known = taxonomy_matches(query) if named else None
        if known:
            out += (
                " eBird does know the name (" + "; ".join(known) + "), so "
                "this means no eBird record of it in this region — "
                "which is absence of a record, not proof the bird never "
                "occurs there."
            )
        elif known is not None:
            out += (
                " The text matches nothing in eBird's taxonomy either, so "
                "check the spelling before reading this as an absence: "
                "get_taxonomy(query=<name>) finds eBird's spelling."
            )
            suggestions = suggest_taxon_names(query)
            if suggestions:
                out += "\n\nDid you mean: " + "; ".join(suggestions) + "?"
        else:
            out += (
                " Bird names are not available in this deployment, so "
                "only a speciesCode can match."
            )
        return out

    total = len(entries)
    counts = _category_counts(entries)
    species = counts.get("species", 0)
    other = ", ".join(
        f"{v:,} {k}" for k, v in sorted(counts.items()) if k != "species"
    )
    if not named:
        tally = (
            "names are not available in this deployment, so resolve a "
            "code with get_taxonomy(query=<code>)"
        )
    elif other:
        tally = (
            f"{species:,} species, plus {other} that do not count toward "
            f"a species total"
        )
    else:
        tally = f"{species:,} species"

    if query:
        verb = "matches" if total == 1 else "match"
        lines = [
            f"{total:,} of the {region_total:,} taxa eBird lists for "
            f"{place} {verb} {query!r}, best match first: {tally}. "
            + _SPECIES_LIST_NOTE,
            "",
            "speciesCode | common name | scientific name | category",
        ]
        rows = [
            " | ".join(
                str(entry.get(field) or "?")
                for field in ("speciesCode", "comName", "sciName", "category")
            )
            for entry in entries
        ]
        return "\n".join(lines) + "\n" + _join_with_size_cap(rows, sep="\n")

    # The whole list, one line per family: a country runs to about 2,000
    # taxa, and a line each would be mostly repeated family names.
    families: Dict[str, List[str]] = {}
    for entry in entries:
        family = entry.get("familyComName") or "Family not known"
        name = entry.get("comName")
        code = entry.get("speciesCode") or "?"
        families.setdefault(family, []).append(
            f"{name} ({code})" if name else str(code)
        )
    head = (
        f"eBird lists {total:,} taxa for {place}: {tally}. "
        f"{_SPECIES_LIST_NOTE}\n\n"
        f"Taxonomic order, by family, as common name (speciesCode). To "
        f"check for one bird, pass `query` instead of reading the list."
    )
    blocks = [
        f"{family} ({len(names)}): " + "; ".join(names)
        for family, names in families.items()
    ]
    return head + "\n\n" + _join_with_size_cap(blocks, sep="\n")


def _format_checklist_stats(rows: Any, arguments: Dict[str, Any]) -> str:
    """Text for get_checklist_stats: the day's effort, and how to read it."""
    region = str(arguments.get("regionCode") or "?")
    day = str(arguments.get("date") or "?")
    row = rows[0] if isinstance(rows, list) and rows else {}
    place = _species_list_place(region)
    checklists = row.get("numChecklists")
    contributors = row.get("numContributors")
    species = row.get("numSpecies")

    if checklists is None:
        return (
            f"eBird returned no checklist count for {place} on {day}. "
            f"Treat the day's birding effort as unknown, not as zero."
        )
    if checklists == 0:
        return (
            f"eBird has no checklists for {place} on {day}: nobody "
            f"reported birds there that day, so an empty observation "
            f"result for it says nothing about which birds were present. "
            f"eBird gives the same zeros for a day before its records for "
            f"the area begin."
            + _region_code_note(region)
        )

    def count(value: Any, one: str, many: str) -> str:
        if value is None:
            return f"an unreported number of {many}"
        return f"{value:,} {one if value == 1 else many}"

    return (
        f"On {day} eBird has {count(checklists, 'checklist', 'checklists')} "
        f"from {count(contributors, 'observer', 'observers')} in {place}, "
        f"reporting {count(species, 'species', 'species')}.\n\n"
        f"This is the birding effort behind any observation result for "
        f"that region and day. A bird missing from a day with a handful "
        f"of checklists was probably not looked for; the more checklists, "
        f"the more a missing bird means. The species figure is eBird's "
        f"own tally and can differ from the row count of "
        f"get_historic_observations for the same day."
    )


def _format_taxonomy_forms(forms: Any) -> str:
    if not isinstance(forms, list) or not forms:
        return (
            "No additional taxonomic forms recognized. Only the base species "
            "code is in eBird's taxonomy."
        )
    return "Recognized form codes (use any of these as speciesCode):\n" + "\n".join(
        f"- {c}" for c in forms
    )


def _format_date(value: Any) -> str:
    """Normalize eBird date strings to ISO 8601.

    eBird returns dates like ``2024-05-11 14:23`` (space separator), epoch-ms
    on some fields, or plain ``2024-05-11``. Midnight-aligned values render as
    date-only; everything else renders as ``YYYY-MM-DDTHH:MM`` so real
    observation timestamps don't get silently rounded.
    """
    if value is None or value == "":
        return "Unknown"

    if isinstance(value, (int, float)):
        try:
            parsed = dt.datetime.fromtimestamp(value / 1000.0, dt.timezone.utc).replace(
                tzinfo=None
            )
            return _render_datetime(parsed)
        except (OverflowError, OSError, ValueError):
            return str(value)

    if not isinstance(value, str):
        return str(value)

    parsed = _parse_ebird_datetime(value)
    if parsed is None:
        return value
    return _render_datetime(parsed)


def _render_datetime(parsed: dt.datetime) -> str:
    if parsed.hour == 0 and parsed.minute == 0 and parsed.second == 0:
        return parsed.strftime("%Y-%m-%d")
    return parsed.strftime("%Y-%m-%dT%H:%M")
