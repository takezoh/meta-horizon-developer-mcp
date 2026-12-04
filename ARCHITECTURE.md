# Architecture

## System boundary

`meta-horizon-developer-mcp` is a local collector for the Meta Horizon developer Dashboard.
It uses either an authenticated local Chromium profile through Playwright or the toolkit
common browser through mcp-gateway to observe Dashboard traffic. Both paths store the same
redacted, immutable snapshots.

The package has no service-side API client. The Dashboard remains responsible for login,
request construction, and persisted GraphQL operation selection.

## Components

```text
bin/meta-horizon-developer          owner CLI wrapper
bin/meta-horizon-developer-mcp      stdio MCP wrapper
        │
        ▼
src/meta_horizon_developer/
  cli.py                             auth / collect / capture-csv / read / status
  mcp_server.py                      four read-only MCP tools
  core.py                            settings, browser, capture, redaction, snapshots
  browser_gateway.py                 Streamable HTTP transport and toolkit observation
  dashboard.json                     pages, scrolled pages, allowed and required Queries
```

Both wrappers resolve the package directory and invoke the Python module with `uv`. The
runtime code is shared; the CLI owns human interaction, while the MCP facade takes the
target application and storage location **per call** and exposes only read operations.
A single process therefore serves every application: binding one server per application
would separate only `app_id`, since all instances share one Chromium profile and its
cookies.

## Data flow

1. `load_settings()` resolves `app_id`, snapshot, profile, CSV, and lookback values from
   explicit arguments or environment variables, and validates `dashboard.json`. `app_id`
   and the snapshot directory are always required; the profile is required only by the
   local browser entry points, so reads and toolkit collection resolve without one.
2. `profile_lock()` creates a 0600 lock beside the profile and rejects concurrent use.
3. Playwright opens the persistent profile with `--password-store=basic` and the optional
   proxy settings.
4. `collect()` navigates to the allow-listed Dashboard pages. Response handlers accept only
   successful POST responses to the known GraphQL endpoint whose operation is allow-listed.
   Pending handlers are settled before each navigation, because Chromium discards a
   response body once its page is gone. After the first analytics page settles, a
   target-app-scoped sidenav permission diagnostic can fail early with
   `CollectionPermissionError` when a mapped required permission is known to be absent.
5. Scrolled pages (`scroll_pages`) are then opened without a period and scrolled until the
   connection reports no next page. Their responses are accumulated and deduplicated by row
   id into one flat list, with `truncated` recording a scroll that hit the round limit.
6. The sidenav diagnostic discards its source payload and errors, retaining only known
   permission booleans when the target app is present. Missing or errored required Queries
   raise `IncompleteCollectionError` before any snapshot is written. Otherwise `redact()`
   bounds and filters captured data before one timestamped 0600 snapshot is written. Zero
   captured operations still raise `EmptyCollectionError` without writing a snapshot.
7. `status()` and `read_operation()` read snapshot metadata or one allow-listed operation.
   `status()` also reports scrolled row counts, so a partially loaded table is visible
   without reading the snapshot.

`auth` and `capture-csv` use the same profile lock but are intentionally CLI-only because
they require a human browser session or a download interaction.

## Toolkit browser collection

`browser_company` selects the common browser transport. `browser_gateway.py` resolves
connection settings from environment or Codex TOML and initializes an MCP session over
Streamable HTTP. Its httpx client inherits proxy settings. Gateway credentials stay in
transport configuration and never enter snapshots or tool results; transport errors use
fixed messages without their original exception text. During gateway communication,
SDK/httpx/httpcore log records replace messages and exception details before handlers
or root propagation can expose connection URLs or malformed response bodies.

Collection locks `.collect.lock` (0600) inside the snapshot directory before checking the
app-id guard, incremental plan, and writing output. No local profile is required. The
collector creates one tab, retains its index, and closes only that tab in `finally`.
Navigation outside `developers.meta.com` stops collection without returning the redirect URL.

For each of the eight analytics pages, collection waits 10 seconds and reads successful
POST GraphQL request indices. It reads form bodies to identify allow-listed operations,
then reads only those response bodies. It shares GraphQL merging, permission diagnostics,
root filtering, redaction, review accumulation, completeness checks, and incremental
assembly with the local path. Reviews scroll through the same container/window script;
seen request indices prevent duplicate absorption. Two quiet rounds, no next page, or the
round limit stop scrolling. A remaining next page sets `truncated`. Optional Query read,
parse, or ingestion failures do not reject otherwise complete analytics. Missing optional
Queries remain in `missing_operations`; failed partial review tables set `truncated`.

The adapter uses tab, navigation, network observation, and scrolling tools only. It never
uses `browser_run_code_unsafe` or constructs/replays GraphQL requests. The common browser
profile remains shared with its host users; the snapshot lock prevents concurrent writers
to this directory, not other host activity in that profile.
The host provides no stable tab handle or lease. URL/list checks reduce mistaken operations
but cannot make identification and the following operation atomic against host activity.

## Trust boundaries

| Boundary | Rule |
|---|---|
| Dashboard → collector | Observe successful allow-listed responses; never replay or synthesize requests. |
| Browser profile → filesystem | Keep cookies in the dedicated profile; use basic password storage and mode 0700 directories. |
| Response → snapshot/MCP | Redact secret and identity keys before persistence or return. |
| Sidenav header → snapshot | Keep only known permission booleans after matching the target app; errors or an unmatched app produce unknown flags. |
| Review row → snapshot | Keep only fields describing the review. The author (`alias`, `id`) is dropped at capture time, since redaction matches key names and would not catch it. |
| Caller → settings | Require an explicit application and snapshot directory per call; reject cross-application snapshot directories. |
| Snapshot → reader | Read only known operations from the latest redacted snapshot; never expose the whole raw payload through MCP. |

## Extension rules

- Add a Dashboard page or Query only through `dashboard.json`, with tests proving it is a
  read-only Query and that required-operation semantics remain valid.
- Add a table that loads on scroll as a `scroll_pages` entry, never as a replayed cursor
  request. Keep the Dashboard the party that builds each page request, and drop any
  person-identifying column in the capture handler rather than downstream.
- Add a public MCP tool only when its input and output preserve the read-only boundary. Update
  the tool contract tests and README at the same time.
- Keep browser-specific behavior in `core.py`; do not duplicate profile, proxy, lock, or
  redaction logic in CLI/MCP adapters.
- Keep runtime data outside Git. The package `.gitignore` excludes state, data, caches, and
  build artifacts.

## Non-goals

- No mutation or arbitrary GraphQL/API client.
- No credential manager, token export, or unattended login.
- No host-specific MCP registration logic inside this package.

### Incremental acquisition boundary (2026-10-09)

`incremental.py` plans the missing suffix of a successful daily request and combines
only dated series. `core.collect` still lets the Dashboard construct all requests and
retains the existing profile lock, app-id guard, allowlist and redaction. No request is
replayed. Undated summaries are never summed or relabeled as full-window values.
The original snapshot stays immutable and is identified by SHA256 in the assembled input.
