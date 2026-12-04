import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from meta_horizon_developer import browser_gateway as bg
from meta_horizon_developer import cli, core, mcp_server

REVIEW = "OCDevManageApplicationReviewsTableQuery"
ROOT = "OCDevManageApplicationAnalyticsRootQuery"
SIDENAV = "OCDevManageApplicationSidenavHeaderQuery"


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    original = bg.observe

    async def observe(*args, **kwargs):
        await original(*args, **kwargs, page_settle_seconds=0, scroll_settle_seconds=0)

    monkeypatch.setattr(bg, "observe", observe)
    for key in ("MCP_GATEWAY_URL", "MCP_GATEWAY_CONFIG", "MCP_GATEWAY_AUTHORIZATION",
                "MCP_GATEWAY_AUTH_HEADER", "META_HORIZON_BROWSER_COMPANY"):
        monkeypatch.delenv(key, raising=False)


def settings(tmp_path):
    return core.load_settings(app_id="123", snapshot_dir=tmp_path, browser_company="test")


def review(row, more):
    return {"data": {"node": {"user_reviews2": {
        "edges": [{"node": {"id": row, "date": 1, "author": {"alias": "PRIVATE", "id": "P"},
                             "alias": "PRIVATE", "review_description": "hello"}}],
        "page_info": {"has_next_page": more},
    }}}}


class Gateway:
    def __init__(self, settings):
        self.settings = settings
        self.tabs = {0: "about:blank"}
        self.current = 0
        self.calls = []
        self.page = -1
        self.round = 0
        self.redirect = None
        self.failure = False
        self.more = False
        self.quiet = False
        self.payloads = {name: {"data": {"value": 1, "token": "PRIVATE"}}
                         for name in settings.required_operations}

    async def call(self, name, arguments):
        self.calls.append((name, arguments))
        if name == "browser_tabs":
            action = arguments["action"]
            if action == "new":
                self.tabs[5] = "about:blank"
                self.current = 5
            elif action == "select":
                self.current = arguments["index"]
            elif action == "close":
                del self.tabs[arguments["index"]]
                self.current = 0
            return "\n".join(
                f"- {i}: " + ("(current) " if i == self.current else "") + f"[]({url})"
                for i, url in self.tabs.items()
            )
        if name == "browser_navigate":
            self.page += 1
            self.round = 0
            self.tabs[self.current] = self.redirect or arguments["url"]
            return "- Page URL: " + self.tabs[self.current]
        if self.failure:
            raise core.MetaHorizonError("test failure")
        if name == "browser_evaluate":
            self.round += 1
            return ""
        if self.page < 8:
            entries = list(self.payloads.items()) if self.page == 0 else []
        else:
            entries = [(REVIEW, review(str(i), self.more or i < 2))
                       for i in range(1, (1 if self.quiet else min(self.round + 1, 2)) + 1)]
        if name == "browser_network_requests":
            return "\n".join(f"{i}. [POST] {core.GRAPHQL_URL} => [200]"
                             for i in range(len(entries)))
        if name == "browser_network_request":
            operation, payload = entries[arguments["index"]]
            if arguments["part"] == "request-body":
                return "### Result\n" + urlencode({"fb_api_req_friendly_name": operation,
                                                    "doc_id": "doc"})
            return "### Result\n" + (payload if isinstance(payload, str) else json.dumps(payload))
        raise AssertionError(name)


def run_collect(s, g, **kwargs):
    return asyncio.run(core.collect(s, gateway=g, **kwargs))


def test_full_flow_and_incremental(tmp_path):
    s = settings(tmp_path)
    g = Gateway(s)
    g.payloads[ROOT] = {"data": {"fetch__Application": {"app_mode": "LIVE", "id": "PRIVATE"}}}
    g.payloads["UnknownMutation"] = {"data": {}}
    first = next(iter(s.required_operations))
    g.payloads[first] = '{"data":{"chart":{"a":1}}}\n{"path":["chart"],"data":{"b":2}}'
    path = run_collect(s, g, incremental=True)
    text = path.read_text()
    result = json.loads(text)
    assert "PRIVATE" not in text
    assert len([c for c in g.calls if c[0] == "browser_navigate"]) == 9
    assert g.calls[-1] == ("browser_tabs", {"action": "close", "index": 5})
    operations = {o["name"]: o for o in result["operations"]}
    assert operations[first]["data"]["chart"] == {"a": 1, "b": 2}
    assert len(operations[REVIEW]["data"]["rows"]) == 2
    assert operations[REVIEW]["data"]["response_count"] == 2
    assert operations[REVIEW]["data"]["truncated"] is False
    assert path.stat().st_mode & 0o777 == 0o600
    assert (tmp_path / ".collect.lock").stat().st_mode & 0o777 == 0o600
    calls = len(g.calls)
    assert run_collect(s, g, incremental=True) == path
    assert len(g.calls) == calls
    assert core.status(s)["browser_company"] == "test"


