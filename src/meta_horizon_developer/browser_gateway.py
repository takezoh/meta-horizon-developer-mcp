"""Toolkit browser transport and observation-only Dashboard collection."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import tomllib
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, urlsplit

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from . import core

_PRIVATE_LOG_SCOPE: ContextVar[bool] = ContextVar("gateway_private_logs", default=False)
_LOG_FACTORY_LOCK = threading.Lock()
_LOG_FACTORY_USERS = 0
_LOG_FACTORY_PREVIOUS = None


@contextmanager
def private_transport_logs():
    """Sanitize records before logger handlers or root propagation can see them.

    SDK child tasks inherit the context. Other requests keep their logging behavior;
    reference counting preserves the factory until overlapping connections finish.
    """
    global _LOG_FACTORY_USERS, _LOG_FACTORY_PREVIOUS
    with _LOG_FACTORY_LOCK:
        if _LOG_FACTORY_USERS == 0:
            previous = logging.getLogRecordFactory()
            _LOG_FACTORY_PREVIOUS = previous

            def factory(*args, **kwargs):
                record = previous(*args, **kwargs)
                if _PRIVATE_LOG_SCOPE.get() and record.name.split(".")[0] in {
                    "mcp", "httpx", "httpcore",
                }:
                    record.msg = "gateway transport diagnostic suppressed"
                    record.args = ()
                    record.exc_info = record.exc_text = record.stack_info = None
                return record

            logging.setLogRecordFactory(factory)
        _LOG_FACTORY_USERS += 1
    token = _PRIVATE_LOG_SCOPE.set(True)
    try:
        yield
    finally:
        _PRIVATE_LOG_SCOPE.reset(token)
        with _LOG_FACTORY_LOCK:
            _LOG_FACTORY_USERS -= 1
            if _LOG_FACTORY_USERS == 0:
                logging.setLogRecordFactory(_LOG_FACTORY_PREVIOUS)


@dataclass(frozen=True)
class GatewayConfig:
    url: str = field(repr=False)
    http_headers: dict[str, str] = field(default_factory=dict, repr=False)


def load_gateway_config() -> GatewayConfig:
    """Prefer environment connection settings; never include secrets in errors."""
    try:
        url = os.environ.get("MCP_GATEWAY_URL")
        headers = {}
        if not url:
            path = Path(os.environ.get("MCP_GATEWAY_CONFIG", "~/.codex/config.toml")).expanduser()
            entry = tomllib.loads(path.read_text())["mcp_servers"]["mcp-gateway"]
            url = entry["url"]
            headers = entry.get("http_headers", {})
        if not isinstance(url, str) or urlsplit(url).scheme not in {"http", "https"}:
            raise ValueError
        if not isinstance(headers, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) for k, v in headers.items()
        ):
            raise ValueError
        headers = dict(headers)
        if authorization := os.environ.get("MCP_GATEWAY_AUTHORIZATION"):
            headers[os.environ.get("MCP_GATEWAY_AUTH_HEADER", "Authorization")] = authorization
        return GatewayConfig(url, headers)
    except Exception:
        raise core.MetaHorizonError("could not resolve MCP gateway configuration") from None


class BrowserGateway(Protocol):
    async def call(self, name: str, arguments: dict[str, Any]) -> str: ...


def response_text(result: Any) -> str:
    if result.isError:
        raise core.MetaHorizonError("toolkit browser operation failed")
    return "\n".join(item.text for item in result.content if item.type == "text")


class SessionBrowserGateway:
    def __init__(self, session: ClientSession, company: str):
        self.session = session
        self.company = company

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        try:
            result = await self.session.call_tool("execute", {
                "company": self.company, "name": name, "arguments": arguments,
            })
            return response_text(result)
        except Exception:
            raise core.MetaHorizonError("toolkit browser operation failed") from None


@asynccontextmanager
async def connect(company: str) -> AsyncIterator[BrowserGateway]:
    config = load_gateway_config()
    with private_transport_logs():
        async with _connect(company, config) as gateway:
            yield gateway


@asynccontextmanager
async def _connect(company: str, config: GatewayConfig) -> AsyncIterator[BrowserGateway]:
    try:
        async with httpx.AsyncClient(headers=config.http_headers, timeout=120) as http:
            async with streamable_http_client(config.url, http_client=http) as (r, w, _):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    yield SessionBrowserGateway(session, company)
    except core.MetaHorizonError:
        raise
    except Exception:
        raise core.MetaHorizonError("MCP gateway connection failed") from None


def extract_body(text: str) -> str:
    """Remove browser result headings/fences without interpreting response content."""
    text = re.sub(r"\A### Result\s*\n", "", text).strip()
    match = re.fullmatch(r"```[^\n]*\n(.*?)\n```", text, re.S)
    if match:
        text = match[1]
    # Some gateway versions serialize the body's string as JSON.
    if text.startswith('"'):
        try:
            value = json.loads(text)
            if isinstance(value, str):
                return value
        except ValueError:
            pass
    return text


def network_indices(text: str) -> list[int]:
    return [int(m[1]) for m in re.finditer(
        r"(?m)^\s*(\d+)\. \[POST\] https://developers\.meta\.com/api/graphql/ => \[2\d\d\]",
        text,
    )]


def graphql_body(text: str) -> dict[str, Any]:
    body = extract_body(text)
    # multipart/mixed responses carry JSON in MIME parts, not in one JSON document.
    if re.search(r"(?im)^content-type:\s*application/json", body):
        parts = re.findall(
            r"(?im)^content-type:\s*application/json[^\n]*\r?\n(?:[^\r\n]+\r?\n)*\r?\n"
            r"(.*?)(?=\r?\n--|\Z)", body, re.S,
        )
        body = "\n".join(parts)
    return core._graphql_payload(body)


class BrowserTabLostError(core.MetaHorizonError):
    """The owned tab cannot be identified without risking another host user's tab."""


