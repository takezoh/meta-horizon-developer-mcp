"""Read-only Meta Horizon Dashboard collector.

The dashboard owns authentication and builds persisted GraphQL requests.  This
collector observes successful allow-listed Query responses; it never replays a
request, exposes a cookie/token, or permits a Mutation.

The caller supplies the target application and locations through `load_settings()`
arguments or environment variables (ADR: meta-horizon-portable-collector).
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import re
import shutil
from collections.abc import AsyncIterator, Generator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

from playwright.async_api import BrowserContext, Error, Page, Request, async_playwright

GRAPHQL_URL = "https://developers.meta.com/api/graphql/"
BASE_URL = "https://developers.meta.com/horizon/manage/applications/{app_id}/"
SNAPSHOT_PREFIX = "meta-store-"
_SECRET_KEY = re.compile(
    r"authorization|cookie|token|secret|password|session|csrf|email|phone|"
    r"user.?id|account.?id|dtsg|jazoest|^lsd$|access.?key|signature",
    re.IGNORECASE,
)
_DASHBOARD_PATH = Path(__file__).with_name("dashboard.json")


class MetaHorizonError(RuntimeError):
    """Base class for collector failures that callers are expected to handle."""


class AuthenticationRequiredError(MetaHorizonError):
    """Meta redirected the dedicated profile to sign-in."""


class ProfileBusyError(MetaHorizonError):
    """Another process already holds the browser profile."""


class AppIdMismatchError(MetaHorizonError):
    """The snapshot directory already belongs to a different application."""


class EmptyCollectionError(MetaHorizonError):
    """No allow-listed Query was captured; the session is most likely expired."""


class CollectionPermissionError(MetaHorizonError):
    """A known Dashboard permission blocks required analytics Queries."""

    def __init__(self, blocked_operations: dict[str, tuple[str, ...]]) -> None:
        self.blocked_operations = {
            name: tuple(sorted(permissions))
            for name, permissions in sorted(blocked_operations.items())
        }
        details = "; ".join(
            f"{name}: {', '.join(permissions)}"
            for name, permissions in self.blocked_operations.items()
        )
        super().__init__(f"collection requires additional Dashboard permissions: {details}")


class IncompleteCollectionError(MetaHorizonError):
    """A required Query was missing or returned GraphQL errors."""

    def __init__(
        self,
        *,
        missing_operations: tuple[str, ...] = (),
        errored_operations: tuple[str, ...] = (),
    ) -> None:
        self.missing_operations = tuple(sorted(missing_operations))
        self.errored_operations = tuple(sorted(errored_operations))
        details = []
        if self.missing_operations:
            details.append("missing required Queries: " + ", ".join(self.missing_operations))
        if self.errored_operations:
            details.append("required Queries returned GraphQL errors: " + ", ".join(
                self.errored_operations
            ))
        super().__init__("Dashboard collection incomplete; " + "; ".join(details))


_SIDENAV_HEADER_QUERY = "OCDevManageApplicationSidenavHeaderQuery"
_KNOWN_VIEWER_PERMISSIONS = ("ANALYTICS", "FINANCE_ANALYTICS")


@dataclass(frozen=True)
class ScrollPage:
    """A Dashboard page whose table loads more rows as it is scrolled.

    The reviews table has no pager and no period parameter: it holds a GraphQL
    connection that the Dashboard extends when the scroll container reaches its end.
    Driving the scroll keeps the Dashboard the party that builds every request, which
    is the same boundary the analytics pages observe.
    """

    path: str
    operation: str
    connection: tuple[str, ...]
    max_rounds: int = 60


@dataclass(frozen=True)
class Settings:
    app_id: str
    pages: tuple[str, ...]
    scroll_pages: tuple[ScrollPage, ...]
    operations: frozenset[str]
    required_operations: frozenset[str]
    # Browser-only locations. Reading snapshots does not need them, so they are
    # optional; the browser entry points reject None explicitly.
    profile_dir: Path | None
    output_dir: Path
    csv_dir: Path | None
    executable_path: str | None = None
    # Dashboard lookback period. The default (28 days) is too short for the analytics
    # collection window of 120 days, leaving only a few periods in the store.
    lookback_days: int = 120
    operation_permissions: dict[str, frozenset[str]] = field(default_factory=dict)


def _required(value: Path | str | None, env_name: str, flag: str) -> Path:
    """Require the caller to choose a storage location; do not provide a default.

    MCP servers are started by hosts (such as a gateway) with an unpredictable working
    directory. A cwd-based default could create profiles or snapshots in different
    places depending on the launcher, making an authenticated profile appear logged
    out. `~/.local/state` may also be unwritable in some environments, so it is not a
    default either.
    """
    resolved = value or os.environ.get(env_name)
    if not resolved:
        raise ValueError(f"{flag} is required (pass {flag} or set {env_name})")
    return Path(resolved)


def load_settings(
    *,
    app_id: str | None = None,
    snapshot_dir: Path | str | None = None,
    profile_dir: Path | str | None = None,
    csv_dir: Path | str | None = None,
    dashboard_path: Path | str | None = None,
    lookback_days: int | None = None,
    executable_path: str | None = None,
) -> Settings:
    """Resolve the target application and locations from arguments and environment.

    `dashboard.json` contains only pages and operations: it is the **Dashboard contract**.
    It does not identify an application. The page layout is shared by all applications,
    so the allowlist is shared as well.
    """
    payload = json.loads(Path(dashboard_path or _DASHBOARD_PATH).read_text(encoding="utf-8"))
    operations = frozenset(payload["operations"])
    if not operations or any(not name.endswith("Query") for name in operations):
        raise ValueError("Meta Horizon allowlist may contain only *Query operations")
    required = frozenset(payload.get("required_operations", operations))
    if not required <= operations:
        raise ValueError("required_operations must be a subset of operations")
    operation_permissions = {
        name: frozenset(permissions)
        for name, permissions in payload.get("operation_permissions", {}).items()
    }
    if not operation_permissions.keys() <= operations:
        raise ValueError("operation_permissions operations must be allow-listed")
    scroll_pages = tuple(
        ScrollPage(
            path=entry["path"],
            operation=entry["operation"],
            connection=tuple(entry["connection"]),
            max_rounds=int(entry.get("max_rounds", 60)),
        )
        for entry in payload.get("scroll_pages", ())
    )
    outside = {page.operation for page in scroll_pages} - operations
    if outside:
        raise ValueError(f"scroll_pages operations must be allow-listed: {sorted(outside)}")

    resolved_app_id = app_id or os.environ.get("META_HORIZON_APP_ID")
    if not resolved_app_id:
        raise ValueError("app_id is required (pass --app-id or set META_HORIZON_APP_ID)")

    output = _required(snapshot_dir, "META_HORIZON_OUTPUT_DIR", "--snapshot-dir")
    # The profile is only needed to drive a browser. Status and read paths resolve
    # without it, which is what lets one server serve several applications.
    profile_value = profile_dir or os.environ.get("META_HORIZON_PROFILE_DIR")
    profile = Path(profile_value) if profile_value else None
    # CSV is auxiliary output for recovery and value reconciliation, so default it next
    # to the profile.
    csv_value = csv_dir or os.environ.get("META_HORIZON_CSV_DIR")
    csv = Path(csv_value) if csv_value else (profile.parent / "csv" if profile else None)
    lookback = lookback_days or int(os.environ.get("META_HORIZON_LOOKBACK_DAYS", "120"))
    return Settings(
        app_id=str(resolved_app_id),
        pages=tuple(payload["pages"]),
        scroll_pages=scroll_pages,
        operations=operations,
        required_operations=required,
        operation_permissions=operation_permissions,
        profile_dir=profile,
        output_dir=Path(output),
        csv_dir=csv,
        executable_path=executable_path or os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE"),
        lookback_days=lookback,
    )


def page_url(settings: Settings, relative: str, *, today: date) -> str:
    """Build an Analytics page URL with an explicit aggregation period.

    The Dashboard encodes its period in the URL's `start` / `end` parameters. Its
    default presets allow at most 28 days, so **pass a custom period in the URL** to
    obtain a longer daily series. The Dashboard still issues the requests itself; this
    collector does not construct and replay them. When `end` is today, the Dashboard
    returns data through yesterday to exclude the incomplete current day.
    """
    start = today - timedelta(days=settings.lookback_days)
    query = urlencode({"start": start.isoformat(), "end": today.isoformat(), "preset": "custom"})
    return f"{BASE_URL.format(app_id=settings.app_id)}{relative}?{query}"


def redact(value: Any, key: str = "") -> Any:
    """Remove credentials/identifiers before a response reaches disk or MCP."""
    if _SECRET_KEY.search(key):
        return "[REDACTED]"
    if isinstance(value, list):
        return [redact(item) for item in value[:10_000]]
    if isinstance(value, dict):
        return {name: redact(item, name) for name, item in value.items()}
    if isinstance(value, str) and len(value) > 10_000:
        return f"{value[:10_000]}…"
    return value


def review_node(node: dict[str, Any]) -> dict[str, Any]:
    """Keep only the review fields that describe the review, not its author.

    Every row the Dashboard returns carries the reviewer's alias and account id, plus a
    copy of the organization's permission list. None of it is needed to read reviews,
    and the author names a person, so **drop it before the snapshot is written** instead
    of relying on `redact()` — the author fields are ordinary keys (`alias`, `id`) that
    no secret-key pattern would catch.
    """
    binary = node.get("rated_binary") or {}
    response = node.get("developer_response") or {}
    return {
        "id": node.get("id"),
        "date": node.get("date"),
        "score": node.get("score"),
        "title": node.get("review_title"),
        "description": node.get("review_description"),
        "helpful_count": node.get("review_helpful_count"),
        "is_down_ranked": node.get("is_down_ranked"),
        "developer_tags": node.get("developer_tags") or [],
        "app_version": binary.get("version"),
        # The developer response is written by the application owner, not the reviewer.
        "developer_response": response.get("body"),
        "has_moderation_request": bool(node.get("moderation_request")),
    }


def _sidenav_permissions(payload: dict[str, Any], app_id: str) -> dict[str, bool | None]:
    """Return only known permission flags when the response identifies this app."""
    unknown = dict.fromkeys(_KNOWN_VIEWER_PERMISSIONS)
    if payload.get("errors"):
        return unknown
    data = payload.get("data")
    node = data.get("node") if isinstance(data, dict) else None
    if not isinstance(node, dict):
        return unknown
    application_connection = node.get("applications")
    applications = (
        application_connection.get("nodes")
        if isinstance(application_connection, dict)
        else None
    )
    if not isinstance(applications, list) or not any(
        isinstance(application, dict) and str(application.get("id")) == app_id
        for application in applications
    ):
        return unknown
    permissions = node.get("viewer_permissions")
    if not isinstance(permissions, list) or any(not isinstance(item, str) for item in permissions):
        return unknown
    return {name: name in permissions for name in _KNOWN_VIEWER_PERMISSIONS}


# Scroll every scrollable ancestor, not just the window. The reviews table lives in an
# inner container, so scrolling the window alone never reaches the end of the list and
# the Dashboard never asks for the next page.
_SCROLL_TO_BOTTOM = """() => {
    document.querySelectorAll('*').forEach(element => {
        if (element.scrollHeight > element.clientHeight + 20) {
            element.scrollTop = element.scrollHeight;
        }
    });
    window.scrollTo(0, document.body.scrollHeight);
}"""


def _absorb(
    state: dict[str, dict[str, Any]],
    scroll: ScrollPage,
    payload: dict[str, Any],
    doc_id: str,
) -> None:
    """Merge one page of a scrolled connection into the accumulated rows."""
    connection: Any = payload.get("data") or {}
    for key in scroll.connection:
        connection = (connection or {}).get(key) or {}
    entry = state.setdefault(
        scroll.operation, {"rows": {}, "doc_id": doc_id, "has_next_page": False, "responses": 0}
    )
    entry["responses"] += 1
    entry["doc_id"] = doc_id or entry["doc_id"]
    for edge in connection.get("edges") or []:
        row = review_node(edge.get("node") or {})
        if row.get("id") is not None:
            entry["rows"][str(row["id"])] = redact(row)
    entry["has_next_page"] = bool((connection.get("page_info") or {}).get("has_next_page"))


async def _settle(tasks: set[asyncio.Task[None]]) -> None:
    """Finish reading pending response bodies **before the page navigates away**.

    Chromium drops a response body once its page is gone, so a handler that has not read
    it yet fails with "No resource with given identifier found" and that operation is
    silently lost. Waiting at every navigation keeps a slow response from disappearing.
    A failure here is tolerated: the operation stays in `missing_operations`, which is
    the designed way to record a partial collection, rather than ending the whole run.
    """
    if tasks:
        pending = tuple(tasks)
        await asyncio.gather(*pending, return_exceptions=True)
        tasks.difference_update(pending)


async def _drain(
    page: Any,
    scroll: ScrollPage,
    state: dict[str, dict[str, Any]],
    tasks: set[asyncio.Task[None]],
) -> None:
    """Scroll until the Dashboard stops adding rows, or the round limit is reached.

    Stop after two rounds that add nothing: a single quiet round also happens while a
    response is still in flight, and treating that as the end truncates the list.
    """
    quiet = 0
    for _ in range(scroll.max_rounds):
        entry = state.get(scroll.operation)
        if entry is not None and not entry["has_next_page"]:
            return
        before = len(entry["rows"]) if entry else 0
        await page.evaluate(_SCROLL_TO_BOTTOM)
        await page.wait_for_timeout(2_000)
        await _settle(tasks)
        entry = state.get(scroll.operation)
        after = len(entry["rows"]) if entry else 0
        quiet = quiet + 1 if after == before else 0
        if quiet >= 2:
            return


def _request_meta(request: Request) -> dict[str, str]:
    try:
        body = request.post_data_json
    except Exception:  # Playwright raises when the form body is not JSON.
        body = None
    if isinstance(body, dict):
        return {
            "name": body.get("operationName") or body.get("fb_api_req_friendly_name") or "",
            "doc_id": str(body.get("doc_id") or ""),
        }
    form = parse_qs(request.post_data or "")
    return {
        "name": (form.get("operationName") or form.get("fb_api_req_friendly_name") or [""])[0],
        "doc_id": (form.get("doc_id") or [""])[0],
    }


def proxy_settings(environ: dict[str, str] | None = None) -> dict[str, str] | None:
    """Convert HTTP proxy environment settings to Playwright's format.

    Chromium does not use credentials embedded in a URL for CONNECT. Passing the
    environment value unchanged returns 407 and causes `ERR_TUNNEL_CONNECTION_FAILED`,
    so **pass the username and password separately**. Return None when no proxy is set,
    preserving the default direct connection.
    """
    env = os.environ if environ is None else environ
    raw = next(
        (
            env[name]
            for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
            if env.get(name)
        ),
        None,
    )
    if not raw:
        return None
    parsed = urlsplit(raw if "://" in raw else f"http://{raw}")
    if not parsed.hostname:
        return None
    port = f":{parsed.port}" if parsed.port else ""
    proxy = {"server": f"{parsed.scheme or 'http'}://{parsed.hostname}{port}"}
    if parsed.username:
        proxy["username"] = unquote(parsed.username)
    if parsed.password:
        proxy["password"] = unquote(parsed.password)
    bypass = env.get("NO_PROXY") or env.get("no_proxy")
    if bypass:
        # Playwright accepts the same comma-separated format as Chromium.
        proxy["bypass"] = bypass
    return proxy


# Store cookies in the profile's basic store instead of the OS keyring.
# In headless / WSL environments without a keyring, omitting this flag makes Chromium
# choose a different key and silently open the login page without reading any saved
# cookies (the profile is intact but appears unauthenticated).
_BROWSER_ARGS = ("--password-store=basic",)


def _require_profile(settings: Settings) -> Path:
    """Browser operations need a profile; reading snapshots does not."""
    if settings.profile_dir is None:
        raise ValueError(
            "--profile-dir is required for auth / collect / capture-csv "
            "(or set META_HORIZON_PROFILE_DIR)"
        )
    return settings.profile_dir


@contextmanager
def profile_lock(settings: Settings) -> Generator[Path]:
    """Lock the profile exclusively and fail immediately if it is already locked.

    A Chromium persistent profile can be opened by **only one process at a time**. Since
    multiple projects may invoke this module, the lock belongs here rather than in the
    caller's cron (`flock`). Failing without blocking prevents scheduled runs from
    queueing behind a manual `auth` session.
    """
    profile = _require_profile(settings)
    profile.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _exclusive_lock(profile.with_name(f"{profile.name}.lock")) as lock_path:
        yield lock_path


@contextmanager
def _exclusive_lock(lock_path: Path) -> Generator[Path]:
    handle = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ProfileBusyError(
                f"collection is already using lock: {lock_path}"
            ) from exc
        try:
            yield lock_path
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        os.close(handle)


def assert_app_id_matches(settings: Settings) -> None:
    """Fail when snapshot-dir belongs to another application; one app per directory.

    Mixing applications would make freshness and missing-data aggregates span apps,
    relying only on the staging `app_id` column. **Stop before writing** instead.
    """
    latest = latest_snapshot(settings)
    if not latest:
        return
    existing = json.loads(latest.read_text(encoding="utf-8")).get("app_id")
    if existing and str(existing) != settings.app_id:
        raise AppIdMismatchError(
            f"{settings.output_dir} holds snapshots for app_id={existing}; "
            f"refusing to write app_id={settings.app_id}"
        )


async def _context(
    settings: Settings, *, headless: bool, debug_port: int | None = None,
) -> tuple[Any, BrowserContext]:
    profile = _require_profile(settings)
    profile.mkdir(parents=True, exist_ok=True, mode=0o700)
    playwright = await async_playwright().start()
    args = list(_BROWSER_ARGS)
    if debug_port is not None:
        args.extend((
            "--remote-debugging-address=127.0.0.1", f"--remote-debugging-port={debug_port}",
        ))
    try:
        context = await playwright.chromium.launch_persistent_context(
            profile,
            channel="chromium",
            headless=headless,
            accept_downloads=True,
            viewport={"width": 1440, "height": 1000},
            executable_path=settings.executable_path,
            proxy=proxy_settings(),
            args=args,
        )
    except BaseException:
        await playwright.stop()
        raise
    return playwright, context


@asynccontextmanager
async def open_browser(
    settings: Settings, *, headless: bool = True, debug_port: int | None = None,
) -> AsyncIterator[BrowserContext]:
    """Open the single persistent profile shared by browser clients on this host."""
    with profile_lock(settings):
        try:
            playwright, context = await _context(
                settings, headless=headless, debug_port=debug_port,
            )
            try:
                yield context
            finally:
                try:
                    await context.close()
                finally:
                    await playwright.stop()
        except Error:
            raise MetaHorizonError("Chrome launch or navigation failed") from None


def _check_meta_sign_in(url: str) -> None:
    parts = urlsplit(url)
    if parts.hostname in {"auth.meta.com", "www.facebook.com"} or (
        parts.hostname == "developers.meta.com" and parts.path.startswith("/login")
    ):
        raise AuthenticationRequiredError("Sign in to Meta in the dedicated Chrome profile")


async def open_analytics(page: Page, settings: Settings) -> None:
    url = page_url(settings, settings.pages[0], today=datetime.now(UTC).date())
    await page.goto(url, wait_until="domcontentloaded")


async def check_authentication(settings: Settings) -> None:
    """Verify a Dashboard Query succeeds without writing a snapshot."""
    async with open_browser(settings) as context:
        page = await context.new_page()
        ready = asyncio.Event()

        async def on_response(response):
            if not response.ok or response.url != GRAPHQL_URL:
                return
            if _request_meta(response.request)["name"] != (
                "OCDevManageApplicationAnalyticsRootQuery"
            ):
                return
            try:
                payload = _graphql_payload(await response.text())
                if (payload.get("data") or {}).get("fetch__Application"):
                    ready.set()
            except (Error, ValueError):
                return

        page.on("response", on_response)
        await open_analytics(page, settings)
        for _ in range(30):
            _check_meta_sign_in(page.url)
            if ready.is_set():
                return
            await asyncio.sleep(0.5)
        raise MetaHorizonError("Meta Analytics did not return the application Query")


async def authenticate(settings: Settings | None = None) -> None:
    """Open the dedicated browser profile for a human Meta login."""
    settings = settings or load_settings()
    with profile_lock(settings):
        playwright, context = await _context(settings, headless=False)
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto(
                BASE_URL.format(app_id=settings.app_id), wait_until="domcontentloaded"
            )
            await asyncio.to_thread(input, "Press Enter after login and the Dashboard is visible: ")
        finally:
            await context.close()
            await playwright.stop()


def _graphql_payload(text: str) -> dict[str, Any]:
    """Read JSON documents and multipart responses with deferred chart data."""
    if re.search(r"(?im)^content-type:\s*application/json", text):
        parts = re.findall(
            r"(?im)^content-type:\s*application/json[^\n]*\r?\n(?:[^\r\n]+\r?\n)*\r?\n"
            r"(.*?)(?=\r?\n--|\Z)", text, re.S,
        )
        text = "\n".join(parts)
    decoder = json.JSONDecoder()
    documents = []
    offset = 0
    while offset < len(text):
        while offset < len(text) and text[offset].isspace():
            offset += 1
        if offset == len(text):
            break
        document, offset = decoder.raw_decode(text, offset)
        if not isinstance(document, dict):
            raise ValueError("GraphQL response must contain objects")
        documents.append(document)
    if not documents:
        raise ValueError("empty GraphQL response")

    def merge(target: dict[str, Any], patch: dict[str, Any]) -> None:
        for key, value in patch.items():
            if isinstance(value, dict) and isinstance(target.get(key), dict):
                merge(target[key], value)
            else:
                target[key] = value

    result: dict[str, Any] = {"data": {}}
    errors = []
    for document in documents:
        patches = [document, *(document.get("incremental") or [])]
        for patch in patches:
            errors.extend(patch.get("errors") or [])
            data = patch.get("data")
            if data is None:
                continue
            path = patch.get("path") or []
            target = result["data"]
            for component in path:
                target = target[component]
            if not isinstance(data, dict) or not isinstance(target, dict):
                raise ValueError("unsupported GraphQL data patch")
            merge(target, data)
    if errors:
        result["errors"] = errors
    return result


async def collect(settings: Settings | None = None, *, incremental: bool = False) -> Path:
    """Collect successful allow-listed GraphQL Query responses into one snapshot."""
    settings = settings or load_settings()
    settings.output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _exclusive_lock(settings.output_dir / ".collect.lock"):
        return await _collect(settings, incremental=incremental)


async def _collect(settings: Settings, *, incremental: bool) -> Path:
    assert_app_id_matches(settings)
    today = datetime.now(UTC).date()
    prior = source = None
    new_start = today - timedelta(days=settings.lookback_days)
    request_settings = settings
    if incremental:
        from .incremental import plan

        prior, source, new_start = plan(settings, today)
        if new_start == today:
            return settings.output_dir / source["filename"]
        request_settings = replace(settings, lookback_days=(today - new_start).days)
    captured: dict[str, dict[str, Any]] = {}
    scrolled: dict[str, dict[str, Any]] = {}
    scroll_by_operation = {page.operation: page for page in settings.scroll_pages}
    tasks: set[asyncio.Task[None]] = set()

    async def capture(response: Any) -> None:
        request = response.request
        if response.url != GRAPHQL_URL or request.method != "POST" or not response.ok:
            return
        meta = _request_meta(request)
        if meta["name"] not in settings.operations:
            return
        scroll = scroll_by_operation.get(meta["name"])
        try:
            payload = _graphql_payload(await response.text())
            if scroll is not None:
                _absorb(scrolled, scroll, payload, meta["doc_id"])
                return
        except (Error, ValueError, KeyError, TypeError, AttributeError, IndexError):
            if scroll is not None:
                entry = scrolled.setdefault(
                    scroll.operation,
                    {"rows": {}, "doc_id": meta["doc_id"], "has_next_page": False, "responses": 0},
                )
                entry["failed"] = True
            return
        if meta["name"] == _SIDENAV_HEADER_QUERY:
            # This diagnostic may contain organization, membership and application
            # details. Persist only permission flags after confirming the target app.
            captured[meta["name"]] = {
                "name": meta["name"],
                "doc_id": meta["doc_id"],
                "data": {"permissions": _sidenav_permissions(payload, settings.app_id)},
                "errors": None,
            }
            return
        data = redact(payload.get("data"))
        if meta["name"] == "OCDevManageApplicationAnalyticsRootQuery":
            app = (payload.get("data") or {}).get("fetch__Application") or {}
            data = {"fetch__Application": {key: app.get(key) for key in (
                "can_download_analytics_data", "meets_min_user_threshold",
                "is_2d_app_for_analytics", "app_mode",
            )}}
        captured[meta["name"]] = {
            "name": meta["name"],
            "doc_id": meta["doc_id"],
            "data": data,
            "errors": redact(payload.get("errors")),
        }

    def on_response(response: Any) -> None:
        task = asyncio.create_task(capture(response))
        tasks.add(task)
        # Keep completed tasks until _settle retrieves their exceptions.

    async with open_browser(settings) as context:
        context.on("response", on_response)
        page = await context.new_page()
        today = datetime.now(UTC).date()
        for index, relative in enumerate(settings.pages):
            await page.goto(
                page_url(request_settings, relative, today=today),
                wait_until="domcontentloaded",
                timeout=60_000,
            )
            await page.wait_for_timeout(10_000)
            _check_meta_sign_in(page.url)
            await _settle(tasks)
            if index == 0:
                diagnostic = captured.get(_SIDENAV_HEADER_QUERY)
                permissions = (
                    diagnostic.get("data", {}).get("permissions", {}) if diagnostic else {}
                )
                blocked = {
                    name: tuple(
                        permission
                        for permission in required_permissions
                        if permissions.get(permission) is False
                    )
                    for name, required_permissions in settings.operation_permissions.items()
                    if name in settings.required_operations
                }
                blocked = {name: values for name, values in blocked.items() if values}
                if blocked:
                    raise CollectionPermissionError(blocked)
        # Scrolled pages hold no period parameter, so they are opened without the
        # analytics window and are read by scrolling to the end of the table.
        for scroll in settings.scroll_pages:
            await page.goto(
                f"{BASE_URL.format(app_id=settings.app_id)}{scroll.path}",
                wait_until="domcontentloaded",
                timeout=60_000,
            )
            await page.wait_for_timeout(10_000)
            _check_meta_sign_in(page.url)
            await _settle(tasks)
            await _drain(page, scroll, scrolled, tasks)
        await _settle(tasks)

    for name, entry in scrolled.items():
        rows = sorted(entry["rows"].values(), key=lambda row: row.get("date") or 0, reverse=True)
        captured[name] = {
            "name": name,
            "doc_id": entry["doc_id"],
            # A scrolled table is many responses merged into one list, so it is stored
            # flat rather than as a GraphQL connection. `truncated` records that the
            # Dashboard still had more rows when the round limit stopped the scroll —
            # a silently short list would read as "these are all the reviews".
            "data": {
                "rows": rows,
                "truncated": entry["has_next_page"] or entry.get("failed", False),
                "response_count": entry["responses"],
            },
            "errors": None,
        }

    now = datetime.now(UTC)
    result = {
        "schema_version": 1,
        "collected_at": now.isoformat().replace("+00:00", "Z"),
        "source": "meta-horizon-dashboard",
        "app_id": settings.app_id,
        "operations": sorted(captured.values(), key=lambda item: item["name"]),
        "missing_operations": sorted(settings.operations - captured.keys()),
        "missing_required_operations": sorted(settings.required_operations - captured.keys()),
    }
    if not captured:
        raise EmptyCollectionError(
            "no analytics Query was captured; run auth and verify the session"
        )
    missing_required = tuple(result["missing_required_operations"])
    errored_required = tuple(
        operation["name"]
        for operation in captured.values()
        if operation["name"] in settings.required_operations and operation.get("errors")
    )
    if missing_required or errored_required:
        raise IncompleteCollectionError(
            missing_operations=missing_required,
            errored_operations=errored_required,
        )
    if incremental:
        from .incremental import assemble

        result = assemble(prior, result, source=source,
                          start=today - timedelta(days=settings.lookback_days),
                          new_start=new_start, end=today - timedelta(days=1),
                          required_operations=settings.required_operations)
    target = settings.output_dir / f"{SNAPSHOT_PREFIX}{now:%Y-%m-%dT%H-%M-%SZ}.json"
    target.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    target.chmod(0o600)
    return target


async def capture_csv(settings: Settings | None = None) -> list[Path]:
    """Save chart CSV Blob downloads while a human operates the dashboard."""
    settings = settings or load_settings()
    if settings.csv_dir is None:
        raise ValueError("--csv-dir or --profile-dir is required for capture-csv")
    batch = settings.csv_dir / datetime.now(UTC).strftime("%Y-%m-%dT%H-%M-%SZ")
    batch.mkdir(parents=True, exist_ok=False, mode=0o700)
    saved: list[Path] = []

    async def save(download: Any) -> None:
        name = Path(download.suggested_filename).name
        if not name.lower().endswith(".csv"):
            return
        target = batch / f"{len(saved) + 1:02d}-{name}"
        await download.save_as(target)
        target.chmod(0o600)
        saved.append(target)

    tasks: set[asyncio.Task[None]] = set()

    def on_download(download: Any) -> None:
        task = asyncio.create_task(save(download))
        tasks.add(task)
        # Keep completed tasks until _settle retrieves their exceptions.

    with profile_lock(settings):
        playwright, context = await _context(settings, headless=False)
        context.on("page", lambda page: page.on("download", on_download))
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            page.on("download", on_download)
            await page.goto(
                BASE_URL.format(app_id=settings.app_id) + "analytics/",
                wait_until="domcontentloaded",
            )
            await asyncio.to_thread(input, "Download the required CSV files, then press Enter: ")
            if tasks:
                await asyncio.gather(*tuple(tasks))
        finally:
            await context.close()
            await playwright.stop()
    if not saved:
        batch.rmdir()
    return saved


def latest_snapshot(settings: Settings | None = None) -> Path | None:
    settings = settings or load_settings()
    files = sorted(settings.output_dir.glob(f"{SNAPSHOT_PREFIX}*.json"))
    return files[-1] if files else None


def read_operation(name: str, settings: Settings | None = None) -> dict[str, Any]:
    """Read one allow-listed operation from the latest redacted snapshot."""
    settings = settings or load_settings()
    if name not in settings.operations:
        raise ValueError("operation is not allow-listed")
    latest = latest_snapshot(settings)
    if not latest:
        raise FileNotFoundError("Meta Store snapshot is not available")
    payload = json.loads(latest.read_text(encoding="utf-8"))
    operation = next((item for item in payload.get("operations", []) if item["name"] == name), None)
    return {
        "snapshot": str(latest),
        "collected_at": payload.get("collected_at"),
        "operation": operation,
    }


def scrolled_row_counts(payload: dict[str, Any] | None) -> dict[str, int]:
    """Row counts for scrolled tables, so a short collection is visible in `status`.

    A scrolled table can come back partially filled (an expired session, a slow page)
    while every other operation looks healthy. Counting the rows here makes that
    visible without reading the whole snapshot.
    """
    return {
        operation["name"]: len(operation["data"]["rows"])
        for operation in (payload or {}).get("operations", [])
        if isinstance(operation.get("data"), dict) and "rows" in operation["data"]
    }


def status(settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or load_settings()
    latest = latest_snapshot(settings)
    payload = json.loads(latest.read_text(encoding="utf-8")) if latest else None
    return {
        "app_id": settings.app_id,
        "scrolled_row_counts": scrolled_row_counts(payload),
        "authenticated_profile_present": bool(
            settings.profile_dir and settings.profile_dir.exists()
        ),
        "profile_dir": str(settings.profile_dir) if settings.profile_dir else None,
        "snapshot_dir": str(settings.output_dir),
        "latest_snapshot": str(latest) if latest else None,
        "collected_at": payload.get("collected_at") if payload else None,
        "operation_count": len(payload.get("operations", [])) if payload else 0,
        "missing_operation_count": len(payload.get("missing_operations", [])) if payload else 0,
        "missing_required_operation_count": (
            len(payload.get("missing_required_operations", [])) if payload else 0
        ),
    }


def migrate_legacy_profile(source: Path, destination: Path) -> None:
    """Copy an existing dedicated profile without exposing its contents."""
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    shutil.copytree(source, destination)
    for item in destination.rglob("*"):
        item.chmod(0o700 if item.is_dir() else 0o600)