@pytest.mark.parametrize("quiet,max_rounds,expected", [(False, 1, 1), (True, 60, 2)])
def test_truncated_and_quiet(tmp_path, quiet, max_rounds, expected):
    s = settings(tmp_path)
    s = replace(s, scroll_pages=(replace(s.scroll_pages[0], max_rounds=max_rounds),))
    g = Gateway(s)
    g.more, g.quiet = True, quiet
    result = json.loads(run_collect(s, g).read_text())
    assert next(o for o in result["operations"] if o["name"] == REVIEW)["data"]["truncated"]
    assert len([c for c in g.calls if c[0] == "browser_evaluate"]) == expected


@pytest.mark.parametrize("kind", ["redirect", "failure", "missing", "permission", "errors"])
def test_failures_close_tab(tmp_path, kind):
    s = settings(tmp_path)
    g = Gateway(s)
    expected = core.MetaHorizonError
    if kind == "redirect":
        g.redirect = "https://auth.meta.com/login?token=PRIVATE"
        expected = core.AuthenticationRequiredError
    elif kind == "failure":
        g.failure = True
    elif kind == "missing":
        g.payloads.pop(next(iter(s.required_operations)))
        expected = core.IncompleteCollectionError
    elif kind == "errors":
        g.payloads[next(iter(s.required_operations))] = {"errors": [{"message": "failed"}]}
        expected = core.IncompleteCollectionError
    else:
        g.payloads[SIDENAV] = {"data": {"node": {
            "applications": {"nodes": [{"id": "123"}]}, "viewer_permissions": [],
        }}}
        expected = core.CollectionPermissionError
    with pytest.raises(expected) as error:
        run_collect(s, g)
    assert "PRIVATE" not in str(error.value)
    assert g.calls[-1] == ("browser_tabs", {"action": "close", "index": 5})
    assert not list(tmp_path.glob("meta-store-*.json"))
    if kind in {"redirect", "permission"}:
        assert len([c for c in g.calls if c[0] == "browser_navigate"]) == 1


def test_parsers():
    assert bg.network_indices("18. [POST] https://developers.meta.com/api/graphql/ => [200]\n"
                              "19. [GET] https://developers.meta.com/api/graphql/ => [200]\n"
                              "20. [POST] https://evil.test/api/graphql/ => [200]\n"
                              "21. [POST] https://developers.meta.com/api/graphql/ => [403]"
                              ) == [18]
    assert bg.extract_body('### Result\n```text\na=b\n```') == "a=b"
    assert bg.extract_body('"a=b"') == "a=b"
    multipart = ('--abc\r\nContent-Type: application/json\r\n\r\n{"data":{"a":1}}\r\n'
                 '--abc\r\nContent-Type: application/json\r\n\r\n{"data":{"b":2}}\r\n--abc--')
    assert bg.graphql_body(multipart)["data"] == {"a": 1, "b": 2}