@dataclass(frozen=True)
class Tab:
    index: int
    url: str
    current: bool


def parse_tabs(text: str) -> list[Tab]:
    return [Tab(int(m[1]), m[3], bool(m[2])) for m in re.finditer(
        r"(?m)^- (\d+): (\(current\) )?\[.*\]\(([^\n]+)\)\s*$", text,
    )]


class OwnedTab:
    """Re-resolve our tab by exact observed URL before every browser operation."""

    def __init__(self, gateway: BrowserGateway):
        self.gateway = gateway
        self.url: str | None = None
        self.index: int | None = None
        self.before: list[Tab] = []

    async def listing(self) -> list[Tab]:
        return parse_tabs(await self.gateway.call("browser_tabs", {"action": "list"}))

    async def open(self) -> None:
        self.before = await self.listing()
        await self.gateway.call("browser_tabs", {"action": "new"})
        # The new reply is informational, not an ownership proof. Compare actual lists.
        after = await self.listing()
        candidates = [t for t in after if t.url == "about:blank"
                      and t.index not in {old.index for old in self.before}]
        if len(candidates) != 1 or any(
            not any(t.index == old.index and t.url == old.url for t in after)
            for old in self.before
        ):
            raise BrowserTabLostError("could not safely identify new toolkit browser tab")
        self.url, self.index = candidates[0].url, candidates[0].index

    async def resolve(self) -> Tab:
        tabs = await self.listing()
        candidates = [t for t in tabs if t.url == self.url]
        if self.url == "about:blank":
            candidates = [t for t in candidates if t.index == self.index]
            # A blank tab has no unique URL. Require the original tabs to be unchanged.
            if any(not any(t.index == old.index and t.url == old.url for t in tabs)
                   for old in self.before):
                candidates = []
        if len(candidates) != 1:
            raise BrowserTabLostError("owned toolkit browser tab is unavailable or ambiguous")
        self.index = candidates[0].index
        return candidates[0]

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        tab = await self.resolve()
        if not tab.current:
            await self.gateway.call("browser_tabs", {"action": "select", "index": tab.index})
            if not (await self.resolve()).current:
                raise BrowserTabLostError("could not select owned toolkit browser tab")
        return await self.gateway.call(name, arguments)

    async def close(self) -> None:
        if self.url is None:
            return
        try:
            tab = await self.resolve()
        except BrowserTabLostError:
            return
        await self.gateway.call("browser_tabs", {"action": "close", "index": tab.index})


