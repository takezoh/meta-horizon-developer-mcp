# meta-horizon-developer-mcp

A **read-only** stdio MCP server for collecting **Analytics** from the Meta Horizon
developer dashboard (`developers.meta.com/horizon`).

For package structure and trust boundaries, see [`ARCHITECTURE.md`](ARCHITECTURE.md). For
development and change rules, see [`AGENTS.md`](AGENTS.md).

The bundled `meta-horizon-developer` CLI is for the **collection owner** only (manual
authentication and scheduled collection).

The collector opens the Analytics and Reviews pages in an authenticated browser, observes
only successful persisted GraphQL `Query` responses issued by the Dashboard itself, removes
secrets, and stores immutable JSON. It never constructs and replays requests, performs
mutations, or fetches arbitrary URLs.

## Usage

```bash
# 1. Log in manually (cookies remain in the dedicated Chromium profile).
meta-horizon-developer --app-id <APP_ID> --snapshot-dir data/raw/meta-store \
  --profile-dir .state/meta-horizon-developer/profile auth

# 2. Collect data (cron-friendly; writes one immutable JSON file).
meta-horizon-developer --app-id <APP_ID> --snapshot-dir data/raw/meta-store \
  --profile-dir .state/meta-horizon-developer/profile collect

# 3. Check status.
meta-horizon-developer --app-id <APP_ID> --snapshot-dir data/raw/meta-store status
```

Common CLI options can appear before or after the command.
CLI arguments can also be supplied through environment variables.

| Environment variable | Corresponding argument | Needed for |
|---|---|---|
| `META_HORIZON_APP_ID` | `--app-id` | everything |
| `META_HORIZON_OUTPUT_DIR` | `--snapshot-dir` | everything |
| `META_HORIZON_PROFILE_DIR` | `--profile-dir` | `auth` / local `collect` / `capture-csv` |
| `META_HORIZON_BROWSER_COMPANY` | `--browser-company` | toolkit `collect` / `status` |
| `META_HORIZON_CSV_DIR` | `--csv-dir` | `capture-csv` (defaults next to the profile) |
| `META_HORIZON_LOOKBACK_DAYS` | `--lookback-days` (default: 120) | `collect` |
| `PLAYWRIGHT_CHROMIUM_EXECUTABLE` | Chromium executable | browser operations |

Reading a snapshot never needs a profile: `status` and `read` resolve without one.

### Toolkit common browser

Use an authenticated host-agent-toolkit-browser profile through mcp-gateway:

```bash
meta-horizon-developer --app-id <APP_ID> --snapshot-dir /absolute/snapshots \
  --browser-company <BROWSER_COMPANY> collect --incremental
```

`META_HORIZON_BROWSER_COMPANY` also selects this path. Collection needs no local
`--profile-dir` when a browser company is set. `status` reports the selected company.
The collector opens a new tab and closes that tab on success or failure.
A redirect outside `developers.meta.com` raises `AuthenticationRequiredError`;
authenticate manually in the selected host browser and retry.

Set `MCP_GATEWAY_URL` to the Streamable HTTP endpoint. Optionally set
`MCP_GATEWAY_AUTHORIZATION` and `MCP_GATEWAY_AUTH_HEADER` (default `Authorization`).
Without `MCP_GATEWAY_URL`, connection settings come from `[mcp_servers.mcp-gateway]`
(`url` and `http_headers`) in `MCP_GATEWAY_CONFIG` or `~/.codex/config.toml`.
Environment authorization overrides the corresponding configured header.
HTTP proxy environment variables are inherited by the gateway client.
Keep gateway credentials outside source files and snapshots.

The MCP collect tool accepts `browser_company` and `incremental` with the same behavior.
Existing `auth`, `capture-csv`, and `migrate-profile` commands retain the local Playwright path.

### Scheduled collection and recovery

Use [`ops/collection.crontab.example`](ops/collection.crontab.example) as a starting
point for the collection owner's cron configuration. Replace every placeholder with
the actual application and absolute paths on that host. Include the directory containing
`uv` in `PATH`. Keep the installed configuration outside the repository; profiles, cookies,
logs, and snapshots remain runtime data. Merge the collection entry into `crontab -e`
without replacing unrelated jobs.