def test_config_precedence_and_secrecy(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    config.write_text('[mcp_servers.mcp-gateway]\nurl="https://example.test/SECRET"\n'
                      'http_headers={Authorization="SECRET"}\n')
    monkeypatch.setenv("MCP_GATEWAY_CONFIG", str(config))
    loaded = bg.load_gateway_config()
    assert loaded.http_headers == {"Authorization": "SECRET"}
    assert "SECRET" not in repr(loaded)
    monkeypatch.setenv("MCP_GATEWAY_URL", "https://override.test")
    monkeypatch.setenv("MCP_GATEWAY_AUTHORIZATION", "ENV_SECRET")
    monkeypatch.setenv("MCP_GATEWAY_AUTH_HEADER", "X-Auth")
    assert bg.load_gateway_config().http_headers == {"X-Auth": "ENV_SECRET"}
    monkeypatch.setenv("MCP_GATEWAY_URL", "SECRET")
    with pytest.raises(core.MetaHorizonError) as error:
        bg.load_gateway_config()
    assert "SECRET" not in str(error.value)


def test_session_execute_and_safe_error():
    class Session:
        async def call_tool(self, name, arguments):
            assert name == "execute"
            assert arguments == {"company": "test", "name": "browser_tabs",
                                 "arguments": {"action": "new"}}
            return SimpleNamespace(isError=False, content=[SimpleNamespace(type="text", text="ok")])

    gateway = bg.SessionBrowserGateway(Session(), "test")
    assert asyncio.run(gateway.call("browser_tabs", {"action": "new"})) == "ok"
    with pytest.raises(core.MetaHorizonError) as error:
        bg.response_text(SimpleNamespace(isError=True, content="SECRET"))
    assert "SECRET" not in str(error.value)


def test_cli_and_mcp(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("META_HORIZON_BROWSER_COMPANY", "env-company")
    assert settings(tmp_path).browser_company == "test"
    assert core.load_settings(app_id="123", snapshot_dir=tmp_path).browser_company == "env-company"
    seen = []

    async def collect(s, *, incremental=False):
        seen.append((s.browser_company, s.profile_dir, incremental))
        return tmp_path / "snapshot.json"

    monkeypatch.setattr(core, "collect", collect)
    assert cli.main(["--app-id", "123", "--snapshot-dir", str(tmp_path),
                     "--browser-company", "cli", "collect", "--incremental"]) == 0
    assert seen[-1] == ("cli", None, True)
    result = asyncio.run(mcp_server.meta_horizon_developer_collect(
        "123", str(tmp_path), browser_company="mcp", incremental=True))
    assert seen[-1] == ("mcp", None, True)
    assert result["browser_company"] == "mcp"
    assert "snapshot.json" in capsys.readouterr().out


def test_streamable_client_lifecycle_and_proxy_default(monkeypatch):
    from contextlib import asynccontextmanager

    events = []

    @asynccontextmanager
    async def http_client(**kwargs):
        assert kwargs == {"headers": {"Authorization": "SECRET"}, "timeout": 120}
        events.append("http open")
        try:
            yield "http"
        finally:
            events.append("http close")

    @asynccontextmanager
    async def stream(url, *, http_client):
        assert url == "https://gateway.test" and http_client == "http"
        events.append("stream open")
        try:
            yield "reader", "writer", None
        finally:
            events.append("stream close")

    class Session:
        def __init__(self, r, w):
            assert (r, w) == ("reader", "writer")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            events.append("session close")

        async def initialize(self):
            events.append("initialize")

    monkeypatch.setattr(bg.httpx, "AsyncClient", http_client)
    monkeypatch.setattr(bg, "streamable_http_client", stream)
    monkeypatch.setattr(bg, "ClientSession", Session)
    monkeypatch.setenv("MCP_GATEWAY_URL", "https://gateway.test")
    monkeypatch.setenv("MCP_GATEWAY_AUTHORIZATION", "SECRET")

    async def run():
        async with bg.connect("test") as gateway:
            assert gateway.company == "test"
            events.append("use")

    asyncio.run(run())
    assert events == ["http open", "stream open", "initialize", "use", "session close",
                      "stream close", "http close"]


def test_lock_and_app_guard_before_gateway(tmp_path):
    import fcntl

    s = settings(tmp_path)
    g = Gateway(s)
    with (tmp_path / ".collect.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(core.ProfileBusyError):
            run_collect(s, g)
    assert not g.calls
    (tmp_path / "meta-store-2026-01-01T00-00-00Z.json").write_text('{"app_id":"other"}')
    with pytest.raises(core.AppIdMismatchError):
        run_collect(s, g)
    assert not g.calls


def test_transport_exception_does_not_expose_secrets(monkeypatch, caplog):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def fail(**_kwargs):
        raise RuntimeError("SECRET")
        yield  # pragma: no cover

    monkeypatch.setenv("MCP_GATEWAY_URL", "https://gateway.test/SECRET")
    monkeypatch.setattr(bg.httpx, "AsyncClient", fail)

    async def run():
        async with bg.connect("test"):
            pytest.fail("connection succeeded")

    with pytest.raises(core.MetaHorizonError) as error:
        asyncio.run(run())
    assert "SECRET" not in str(error.value)
    assert "SECRET" not in caplog.text


def test_incremental_requests_only_new_window(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from meta_horizon_developer import incremental

    s = settings(tmp_path)
    today = datetime.now(UTC).date()
    new_start = today - timedelta(days=2)
    monkeypatch.setattr(incremental, "plan", lambda *_: (None, None, new_start))
    assembled = []

    def assemble(prior, current, **kwargs):
        assembled.append(kwargs)
        return current

    monkeypatch.setattr(incremental, "assemble", assemble)
    g = Gateway(s)
    run_collect(s, g, incremental=True)
    urls = [args["url"] for name, args in g.calls if name == "browser_navigate"]
    assert all(f"start={new_start}" in url for url in urls[:8])
    assert "?" not in urls[8]
    assert assembled[0]["new_start"] == new_start


def test_cli_settings_after_subcommand(tmp_path, monkeypatch):
    seen = []

    async def collect(s, *, incremental=False):
        seen.append((s.app_id, s.browser_company, s.lookback_days, incremental))
        return tmp_path / "snapshot.json"

    monkeypatch.setattr(core, "collect", collect)
    assert cli.main(["collect", "--app-id", "123", "--snapshot-dir", str(tmp_path),
                     "--browser-company", "thirdverse", "--lookback-days", "1"]) == 0
    assert seen == [("123", "thirdverse", 1, False)]


@pytest.mark.parametrize("failure", ["json", "read", "ingest"])
@pytest.mark.parametrize("partial", [False, True])
def test_optional_review_failure_isolated(tmp_path, failure, partial):
    s = settings(tmp_path)

    class BrokenReview(Gateway):
        async def call(self, name, args):
            if (self.page >= 8 and name == "browser_network_request"
                    and args["part"] == "response-body"
                    and (not partial or args["index"] == 1)):
                if failure == "read":
                    raise core.MetaHorizonError("response unavailable")
                if failure == "ingest":
                    return json.dumps({"data": {"node": "invalid connection"}})
                return "not json"
            return await super().call(name, args)

    result = json.loads(run_collect(s, BrokenReview(s)).read_text())
    assert result["missing_required_operations"] == []
    operations = {op["name"]: op for op in result["operations"]}
    if partial:
        assert operations[REVIEW]["data"]["truncated"] is True
        assert len(operations[REVIEW]["data"]["rows"]) == 1
    else:
        assert REVIEW in result["missing_operations"]


def test_malformed_required_query_still_rejected(tmp_path):
    s = settings(tmp_path)
    g = Gateway(s)
    g.payloads[next(iter(s.required_operations))] = "not JSON"
    with pytest.raises(core.IncompleteCollectionError):
        run_collect(s, g)
    assert not list(tmp_path.glob("meta-store-*.json"))


@pytest.mark.parametrize("change", ["shift", "current", "gone", "ambiguous"])
def test_owned_tab_re_resolves_without_touching_other_tabs(tmp_path, change):
    s = settings(tmp_path)

    class SharedGateway(Gateway):
        changed = False

        async def call(self, name, args):
            if name == "browser_tabs" and args["action"] == "list" and self.page == 0:
                if not self.changed:
                    self.changed = True
                    if change == "shift":
                        self.tabs = {4: self.tabs[5]}
                        self.current = 4
                    elif change == "current":
                        self.current = 0
                    elif change == "gone":
                        self.tabs = {0: "about:blank"}
                        self.current = 0
                    else:
                        self.tabs[6] = self.tabs[5]
            if name in {"browser_navigate", "browser_network_requests",
                        "browser_network_request", "browser_evaluate"}:
                assert self.current != 0
            if name == "browser_tabs" and args["action"] == "close":
                assert args["index"] == (4 if change == "shift" else 5)
            return await super().call(name, args)

    g = SharedGateway(s)
    if change in {"gone", "ambiguous"}:
        with pytest.raises(bg.BrowserTabLostError):
            run_collect(s, g)
        assert not any(name == "browser_tabs" and args["action"] == "close"
                       for name, args in g.calls)
        assert g.tabs[0] == "about:blank"
    else:
        run_collect(s, g)
        assert g.calls[-1] == ("browser_tabs", {"action": "close",
                                              "index": 4 if change == "shift" else 5})
        if change == "current":
            assert ("browser_tabs", {"action": "select", "index": 5}) in g.calls
            assert g.tabs == {0: "about:blank"}


def test_nonstandard_new_reply_recovered_from_lists(tmp_path):
    s = settings(tmp_path)

    class Nonstandard(Gateway):
        async def call(self, name, args):
            result = await super().call(name, args)
            if name == "browser_tabs" and args["action"] == "new":
                return "New tab opened."
            return result

    g = Nonstandard(s)
    run_collect(s, g)
    assert g.tabs == {0: "about:blank"}


def test_ambiguous_tab_creation_leaves_existing_tabs_untouched(tmp_path):
    s = settings(tmp_path)

    class Ambiguous(Gateway):
        async def call(self, name, args):
            result = await super().call(name, args)
            if name == "browser_tabs" and args["action"] == "new":
                self.tabs[6] = "about:blank"
                return "Opened"
            return result

    g = Ambiguous(s)
    with pytest.raises(bg.BrowserTabLostError):
        run_collect(s, g)
    assert g.tabs[0] == "about:blank"
    assert not any(name == "browser_navigate" or
                   (name == "browser_tabs" and args["action"] == "close")
                   for name, args in g.calls)


@pytest.mark.parametrize("level", ["WARNING", "INFO", "DEBUG"])
@pytest.mark.parametrize("response_kind", ["invalid_json", "invalid_protocol"])
def test_real_sdk_logs_never_expose_transport_secrets(
    monkeypatch, caplog, level, response_kind,
):
    import io
    import logging

    import httpx

    marker = "PRIVATE_GATEWAY_RESPONSE_MARKER"
    url_marker = "PRIVATE_GATEWAY_URL_MARKER"
    requests = []

    def respond(request):
        requests.append(request)
        if response_kind == "invalid_json":
            return httpx.Response(200, content='{"broken": "' + marker + '"',
                                  headers={"content-type": "application/json"})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 0,
                                        "result": {"private": marker}})

    original_client = httpx.AsyncClient

    def client(**kwargs):
        return original_client(**kwargs, transport=httpx.MockTransport(respond))

    monkeypatch.setattr(bg.httpx, "AsyncClient", client)
    monkeypatch.setenv("MCP_GATEWAY_URL", f"https://gateway.test/mcp?secret={url_marker}")
    caplog.set_level(getattr(logging, level))
    direct_output = io.StringIO()
    direct_handler = logging.StreamHandler(direct_output)
    sdk_logger = logging.getLogger("mcp.client.streamable_http")
    sdk_logger.addHandler(direct_handler)
    previous_factory = logging.getLogRecordFactory()

    async def run():
        async with bg.connect("test"):
            pytest.fail("malformed initialization succeeded")

    try:
        with pytest.raises((core.MetaHorizonError, TimeoutError)) as error:
            # The SDK can leave initialization pending after invalid JSON. Bound the probe.
            asyncio.run(asyncio.wait_for(run(), timeout=0.2))
    finally:
        sdk_logger.removeHandler(direct_handler)
    assert requests  # The real SDK performed initialization over the mock HTTP transport.
    assert any(r.name.startswith("mcp") for r in caplog.records)
    output = caplog.text + direct_output.getvalue() + str(error.value)
    assert marker not in output
    assert url_marker not in output
    assert logging.getLogRecordFactory() is previous_factory


def test_private_logging_scope_keeps_unrelated_tasks_and_restores_factory(caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    previous_factory = logging.getLogRecordFactory()

    async def run():
        ready, done = asyncio.Event(), asyncio.Event()

        async def unrelated():
            await ready.wait()
            logging.getLogger("httpx").info("unrelated request remains visible")
            done.set()

        task = asyncio.create_task(unrelated())
        with bg.private_transport_logs():
            with bg.private_transport_logs():
                ready.set()
                await done.wait()
                logging.getLogger("httpcore.test").warning("SECRET")
        await task

    asyncio.run(run())
    assert "SECRET" not in caplog.text
    assert "unrelated request remains visible" in caplog.text
    assert logging.getLogRecordFactory() is previous_factory