async def observe(
    gateway: BrowserGateway,
    settings: core.Settings,
    ingest: Callable[[str, str, dict], None],
    check_permissions: Callable[[], None],
    scrolled: dict,
    *,
    page_settle_seconds: float = 10,
    scroll_settle_seconds: float = 2,
) -> None:
    """Read emitted requests in an owned tab and close only that tab on every exit."""
    tab = OwnedTab(gateway)
    failed: set[str] = set()
    try:
        await tab.open()

        async def navigate(url: str) -> None:
            result = await tab.call("browser_navigate", {"url": url})
            found = re.search(r"(?m)^- Page URL:\s*(\S+)", result)
            if found:
                tab.url = found[1]
            if not found or urlsplit(found[1]).hostname != "developers.meta.com":
                raise core.AuthenticationRequiredError(
                    "authenticate the toolkit browser with the Meta developer Dashboard"
                )
            await asyncio.sleep(page_settle_seconds)

        async def read(seen: set[int], scroll_operation: str | None = None) -> None:
            listing = await tab.call("browser_network_requests", {
                "static": False, "filter": r"developers\.meta\.com/api/graphql",
            })
            for request_index in network_indices(listing):
                if request_index in seen:
                    continue
                seen.add(request_index)
                try:
                    request = extract_body(await tab.call("browser_network_request", {
                        "index": request_index, "part": "request-body",
                    }))
                except BrowserTabLostError:
                    raise
                except Exception:
                    if scroll_operation:
                        failed.add(scroll_operation)
                    continue  # Unknown operation; completeness is checked after observation.
                form = parse_qs(request)
                name = (form.get("fb_api_req_friendly_name") or [""])[0]
                if name not in settings.operations:
                    continue
                doc_id = (form.get("doc_id") or [""])[0]
                try:
                    response = await tab.call("browser_network_request", {
                        "index": request_index, "part": "response-body",
                    })
                    payload = graphql_body(response)
                    if payload.get("errors") and name not in settings.required_operations:
                        raise ValueError("optional Query failed")
                    ingest(name, doc_id, payload)
                except BrowserTabLostError:
                    raise
                except Exception:
                    failed.add(name)
                    if name in scrolled:
                        scrolled[name]["failed"] = True

        today = core.datetime.now(core.UTC).date()
        for page_index, relative in enumerate(settings.pages):
            await navigate(core.page_url(settings, relative, today=today))
            await read(set())
            if page_index == 0:
                check_permissions()
        for scroll in settings.scroll_pages:
            try:
                await navigate(core.BASE_URL.format(app_id=settings.app_id) + scroll.path)
                seen: set[int] = set()
                await read(seen, scroll.operation)
                quiet = 0
                for _ in range(scroll.max_rounds):
                    entry = scrolled.get(scroll.operation)
                    if entry is not None and not entry["has_next_page"]:
                        break
                    before = len(entry["rows"]) if entry else 0
                    await tab.call("browser_evaluate", {"function": core._SCROLL_TO_BOTTOM})
                    await asyncio.sleep(scroll_settle_seconds)
                    await read(seen, scroll.operation)
                    entry = scrolled.get(scroll.operation)
                    after = len(entry["rows"]) if entry else 0
                    quiet = quiet + 1 if after == before else 0
                    if quiet >= 2:
                        break
            except (BrowserTabLostError, core.AuthenticationRequiredError):
                raise
            except Exception:
                failed.add(scroll.operation)
        for name in failed:
            if name in scrolled:
                scrolled[name]["failed"] = True
        if failed & settings.required_operations:
            raise core.IncompleteCollectionError(
                errored_operations=tuple(failed & settings.required_operations),
            )
    finally:
        await tab.close()