After moving a checkout, update the executable path in cron as well. A stale path can
stop collection before Python starts, leaving the collector itself and its tests healthy.
Check `crontab -l`, verify that the configured executable exists and is executable, and
run that exact command with the same environment from an unrelated directory. For a
caller-owned collection-and-registration wrapper, use its actual absolute path and keep
the registration step in the caller project.

On 2026-11-09, the collection owner's job still referenced the absent
`/workspace/data-analysis/tools/meta-horizon-collect.sh`. The host correction changed only
that entry to the existing `/mnt/d/ops/data-analysis/tools/meta-horizon-collect.sh`,
preserving its schedule and other jobs. The corrected command reached browser collection,
but incremental acquisition still failed: required install and revenue Queries were
missing. Fixing the executable path alone did not restore complete data.

Also check the collection account's team permissions. Static Dashboard modules show
that `OCDevManageOverviewAnalyticsLifetimeInstallsCardQuery`,
`OCDevManageOverviewAnalyticsRealtimeInstallsChartCardQuery`, and
`OCDevManageRevenueRealTimeAnalyticsTotalRevenueChartQuery` are all gated by **Finance
Analytics**. The overview hides both installs cards when that permission is absent, and
the revenue route declares the same permission; these are not renamed or missing URL
paths. A team administrator must grant Finance Analytics to the collection account.
See [Meta's analytics permissions documentation](https://developers.meta.com/vr/resources/publish-analytics-intro/).

The collector uses the Dashboard's optional sidenav header Query as a scoped diagnostic.
It trusts the permission flags only when the target app appears in the response, and
stores only the `ANALYTICS` / `FINANCE_ANALYTICS` booleans. Unknown scope or GraphQL
errors become unknown flags; response errors and organization, member, and application
details are discarded. A confirmed denial raises `CollectionPermissionError` after the
first analytics page settles. If permission evidence is unavailable, a required Query
that is missing or returns GraphQL errors raises `IncompleteCollectionError`. Both paths
leave the previous snapshot intact and write no new snapshot. The CLI exits with status 1;
MCP reports a tool error. Do not remove required Queries or treat an old snapshot as new acquisition
evidence. After an administrator grants permission, run collection again and verify
that `missing_required_operation_count` is zero. The code-side correction does not grant
permission or recover the missing live data. Authentication remains a manual CLI
operation.

## MCP

Start it as a stdio MCP server. **It takes no startup arguments.** The target
application and storage location are tool arguments, so one process serves every
application and the host that launches it needs no knowledge of its callers.

```json
{
  "mcpServers": {
    "meta-horizon-developer": {
      "command": "/path/to/bin/meta-horizon-developer-mcp"
    }
  }
}
```

Splitting the server per application would isolate nothing: every instance opens the
same Chromium profile and the same cookies, so the only thing separated is `app_id`,
which is not a secret.

Only four tools are exposed:

| Tool | Arguments | Returns |
|---|---|---|
| `meta_horizon_developer_status` | `app_id`, `snapshot_dir` | latest snapshot health |
| `meta_horizon_developer_collect` | `app_id`, `snapshot_dir`, `profile_dir?`, `browser_company?`, `lookback_days?`, `incremental?` | runs a collection |
| `meta_horizon_developer_latest_snapshot` | `app_id`, `snapshot_dir` | snapshot metadata (not its payload) |
| `meta_horizon_developer_read_operation` | `operation_name`, `app_id`, `snapshot_dir` | one allowed Query |

User reviews need no separate tool: read them with `meta_horizon_developer_read_operation`
using `OCDevManageApplicationReviewsTableQuery`.

**Authentication, arbitrary URLs, arbitrary operations, mutations, and Cookie/token values
are never exposed.** Authentication is available only through the CLI because it requires
human interaction.

## Invariants

- **One process per profile.** `auth` / `collect` / `capture-csv` take an exclusive lock and
  fail immediately with `ProfileBusyError` if it cannot be acquired.
- **Toolkit collection lock.** Common browser collection takes a 0600 lock inside the snapshot directory, without opening a local profile.
- **One application per directory.** Never write snapshots for a different `app_id` into
  a directory that already contains snapshots (`AppIdMismatchError`).
- **Always pass `--password-store=basic`.** Without a keyring, Chromium may select another
  key and appear unauthenticated because it cannot decrypt any saved cookies.
- **Separate proxy credentials.** Chromium does not use credentials embedded in a proxy URL
  for CONNECT; passing them that way results in 407 and `ERR_TUNNEL_CONNECTION_FAILED`.
- **The aggregation period comes from URL `start` / `end`.** Presets allow at most 28 days,
  so a custom period (default: 120 days) is passed to the Dashboard to produce a longer
  daily series.
- **Fail before writing when required collection is incomplete.** Missing required Queries
  and required GraphQL errors raise a typed error; the latest successful snapshot stays
  intact. Missing optional Queries remain visible in `missing_operations`.
- **Finish reading a response before leaving its page.** Chromium discards the body once
  the page is gone, and a handler that has not read it yet loses that operation silently.
- **Reviews are read by scrolling, and their authors are dropped before storage.** The
  reviews table has no pager and no period parameter: it extends its GraphQL connection
  as the inner container is scrolled, so the collector scrolls until `has_next_page` is
  false. Every row also carries the reviewer's alias and account id, which name a person
  and which no secret-key pattern would match, so they are removed at capture time rather
  than redacted afterwards.

## Snapshot format

```json
{
  "schema_version": 1,
  "collected_at": "2026-08-06T01:23:45Z",
  "source": "meta-horizon-dashboard",
  "app_id": "…",
  "operations": [{"name": "…Query", "doc_id": "…", "data": {…}, "errors": null}],
  "missing_operations": ["…"],
  "missing_required_operations": ["…"]
}
```

Files are named `meta-store-<UTC>.json`, mode 0600, and are **never overwritten**.

A scrolled table is many responses merged into one operation, so it is stored as a flat
list instead of a GraphQL connection. `truncated` records that the Dashboard still had
more rows when the round limit stopped the scroll — without it a short list would read as
"these are all the reviews".

```json
{"name": "OCDevManageApplicationReviewsTableQuery", "doc_id": "…", "errors": null,
 "data": {"rows": [{"id": "…", "date": 1786083632, "score": 5, "title": "…",
                    "description": "…", "helpful_count": 1, "is_down_ranked": false,
                    "developer_tags": [], "app_version": "0.1.10283",
                    "developer_response": "…", "has_moderation_request": false}],
          "truncated": false, "response_count": 20}}
```

`dashboard.json` is the contract for the Dashboard pages and allowed operations; it does
not identify an application. The page layout is shared across applications, so this
allowlist is shared as well. `pages` are opened with the analytics period; `scroll_pages`
carry no period and are read by scrolling to the end of their table.

## Secrets

- Cookies remain only in the dedicated profile; they are not written to configuration or snapshots.
- Responses are redacted before storage (authorization / cookie / token / session / email /
  user_id / dtsg and similar fields).
- Review authors are dropped at capture time. Redaction matches key names, and the author
  arrives under `alias` / `id`, which no pattern would catch.
- Profiles and snapshots must never be committed to Git.

## Development

```bash
uv run --project . pytest -q
uv run --project . ruff check src tests
```

The package requires Python 3.13 or newer. Runtime state is intentionally excluded from Git.

### Streamed analytics responses

Collection accepts both a single JSON response and streamed JSON documents, merging deferred data at its GraphQL path before redaction. Malformed responses remain missing operations; report completeness checks must not be relaxed.

### Incremental daily collection

Use `collect --incremental` for daily operation. Successful collected dates are reused,
including dates where the provider returned no values. Dashboard page URLs request only
new dates. Daily time series are assembled with the original snapshot; `acquisition`
records the requested range and the reused filename, SHA256 and collection time.
`collected_at` remains the time of the new acquisition; `assembled_at` records assembly.
A same-day repeat returns the existing file without opening a browser.

Undated summaries describe the new request window, not the combined history. Lifetime
cards follow the provider's scope. Reviews have no date cursor in the supported
Dashboard workflow, so they still scroll to completion. A failed new acquisition does
not fall back to the older snapshot. Legacy snapshots are adopted only when their
observed left boundary covers the requested history; otherwise a full bootstrap is needed.
