# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A hosted Model Context Protocol (MCP) server for the eBird v2 API. Runs as a single AWS Lambda fronted by API Gateway + WAFv2; can also run locally over HTTP for development. Uses a plugin architecture (one fork = one MCP server, enforced by `core/validators.py::validate_plugin_count`).

## Common commands

```powershell
# Local dev (Windows)
copy config-example.yaml config.yaml          # then edit api_key
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
python scripts/local_server.py                # http://localhost:8000/mcp
python scripts/local_server.py --port 8931    # or EBIRD_MCP_PORT; 8000 is often taken

# Smoke test the running server (requires jq + Git Bash on Windows)
bash ./scripts/test_streamable_http.sh        # defaults to localhost:8000
bash ./scripts/test_streamable_http.sh https://your-endpoint/mcp

python scripts/stdio_server.py                # the same server over stdio

# Deploy — COMMIT FIRST: deploy.sh refuses a dirty tree (--allow-dirty
# overrides) and installs the versions in uv.lock
bash ./scripts/setup-backend.sh               # one-time per AWS account
bash ./scripts/deploy.sh --environment staging
bash ./scripts/deploy.sh --environment prod

# Verify a deployed endpoint (staging or prod)
python scripts/smoke_prod.py                  # defaults to prod
python scripts/smoke_prod.py https://<staging-host>/staging/mcp
```

Tests: `python -m unittest discover tests` — plain unittest, no network (upstream calls are stubbed). Also runnable under pytest (`python -m pytest tests`), which additionally applies the `tests/conftest.py` global-state fixture to every test **and is the only runner that collects the function-style tests in `test_core_dependency.py`** — unittest skips them silently. CI (`.github/workflows/tests.yml`) runs ruff and pytest on Python 3.14 for every push to main and every PR. The protocol and transport tests (JSON-RPC dispatch, era negotiation, local/prod transport parity) live in the `opencontext-core` package, not here.

- `test_civic_ai_patterns.py` — caveat precedence and text formatting.
- `test_input_validation.py` — path-traversal rejection (`regionCode`/`speciesCode` flow into upstream URL paths) and numeric clamps.
- `test_caller_error_logging.py` — WARNING-without-traceback for caller mistakes; an AST sweep keeps numeric coercion of caller args inside `_clamp_int`/`_coerce_float`.
- `test_structured_output.py` — validates REAL tool output against the declared schemas with `jsonschema`, on every awkward branch (zero rows, null `howMany`, cap hit, sparse rows, unparseable dates, clipped text).
- `test_upstream_failures.py` — timeouts are never retried, exhausted retries surface a readable error (no tenacity `RetryError` repr), and the `get_nearby_hotspots` CSV fallback fires only on a JSON decode failure.
- `test_core_dependency.py` — the `opencontext-core` seam: not vendored, importable, discovers this repo's plugins, installed version matches the pin, pin identical in both files.
- `test_region_lookup.py` — `find_region` ranking, the committed region list's shape, and the region-code note on empty observation results.
- `test_species_list.py` — `get_species_list`: names joined from the bundle, the `query` filter, the three different empty results, and the no-bundle path.
- `test_tool_metadata.py`, `test_domain_correctness.py`, `test_config_invariants.py` — title/schema maps, false-zero/grain checks, and the timeout ladder.

Lint: `python -m ruff check .` — must be clean. Do NOT run `ruff format`; this repo is hand-wrapped at ~79 cols and a format pass produces a thousand-line diff. `jsonschema` is a dev-only dependency (`pyproject.toml` `[project.optional-dependencies].dev`) and is never imported by the Lambda.

The deploy script handles packaging: it refuses a dirty working tree, builds `.deploy/` from `uv.lock` (`uv export --locked` then `uv pip install --no-deps --python-platform x86_64-manylinux2014 --python-version 3.14`; `uv` on PATH or as `python -m uv`), writes `BUILD_INFO.json` (commit, dirty, locked) into the package, zips to `lambda-deployment.zip`, and copies that plus `config.yaml` into `terraform/aws/` where Terraform reads them. Without uv it falls back to pip and `requirements.txt`, which is NOT locked and says so.

