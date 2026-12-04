"""Toolkit browser transport and observation-only Dashboard collection."""

from __future__ import annotations

import asyncio
import json
import os
import re
import tomllib
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, urlsplit

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from . import core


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
    opened = await gateway.call("browser_tabs", {"action": "new"})
    match = re.search(r"(?m)^- (\d+): \(current\)", opened)
    if not match:
        raise core.MetaHorizonError("could not identify new toolkit browser tab")
    index = int(match[1])
    try:
        async def navigate(url: str) -> None:
            result = await gateway.call("browser_navigate", {"url": url})
            found = re.search(r"(?m)^- Page URL:\s*(\S+)", result)
            if not found or urlsplit(found[1]).hostname != "developers.meta.com":
                raise core.AuthenticationRequiredError(
                    "authenticate the toolkit browser with the Meta developer Dashboard"
                )
            await asyncio.sleep(page_settle_seconds)

        async def read(seen: set[int]) -> None:
            listing = await gateway.call("browser_network_requests", {
                "static": False, "filter": r"developers\.meta\.com/api/graphql",
            })
            for request_index in network_indices(listing):
                if request_index in seen:
                    continue
                seen.add(request_index)
                request = extract_body(await gateway.call("browser_network_request", {
                    "index": request_index, "part": "request-body",
                }))
                form = parse_qs(request)
                name = (form.get("fb_api_req_friendly_name") or [""])[0]
                if name not in settings.operations:
                    continue
                doc_id = (form.get("doc_id") or [""])[0]
                response = await gateway.call("browser_network_request", {
                    "index": request_index, "part": "response-body",
                })
                try:
                    payload = graphql_body(response)
                except (ValueError, KeyError, TypeError):
                    raise core.MetaHorizonError("invalid Dashboard GraphQL response") from None
                ingest(name, doc_id, payload)

        today = core.datetime.now(core.UTC).date()
        for page_index, relative in enumerate(settings.pages):
            await navigate(core.page_url(settings, relative, today=today))
            await read(set())
            if page_index == 0:
                check_permissions()
        for scroll in settings.scroll_pages:
            await navigate(core.BASE_URL.format(app_id=settings.app_id) + scroll.path)
            seen: set[int] = set()
            await read(seen)
            quiet = 0
            for _ in range(scroll.max_rounds):
                entry = scrolled.get(scroll.operation)
                if entry is not None and not entry["has_next_page"]:
                    break
                before = len(entry["rows"]) if entry else 0
                await gateway.call("browser_evaluate", {"function": core._SCROLL_TO_BOTTOM})
                await asyncio.sleep(scroll_settle_seconds)
                await read(seen)
                entry = scrolled.get(scroll.operation)
                after = len(entry["rows"]) if entry else 0
                quiet = quiet + 1 if after == before else 0
                if quiet >= 2:
                    break
    finally:
        await gateway.call("browser_tabs", {"action": "close", "index": index})