## Architecture

Request flow:

```
Client -> POST /mcp (JSON-RPC 2.0)
  -> [AWS only] WAFv2 + API Gateway REST (stage throttle)
  -> server.adapters.aws_lambda.lambda_handler           (Lambda)
     or scripts/local_server.py aiohttp app               (local HTTP)
     or scripts/stdio_server.py, one stdin line per POST  (local stdio)
     -> server.http_handler.UniversalHTTPHandler         (cloud-agnostic)
        -> core.mcp_server.MCPServer                     (JSON-RPC dispatcher)
           -> core.plugin_manager.PluginManager
              -> plugins.<name>.plugin.<Class>           (one enabled at a time)
                 -> plugins.<name>.<api_client> -> upstream API
```

Key design points future Claude should know before editing:

- **The MCP server core is a dependency, not code in this repo.** `core/` and `server/` come from the [`opencontext-core`](https://github.com/codeforanchorage/opencontext-core) package, pinned to a tag in `requirements.txt` and `pyproject.toml` (keep the two in step; `tests/test_core_dependency.py` checks). References to `core/...` and `server/...` files below describe that package. To change protocol or transport behaviour, change it there, tag a release, and move the pin here; do not re-create `core/` or `server/` in this repo. The error scrubbing, body cap and header handling that originated here are in the package since v1.3.0; the body cap is this deployment's `server_max_body_bytes` in `config.yaml`.
- **Hand-rolled JSON-RPC, no MCP SDK — and dual-era.** `core/mcp_server.py` picks an era per request (`MCPServer.request_era`): an `initialize` request, or a body with no modern `_meta`, is *legacy* (2024-11-05 through 2025-11-25, `LEGACY_PROTOCOL_VERSIONS`) and gets `initialize`, `tools/list`, `tools/call`, `ping` and `notifications/initialized` on a session exactly as before — `_handle_initialize` echoes the requested version if it is a legacy one, otherwise answers with the newest legacy one, and never echoes a modern version. A request whose `params._meta` carries `io.modelcontextprotocol/protocolVersion` (or that arrives under a modern `MCP-Protocol-Version` header) is *modern* (2026-07-28, `MODERN_PROTOCOL_VERSIONS`) and is served statelessly: `server/discover` replaces `initialize`; `tools/list` adds `ttlMs`/`cacheScope`; every result carries `resultType: "complete"` and `_meta` serverInfo (read from config `server_name`); missing `_meta` fields are -32602/HTTP 400, a version not served in this era (including our own legacy ones) is -32022/400, unknown methods (`ping` included) are -32601/HTTP **404**; and the Streamable HTTP mirror headers (`MCP-Protocol-Version`, `Mcp-Method`, `Mcp-Name` on `tools/call`, base64 sentinel decoded) must match the body or it is -32020/400. Add a new revision to the right tuple (newest first) — but first check its transport MUSTs against `server/http_handler.py`. JSON-RPC batch arrays get 400/-32600 (batching was removed in 2025-06-18 and was never supported here); notifications get 202 with an empty body in both eras. Requests with an Origin header not in `ALLOWED_ORIGINS` get 403; an `MCP-Protocol-Version` header in neither tuple gets 400/-32022 listing both (absent is fine).
- **Stateless.** `Mcp-Session-Id` is minted on `initialize` and echoed for log correlation only — clients may also skip `initialize` entirely and call `tools/*` directly with no session header, as newer spec revisions allow. No per-session storage; horizontally scalable.
- **Server instructions come from the plugin.** `initialize` includes an `instructions` field (LLM-facing usage guide) sourced from `MCPPlugin.get_instructions()` — an optional override, default `None`. The eBird implementation lives in `plugins/ebird/plugin.py`; keep it consistent with the workflow/caveat text in the tool descriptions.
- **Plugin discovery.** `PluginManager.discover_plugins()` walks `plugins/` (and optional `custom_plugins/`) looking for any subdir with `plugin.py` exporting a class that inherits from `MCPPlugin`. Tools are namespaced `<plugin>__<tool>` automatically — never include the prefix in `ToolDefinition.name`.
- **One enabled plugin per deployment, enforced at load time.** Toggle `enabled: true` on exactly one plugin in `config.yaml` — `validate_plugin_count` raises `ConfigurationError` otherwise.
- **Config is baked into the Lambda env var.** `terraform/aws/main.tf` reads `config.yaml` at plan time, `jsonencode`s it, and injects it as `OPENCONTEXT_CONFIG`. `server/http_handler.py::_load_config` reads that env var first, falling back to `config.yaml` for local dev. To rotate the eBird API key, edit `config.yaml` and redeploy.
- **Two AWS sizing values are read from `config.yaml` in preference to `terraform/aws/*.tfvars`** — `lambda_memory` and `lambda_timeout` (see the `locals` block in `terraform/aws/main.tf`). Editing them in the tfvars alone silently does nothing. `lambda_name` uses the opposite precedence, so check `main.tf` per variable rather than assuming. `tests/test_config_invariants.py` pins the two files against drift.
- **`terraform/aws/config.yaml` is a BUILD ARTIFACT, not a source file.** `scripts/deploy.sh` (Step 3) copies the repo-root `config.yaml` over it during packaging, and it is gitignored. Two consequences: edits made directly to it vanish on the next deploy, and a bare `terraform plan` run inside `terraform/aws/` (without the packaging steps) reads the STALE copy — so a config change shows up as nothing but a code-hash diff, and a "timeout fix" can appear to apply while changing nothing. Diff the two files before trusting such a plan, or go through `./scripts/deploy.sh` which repackages first.
- **Timeout ladder** — each layer must sit under the one above it, and `tests/test_config_invariants.py` fails if one drifts:

  | Layer | Value | Why |
  |---|---|---|
  | API Gateway integration | 29s | hard REST limit, not adjustable |
  | Lambda (`aws.lambda_timeout`) | 28s | self-terminates before the gateway gives up, so the timeout lands in Lambda's own metrics and the reserved-concurrency slot frees at once |
  | Plugin HTTP (`plugins.ebird.timeout`) | 20s | a hung eBird call returns a readable tool error instead of the Lambda being killed mid-flight (opaque 502) |

  The `lambda-duration-near-timeout` alarm derives its threshold as 80% of `lambda_timeout`, so aligning the ladder is what makes it fire (~22.4s) *before* the gateway starts returning 504s.
- **The plugin lives as long as its warm container** (opencontext-core 1.5.0+). The Lambda adapter runs every invocation on one event loop and keeps the plugin manager, so `EBirdPlugin.initialize()` runs once per container and the eBird client's connection pool is reused: a second eBird call in a warm container skips the TLS handshake. Consequences: anything stored on the plugin or client instance now persists across requests (keep per-request state out of `self`); a pooled connection can be stale after the container was frozen, which is what the single `_RETRY` on fast transport errors covers; and if an invocation fails outside the handler's own error handling the server is discarded and rebuilt. `server_reuse_across_invocations: false` in `config.yaml` restores the old rebuild-per-request behaviour. `tests/test_lambda_reuse.py` pins the reuse. Core also caps logged JSON-RPC values at 8 KB (`logging.max_value_bytes`): a large tool result is logged as a digest, with `jsonrpc_params.name` and `clientInfo` kept, which the saved queries in `usage_metrics.tf` rely on.
- **Adapter responsibilities split.** `aws_lambda.py` handles event shape (API GW v1, v2, Function URL), base64 bodies, the 64 KB body cap, and OPTIONS preflight. Everything below it (CORS allowlist, JSON-RPC, plugin dispatch) is cloud-agnostic and lives in `server/http_handler.py` and `core/`.
- **Hardening in the eBird plugin.** `plugins/ebird/plugin.py::_clamp_and_validate` enforces regex-validated `regionCode`/`speciesCode`/`locale` (path-injection defense), clamps numeric args (`back`, `maxResults`, `dist`, `lat`/`lng`) silently into accepted ranges, and rejects unknown `cat` values (one category or a comma list; `intergrade` is a real category). `speciesCode` allows a hyphen between alphanumeric runs because eBird has one such code (`bird-o1`). An explicit JSON `null` is dropped up front and treated as "omitted", so it cannot slip past a clamp or a default. Retries (`_RETRY`) are limited to two attempts on fast transport failures only (connection reset, DNS) — 4xx/5xx flow straight through, and **timeouts are never retried**: one attempt can spend the whole 20s plugin budget, so a second cannot fit under the 28s Lambda timeout. `reraise=True` keeps tenacity's `RetryError` repr out of tool errors; `tests/test_upstream_failures.py` pins all of it. An upstream 4xx/5xx becomes a tool error through `_http_error_message`, which quotes eBird's own `errors[].title` and says whose problem the status is (unknown species -> `get_taxonomy(query=…)`, 429 -> wait, 401/403 -> this server's key). **eBird answers an unrecognised `regionCode` with 200 and an empty list**, not an error, so the empty-result body says a mistyped code looks the same as a quiet region. The httpx client inside `EBirdClient` is built on first use, so a bundle-served taxonomy call never builds one.
- **Bundled taxonomy.** `scripts/refresh_taxonomy.py` fetches the full eBird taxonomy (every `cat`) once at deploy time and writes it to `plugins/ebird/data/taxonomy.json` (gitignored). `ebird_client.py::get_taxonomy` serves the common case (`locale=en`) from that bundle via a module-level lazy cache, filtering by `cat` in-process. The `query` argument (name / scientific name / code search, `ebird_client.py::search_taxonomy`) also runs in-process and is how a caller actually finds a bird: unsearched, the tool returns taxonomic order and most species sit past both the 20-entry text and the 5000-row structured cap. With `query` and no `cat`, every category is searched. Non-English locales fall through to the live API (the tool no longer offers `fmt`; the CSV path never worked). The bundle is the single biggest eBird-quota saver — taxonomy lookups would otherwise be a per-conversation drain against the 1000/day cap. If the file is missing the plugin transparently falls back to live calls, so a refresh failure during deploy is non-fatal.
- **Bundled region list.** `find_region` turns a place name into a region code (or checks one) from `plugins/ebird/data/regions.json`: every country, subnational1 and subnational2 code as `[code, name]` pairs, about 21,000 regions. Unlike the taxonomy bundle it IS committed and is NOT refreshed at deploy: eBird has no whole-world form of the subnational lists, so `scripts/refresh_regions.py` makes about 500 sequential calls (a parallel burst gets HTTP 429), half the key's daily allowance. Run it by hand when eBird changes regions and commit the result. Type and parent are derived from the code, and the search (`plugins/ebird/regions.py`) runs in-process with no eBird call. The same index lets the empty-observation body say whether a `regionCode` is real: a code not in the list gets an explicit "NOT in eBird's region list" warning, since eBird itself returns 200 and `[]` for it. Hotspot L-codes are not regions and are never judged by the list. `tests/test_region_lookup.py` pins the ranking, the file's shape and the wiring.
- **Species list.** `get_species_list` is eBird's `/product/spplist/{regionCode}`: every taxon ever recorded in a region. eBird returns bare speciesCodes (one call, about 2,000 codes for the largest country); the names, category and family come from the bundled taxonomy, so no second call is made and a code the bundle does not know keeps its row with null names. The list is NOT species only, whatever eBird's reference says: live responses include `hybrid` and `form` entries (US: 1,428 species + 371 hybrids), so the text leads with the species count, `summary.categories` carries the split and a `NON_SPECIES_TAXA` caveat fires. `query` filters in-process with the taxonomy search. The client returns a `SpeciesList` (a list that also carries `region_total` and `named`) because three empty results must read differently: nothing listed for the region (bad code or no data, judged by the region list), a bird eBird knows but has no record of there, and text that matches no bird at all (typo). The endpoint also accepts `world` (11,751 codes); `_REGION_RE` does not, and the 5,000-row cap is applied anyway.
- **Error responses are scrubbed — but only genuine faults.** `core/mcp_server.py::handle_request` classifies every exception through the `_CALLER_ERRORS` mapping. A genuine fault mints a UUID `error_id`, logs the full exception to CloudWatch under that ID, and returns only `{"code": -32603, "message": "Internal error", "data": "Error ID: ..."}`; do not regress that by surfacing `str(e)`. A *caller* error is the opposite: it gets its own JSON-RPC code, an actionable `data` payload (there is nothing sensitive in "you named a tool that does not exist"), a WARNING-level log and no traceback. Add the next caller-error code as a row in that mapping, not another nested conditional.
  - `UnknownToolError` → -32602 `Unknown tool: <name>`, with the available-tool list in `data`.
  - `InvalidToolParamsError` → -32602 `Invalid params`, for a missing `name` or non-object `arguments`. This is checked *before* dispatch, so a plugin can never be handed a shape it cannot process.
  - `ToolInputError` (raised in the plugin) → a tool error with a readable message, logged at WARNING. **Never infer caller-ness from `ValueError`** — `json.JSONDecodeError` subclasses it, so a malformed upstream payload would be misfiled and lose its traceback.
- **Tool metadata.** Every tool carries a top-level `title` (from `TOOL_TITLES`) and an `outputSchema` (from `TOOL_OUTPUT_SCHEMAS`), both emitted by `PluginManager.get_all_tools`. Both maps are pinned in *both* directions by `tests/test_tool_metadata.py`, so adding or removing a tool without updating them fails. `idempotentHint` is deliberately absent — the schema says it is meaningful only when `readOnlyHint == false`, and every tool here is read-only.
- **Structured output.** All twelve tools return `structuredContent` alongside the human-readable text, in a shared `query` / `summary` / `rows` / `caveats` envelope declared in `plugins/ebird/schemas.py`. Things to know before editing:
  - **A declared `outputSchema` is binding** — the spec says servers MUST conform and clients SHOULD validate. Never declare a constraint real data can violate; there is no `maximum` anywhere and no `required` on a field eBird can omit, and a test sweeps for both.
  - **`_build_structured` derives from the RAW upstream `data`, in `execute_tool`** — deliberately not from inside the text formatters, which short-circuit on empty results. A builder behind those early returns is exactly how a server advertises a schema and then returns nothing on the zero-result path. Keep it that way.
  - **Caveats come from ONE list.** `_build_caveats` returns coded objects; `_finalize_response` renders their `message` into the text and `_build_structured` emits `{code, message}`. Codes are stable API — reword a message freely, never a code. `_in_body=True` marks a caveat the body already renders (the absence-of-evidence framing) so it is not printed twice.
  - **`total_count` is null only when genuinely unknown** (the result hit the `maxResults` cap). 0 means "known, and none". Conflating them makes a complete answer look unmeasured.
  - **`howMany` null means PRESENT, COUNT NOT REPORTED**, not zero — eBird's "X". The most misreadable field in this API; it carries a schema note, a `COUNT_NOT_REPORTED` caveat and a `summary.counts_not_reported` tally.
  - **`obsValid` and `obsReviewed` are read together**, as four states: valid + unreviewed is the ordinary accepted record (never label it as suspect), valid + reviewed is reviewer-confirmed, NOT valid + unreviewed is provisional (flagged, awaiting review — the one that may be a misidentification; the notable tools return these), not valid + reviewed is rejected. eBird's API reference does not define the fields; this reading comes from live responses.
  - **Observer names never enter `structuredContent`.** `detail=full` rows gain region names/codes, `obsId`, `presenceNoted`, `hasRichMedia` and `hasComments` (present only when eBird sent them); `userDisplayName`/`firstName`/`lastName` are dropped, and the text shows a name only when `include_observer_name` is set.
  - **Rows ship complete**, even when the text is compacted or clipped at the byte backstop. The exceptions are `get_taxonomy` and `get_hotspots` — the two tools no caller argument bounds — both capped at `_MAX_STRUCTURED_ROWS` (5000) because Lambda's response payload limit is a hard 6 MB. Measured: `cat=species` is 3.60 MB and all categories 6.00 MB; `get_hotspots` on US-NY is 1.90 MB and on US-CA 4.30 MB. Both report the true `total_count`, `truncated: true` and a `ROWS_TRUNCATED` caveat. **If you add a tool whose result set no argument bounds, it needs this cap too** — the observation tools do not, because `maxResults` already holds them at 1000.
- **Response-size controls apply to the TEXT only.** `maxResults` is capped at 1000 (`_MAX_RESULTS_CEILING` — deliberately below eBird's own 10000). Observation/hotspot results above 20 records (`_COMPACT_FORMAT_THRESHOLD`) render as a compact pipe-delimited table; small results keep the blocks. A 200 KB byte ceiling (`_MAX_BODY_BYTES`, via `_join_with_size_cap`) backstops the formatted body, truncating at a record boundary with an explicit notice and a `RESPONSE_SIZE_CEILING` caveat — never silently. `structuredContent` is unaffected by all of it.

## Files that matter

- `core/mcp_server.py` — JSON-RPC dispatcher; bump `protocolVersion` here.
- `core/plugin_manager.py` — discovery + tool registration; tool prefixing happens here.
- `core/validators.py` — one-plugin rule; config loading.
- `server/http_handler.py` — `ALLOWED_ORIGINS` CORS allowlist; config env-var loader.
- `server/adapters/aws_lambda.py` — Lambda entry point; body size cap; per-invocation cleanup.
- `plugins/ebird/plugin.py` — tool catalog (`get_tools`) + dispatch (`execute_tool`); hardening helpers; caveat builder and structured-output builder.
- `plugins/ebird/schemas.py` — the declared `outputSchema`s and the stable caveat codes. Codes are API; messages are not.
- `core/interfaces.py` — `ToolDefinition` (`title`, `output_schema`), `ToolResult` (`structured_content`), and the caller-error exception types.
- `plugins/ebird/ebird_client.py` — thin httpx wrapper over eBird v2. `detail=full` is a QUERY parameter and exists only on the two notable endpoints (`/recent/notable`, `/geo/recent/notable`); there is no `/detailed` path (appended to `/recent` it is read as a speciesCode and 400s), and `includeProvisional` exists on every observation endpoint EXCEPT the notable ones, defaulting to false. `tests/test_detail_level.py` pins the requests. Watch the endpoint paths: eBird is inconsistent — taxonomy lives under `/ref/taxonomy/ebird` but taxonomic *forms* live under `/ref/taxon/forms/{speciesCode}` (`taxon`, not `taxonomy`). The wrong path 404s for every species; don't "correct" `taxon` back to `taxonomy`. Also: `get_taxonomy` serves from `plugins/ebird/data/taxonomy.json` (the deploy-time bundle) when feasible; see the bundled-taxonomy bullet above.
- `scripts/smoke_prod.py` — capability-level smoke test against a deployed endpoint; takes a base URL so it runs against staging too. Asserts invariants, never volatile eBird data. Budget ~20 requests against prod's 50-per-5-min WAF rule.
- `plugins/ebird/regions.py` — the region index and search behind `find_region`; `scripts/refresh_regions.py` rebuilds its committed data file by hand (about 500 eBird calls).
- `scripts/refresh_taxonomy.py` — fetches the full eBird taxonomy and writes the bundle. Run automatically by `scripts/deploy.sh` (Step 1.5). Can also be run manually for local dev: `python scripts/refresh_taxonomy.py`.
- `terraform/aws/main.tf` — Lambda + IAM; reads `config.yaml` at plan time.
- `terraform/aws/{api_gateway,waf,cloudwatch_alarms,access_logs}.tf` — the rest of the stack.
- `terraform/aws/{staging,prod}.tfvars` — per-env rate limits and concurrency. `api_quota_limit` is NOT enforced: a usage plan applies only to requests with an API key and the endpoint is keyless, so the stage throttle (`api_rate_limit`), the WAF per-IP rule and reserved concurrency are the real limits.
- `scripts/local_server.py` — thin aiohttp adapter onto `UniversalHTTPHandler`, the mirror of `server/adapters/aws_lambda.py`. Local dev therefore exercises the same Origin allowlist, `MCP-Protocol-Version` check, path/method validation and CORS that prod runs. Port via `--port` / `EBIRD_MCP_PORT` (default 8000). Config: `OPENCONTEXT_CONFIG` if set (JSON or a YAML path, as in prod), else `EBIRD_MCP_CONFIG_FILE`, else the repo-root `config.yaml` — the script hands its choice to the handler through `OPENCONTEXT_CONFIG` and `chdir`s to the repo root (plugin discovery is CWD-relative), so it runs from any directory; `tests/test_local_server_config.py` pins that the override reaches the request handler, not just the log level.
- `scripts/stdio_server.py` — the server over stdio, for clients that launch it as a subprocess. The third thin adapter onto `UniversalHTTPHandler` (each stdin line is the body of a POST to the MCP route; the response body is one stdout line), so nothing protocol-level lives in it. `sys.stdout` is pointed at stderr for the life of the process — stdout is protocol only — and a notification is never answered. `tests/test_stdio_server.py` drives it as a real subprocess. It replaced `stdio_bridge.py` (a stdin-to-HTTP forwarder).
- `scripts/_local_config.py` — the one config-precedence rule both local entry points use.
- `uv.lock` — exact dependency versions. CI syncs from it and `scripts/deploy.sh` installs from it, so what ships is what was tested. To upgrade: `uv lock --upgrade`, run the tests, commit the lock, deploy. `requirements.txt`/`pyproject.toml` still carry the `opencontext-core` pin and the lower bounds; after changing either, run `uv lock`.

## Files NOT under version control (rebuilt or local-only)

`config.yaml`, `.mcp.json`, `terraform/aws/backend.tf`, `terraform/aws/config.yaml`, `lambda-deployment.zip`, `.deploy/`, `.terraform/`, `*.tfstate*`, `tfplan`, `plugins/ebird/data/taxonomy.json`. Their `.example` counterparts are committed (where applicable); `scripts/setup-backend.sh` regenerates `backend.tf`; `scripts/deploy.sh` regenerates the zip, the copy of `config.yaml`, and refreshes `taxonomy.json` via `scripts/refresh_taxonomy.py`.

## Adding tools or new plugins

- Adding a tool to eBird: extend `plugins/ebird/plugin.py::EBirdPlugin.get_tools()` with a new `ToolDefinition`, then add the matching branch in `execute_tool()`. Add an upstream call to `plugins/ebird/ebird_client.py`. Validate any new path-flowing args in `_clamp_and_validate`.
- Adding a different data source: drop a sibling `plugins/<name>/plugin.py` exporting an `MCPPlugin` subclass, set its `plugin_name`, and toggle `enabled: true` only on that one in `config.yaml`. The framework picks it up with no other code changes.
